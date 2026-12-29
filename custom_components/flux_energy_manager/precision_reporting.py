"""Presentation, revision-aware history and cost views of precision intervals."""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from math import isfinite
from zoneinfo import ZoneInfo

from .monthly_forecast import month_after, month_before, next_month_forecast
from .grid_budget import grid_budget
from .precision_quarter import QUARTER, quarter_start
from .tariffs import tariff_rate


UTC = timezone.utc


def interval_key(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None or stamp != quarter_start(stamp):
        raise ValueError("invalid_precision_interval")
    return stamp.astimezone(UTC)


def parse_cutover(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() != timedelta(0):
        raise ValueError("precision_cutover_requires_utc")
    return interval_key(value)


def _nonnegative(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Fraction)):
        raise ValueError("invalid_precision_value")
    literal = str(value)
    if len(literal) > 120:
        raise ValueError("invalid_precision_value")
    if "/" in literal:
        result = Fraction(literal)
    else:
        try:
            number = Decimal(literal)
        except InvalidOperation as exc:
            raise ValueError("invalid_precision_value") from exc
        if not number.is_finite() or abs(number.as_tuple().exponent) > 120:
            raise ValueError("invalid_precision_value")
        result = Fraction(number)
    if result < 0 or result > 10**15:
        raise ValueError("invalid_precision_value")
    return result


def _month(value):
    stamp = datetime.strptime(value, "%Y-%m")
    if stamp.strftime("%Y-%m") != value:
        raise ValueError("invalid_precision_month")
    return value


def validate_legacy(history, original):
    intervals, months = {}, {}
    if history is not None:
        if (not isinstance(history, dict) or history.get("version", 1) != 1
                or not isinstance(history.get("quarters"), dict) or not isinstance(history.get("months"), dict)
                or len(history["quarters"]) > 45_000 or len(history["months"]) > 1200):
            raise ValueError("invalid_legacy_history")
        for stamp, kw in history["quarters"].items():
            key = interval_key(stamp).isoformat()
            value = _nonnegative(kw)
            if key in intervals and intervals[key]["peak_kw"] != value:
                raise ValueError("conflicting_legacy_interval")
            intervals[key] = {"peak_kw": value, "quality": "legacy_estimate"}
        for month, row in history["months"].items():
            months[_month(month)] = _legacy_peak(row)
    if original is not None:
        month = _month(original["month"])
        row = _legacy_peak(original)
        if month not in months or row["peak_kw"] > months[month]["peak_kw"]:
            months[month] = row
    return intervals, months


def _legacy_peak(row):
    if not isinstance(row, dict):
        raise ValueError("invalid_legacy_peak")
    stamp = row.get("peak_at")
    return {
        "peak_kw": _nonnegative(row["peak_kw"]),
        "peak_at": interval_key(stamp).isoformat() if stamp is not None else None,
        "quality": "legacy_estimate",
    }


@dataclass(frozen=True, slots=True)
class HistoricalQuarter:
    start: datetime
    revision: str
    import_wh: Fraction | None = None
    export_wh: Fraction | None = None
    estimated_import_wh: Fraction | None = None
    legacy_import_wh: Fraction | None = None
    authoritative_import_wh: Fraction | None = None
    authoritative_export_wh: Fraction | None = None
    authority_revision: int | None = None
    authority_provenance: str | None = None
    authority_import_quality: str | None = None
    authority_export_quality: str | None = None

    def import_view(self):
        for value, quality in (
            (self.authoritative_import_wh, "authoritative"), (self.import_wh, "counter_complete"),
            (self.estimated_import_wh, "power_estimated"), (self.legacy_import_wh, "legacy_estimate"),
        ):
            if value is not None:
                return value, quality
        return None, "unknown"


def decode_revision(stamp, revision, row):
    start = interval_key(stamp)
    if (interval_key(row["start"]) != start or interval_key(row["end"]) != start + QUARTER
            or interval_key(row["observed_until"]) != start + QUARTER or row["revision"] != revision):
        raise ValueError("invalid_precision_revision")

    def amount(direction, name):
        item = row[direction][name]
        return _nonnegative(item) if item is not None else None

    return HistoricalQuarter(
        start, revision, amount("imported", "measured_wh"), amount("exported", "measured_wh"),
        amount("imported", "estimated_wh"),
    )


def month_bounds(month, zone):
    start = datetime.fromisoformat(month + "-01").replace(tzinfo=zone).astimezone(UTC)
    end = datetime.fromisoformat(month_after(month) + "-01").replace(tzinfo=zone).astimezone(UTC)
    return start, end


@dataclass(slots=True)
class _MonthSamples:
    measured: int = 0
    authoritative: int = 0
    selected: tuple[float, str, str] | None = None
    peaks: dict[str, tuple[float, str | None]] = field(default_factory=dict)

    def update(self, row, stamp, canonical):
        if row.import_wh is not None or row.authoritative_import_wh is not None:
            self.measured += 1
            value, quality = canonical
            observed = (float(value / 250), stamp, quality)
            self.selected = max(self.selected, observed) if self.selected is not None else observed
        if row.authoritative_import_wh is not None:
            self.authoritative += 1
        for value, quality in (
            (row.authoritative_import_wh, "authoritative"), (row.import_wh, "counter_complete"),
            (row.estimated_import_wh, "power_estimated"), (row.legacy_import_wh, "legacy_estimate"),
        ):
            if value is not None:
                observed = (float(value / 250), stamp)
                self.peaks[quality] = max(self.peaks.get(quality, observed), observed)


def monthly_views(rows, summaries, now, zone_name):
    zone = ZoneInfo(zone_name)
    current = now.astimezone(zone).strftime("%Y-%m")
    cutoff = month_bounds(current, zone)[1].astimezone(zone) - timedelta(days=90)
    groups = defaultdict(_MonthSamples)
    forecast_history = {"quarters": {}, "months": {}}
    older = None
    for row in rows:
        local = row.start.astimezone(zone)
        month = local.strftime("%Y-%m")
        samples = groups[month]
        canonical = row.import_view()
        value, _ = canonical
        if value is not None and month <= current:
            if local >= cutoff:
                forecast_history["quarters"][row.start.isoformat()] = float(value / 250)
            elif older is None or local > older[0]:
                older = local, row.start, value
        if row.start + QUARTER <= now:
            samples.update(row, row.start.isoformat(), canonical)
    if not forecast_history["quarters"] and older is not None:
        # Preserve the stale-history diagnostic when all observations are old.
        forecast_history["quarters"][older[1].isoformat()] = float(older[2] / 250)

    def summarize(month):
        start, end = month_bounds(month, zone)
        closed = max(0, (min(quarter_start(now), end) - start) // QUARTER)
        samples = groups[month]
        peaks = samples.peaks
        if month in summaries:
            summary = summaries[month]
            legacy = (float(_nonnegative(summary["peak_kw"])), summary["peak_at"])
            if "legacy_estimate" not in peaks or legacy[0] > peaks["legacy_estimate"][0]:
                peaks["legacy_estimate"] = legacy
        estimated = ((value, stamp or "", key) for key, (value, stamp) in peaks.items()
                     if key in ("power_estimated", "legacy_estimate"))
        selected = samples.selected or max(estimated, default=None)
        kind = selected[2] if selected else None
        return {
            "peak_kw": selected[0] if selected else None, "peak_at": (selected[1] or None) if selected else None,
            "estimated": kind in ("power_estimated", "legacy_estimate"),
            "measurement_quality": kind, "peaks_kw_by_quality": {key: value[0] for key, value in peaks.items()},
            "measured_quarters": samples.measured, "elapsed_quarters": closed,
            "expected_quarters": (end - start) // QUARTER,
            "measurement_coverage": samples.measured / closed if closed else None,
            "month_maximum_complete": now >= end and samples.measured == (end - start) // QUARTER,
            "billing_authoritative": now >= end and samples.authoritative == (end - start) // QUARTER,
        }

    views = {month: summarize(month) for month in groups.keys() | summaries.keys() | {current, month_before(current)}}
    for month, row in views.items():
        if row["peak_kw"] is not None:
            forecast_history["months"][month] = {"peak_kw": row["peak_kw"], "peak_at": row["peak_at"]}
    forecast = next_month_forecast(forecast_history, current, zone_name)
    forecast["history_quality"] = "quality_ranked_measured_power_or_legacy"
    return {"current": views[current], "previous": views[month_before(current)], "next": forecast}


def _display_amount(direction):
    if direction.measured_wh is not None:
        return direction.measured_wh
    return direction.estimated_wh


def quarter_display(quarter, now, limit_kw, power_w=None):
    imported = _display_amount(quarter.imported)
    exported = _display_amount(quarter.exported)
    limit_kw = float(limit_kw)
    if not isfinite(limit_kw) or limit_kw <= 0:
        raise ValueError("invalid_precision_grid_limit")
    elapsed = (quarter.observed_until - quarter.start).total_seconds()
    forecast_rest = (quarter.end - quarter.observed_until).total_seconds()
    remaining = max(0.0, (quarter.end - now).total_seconds())
    energy = float(imported) / 1000 if imported is not None else None
    upper = quarter.imported.planning_upper_wh
    # An elapsed-time bound cannot cover unseen energy since the checkpoint.
    budget = grid_budget(limit_kw, remaining, energy,
                         float(upper) / 1000 if upper is not None and now == quarter.observed_until else None)
    attributes = budget.attributes()
    estimated_budget = attributes["heuristic_remaining_kwh"]
    attributes["heuristic_allowed_kw"] = (
        estimated_budget * 3600 / forecast_rest if estimated_budget is not None and forecast_rest else None
    )
    return {
        "energy": energy, "export": float(exported) / 1000 if exported is not None else None,
        "average": energy * 3600 / elapsed if energy is not None and elapsed > 0 else None,
        "projection": (energy + max(0.0, float(power_w)) * forecast_rest / 3_600_000) * 4
        if energy is not None and power_w is not None else None,
        **attributes,
        "planning_upper_kwh_as_of": float(upper) / 1000 if upper is not None else None,
        "measurement_lower_kwh": float(quarter.imported.lower_wh) / 1000,
        "elapsed_seconds": elapsed, "remaining_seconds": remaining,
    }


@dataclass(frozen=True)
class TariffPeriod:
    start: datetime
    settings: dict
    demand_eur_per_kw: Fraction | None = None


def precision_costs(rows, open_deltas, cutover, tariffs, now, zone_name):
    """Rebuild post-cutover costs from canonical rows, replacing old revisions."""
    zone = ZoneInfo(zone_name)
    periods = sorted(tariffs, key=lambda period: period.start)
    if (cutover.utcoffset() != timedelta(0) or cutover != quarter_start(cutover)
            or any(p.start.utcoffset() is None for p in periods)
            or len({p.start for p in periods}) != len(periods)):
        raise ValueError("invalid_precision_tariff_period")
    if len({row.start for row in rows}) != len(rows):
        raise ValueError("noncanonical_precision_intervals")

    def price(start, end, channel):
        # Quarter boundaries cover the existing tariff's hourly bands and
        # local months. Explicit tariff revisions may occur inside a quarter.
        points = {start}
        points.update(period.start for period in periods if start < period.start < end)
        mark = quarter_start(start) + QUARTER
        while mark < end:
            points.add(mark)
            mark += QUARTER
        matches = set()
        for point in points:
            period = next((period for period in reversed(periods) if period.start <= point), None)
            if period is None:
                return None
            local = point.astimezone(zone)
            rate = tariff_rate(local, period.settings)
            key = "total_ct_kwh" if channel == "import" else "export_ct_kwh"
            matches.add((local.strftime("%Y-%m"), Fraction(str(rate[key]))))
        return next(iter(matches)) if len(matches) == 1 else None

    totals = defaultdict(lambda: defaultdict(Fraction))
    occupied = defaultdict(list)
    priced_quarters = defaultdict(set)
    coverage = defaultdict(set)
    peak = defaultdict(Fraction)
    skipped = 0

    def book(channel, wh, attribution, authoritative):
        month, rate = attribution
        totals[month][channel + "_wh"] += wh
        totals[month][channel + "_eur"] += wh * rate / 100_000
        label = "authoritative" if authoritative else "local_meter"
        totals[month][label + "_" + channel + "_wh"] += wh

    for row in rows:
        end = row.start + QUARTER
        if row.start < cutover or end > now:
            continue
        for channel, measured, authoritative in (
            ("import", row.import_wh, row.authoritative_import_wh),
            ("export", row.export_wh, row.authoritative_export_wh),
        ):
            wh = authoritative if authoritative is not None else measured
            if wh is None:
                continue
            occupied[channel].append((row.start, end))
            match = price(row.start, end, channel)
            if match is None:
                skipped += 1
            else:
                book(channel, wh, match, authoritative is not None)
                priced_quarters[match[0], channel].add(row.start)
            if channel == "import":
                month = row.start.astimezone(zone).strftime("%Y-%m")
                coverage[month].add(row.start)
                peak[month] = max(peak[month], wh / 250)

    # A candidate may appear on multiple interval rows; one canonical delta
    # receives at most one booking, and only if its entire span is unoccupied.
    for delta in sorted(set(open_deltas), key=lambda row: (row.channel, row.start, row.end, row.source_id, row.epoch)):
        if delta.end <= cutover or delta.end > now:
            continue
        match = price(delta.start, delta.end, delta.channel) if delta.start >= cutover else None
        if (match is None or delta.error_wh is None or delta.error_wh != 0
                or any(left < delta.end and delta.start < right for left, right in occupied[delta.channel])):
            skipped += 1
            continue
        book(delta.channel, delta.wh, match, False)
        occupied[delta.channel].append((delta.start, delta.end))

    result = {}
    for month in sorted(totals.keys() | coverage.keys()):
        start, end = month_bounds(month, zone)
        charges = {period.demand_eur_per_kw for period in periods if start < period.start < end}
        active = next((period for period in reversed(periods) if period.start <= start), None)
        if active:
            charges.add(active.demand_eur_per_kw)
        rate = next(iter(charges)) if len(charges) == 1 and active else None
        complete = cutover <= start and now >= end and len(coverage[month]) == (end - start) // QUARTER
        bucket = totals[month]
        elapsed = max(0, (min(end, quarter_start(now)) - max(start, cutover)) // QUARTER)
        energy_complete = elapsed > 0 and all(
            len(priced_quarters[month, channel]) == elapsed for channel in ("import", "export")
        )
        result[month] = {
            **{key: float(value) for key, value in bucket.items()},
            "net_energy_eur": float(bucket["import_eur"] - bucket["export_eur"]) if energy_complete else None,
            "energy_coverage_complete": energy_complete,
            "observed_peak_kw": float(peak[month]) if coverage[month] else None,
            "demand_eur": float(peak[month] * rate) if complete and rate is not None else None,
            "demand_coverage_complete": complete,
        }
    return {"cutover_utc": cutover.isoformat(), "months": result, "unallocated_items": skipped,
            "billing_quality": "precision_preview_not_invoice"}
