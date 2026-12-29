"""Opt-in tariff profiles stored as append-only HA config-entry options."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal, ROUND_HALF_UP, localcontext
from hashlib import sha256
import json
from zoneinfo import ZoneInfo

from .austrian_grid_tariff import AustrianRules, PeakYear, RegionalSwitch, existing_connection_power
from .grid_tariff import (
    CALCULATION, ManualRules, Price, PriceStatus, Scope, TariffBook,
    Version, Window, demand_cost, peak_savings, quantity, utc,
)
from .tariffs import tariff_settings


HISTORY = "grid_tariff_history"
ENABLED = "grid_tariff_enabled"
PRICE_UNITS = {
    "work": "cent/kWh", "snap": "cent/kWh", "winap": "cent/kWh",
    "work_transition": "cent/kWh", "snap_transition": "cent/kWh", "winap_transition": "cent/kWh",
    "work_interruptible": "cent/kWh",
    "demand": "EUR/kW/month", "demand_above_10": "EUR/kW/month",
    "demand_transition": "EUR/kW/month", "demand_interruptible": "EUR/kW/month",
    "flat": "EUR/point/month", "export": "cent/kWh",
}
CONNECTIONS = ("metered", "legacy_unmetered", "small_metered", "small_unmetered", "interruptible")
QUARTER = timedelta(minutes=15)


def fingerprint(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def decimal_text(value):
    parsed = quantity(str(value))
    if parsed > 10**9 or abs(parsed.as_tuple().exponent) > 12:
        raise ValueError("invalid_grid_tariff_number")
    return str(parsed)


def build_record(form, legacy, now, zone_name):
    """Normalize form data without touching legacy options or deleting history."""
    now = utc(now)
    zone = ZoneInfo(zone_name)
    def parsed_day(key):
        value = form.get(key)
        return date.fromisoformat(value) if value else None

    start_day = parsed_day("valid_from")
    end_day = parsed_day("valid_to")
    effective = utc(datetime.combine(start_day, time(), zone)) if start_day else now
    end = utc(datetime.combine(end_day, time(), zone)) if end_day else None
    status = form.get("price_source", "manual")
    model = form.get("rulebook", "manual")
    level = quantity(str(form.get("level", 7)))
    if level != level.to_integral_value():
        raise ValueError("invalid_grid_tariff_level")
    previous = tariff_settings(legacy)
    prices = {key: decimal_text(form[key]) for key in PRICE_UNITS if form.get(key) not in (None, "")}
    if status == "legacy":
        if model != "manual":
            raise ValueError("legacy_prices_require_manual_rulebook")
        prices = {"work": str(previous["grid_ct"]), "snap": str(previous["grid_summer_ct"]),
                  "export": str(previous["export_ct"] * previous["export_vat_factor"])}
    switch = parsed_day("regular_from")
    payload = {
        "schema": 1, "known_at": now.isoformat(), "valid_from": effective.isoformat(),
        "valid_to": end.isoformat() if end else None, "rulebook": model, "zone": zone.key,
        "area": form.get("area", "").strip(), "connection": form.get("connection", "legacy_unmetered"),
        "level": int(level), "price_source": status, "source": form.get("source", "").strip(),
        "legal_basis": form.get("legal_basis", "").strip(), "timed_work": form.get("timed_work", False),
        "regular_from": switch.isoformat() if switch else None,
        "agreed_kw": decimal_text(form["agreed_kw"]) if form.get("agreed_kw") not in (None, "") else None,
        "flexible_kw": decimal_text(form.get("flexible_kw") or "0"),
        "small_unmetered_kw": decimal_text(form["small_unmetered_kw"])
        if form.get("small_unmetered_kw") not in (None, "") else None,
        "comparison_peak_kw": decimal_text(form["comparison_peak_kw"])
        if form.get("comparison_peak_kw") not in (None, "") else None,
        "vat_percent": decimal_text(form.get("vat_percent", previous["vat_pct"])),
        "tax_included": form.get("tax_included", False), "prices": prices,
        "legacy": previous, "peak_history": json.loads(form.get("peak_history") or "{}"),
        "peak_shaving": form.get("peak_shaving", True),
        "optimize": form.get("optimize", False),
    }
    if status == "legacy":
        payload.update(vat_percent=str(previous["vat_pct"]), tax_included=False, source="legacy_options")
    payload["revision"] = fingerprint(payload)
    decode(payload)
    return payload


@dataclass(frozen=True)
class Profile:
    revision: str
    known: datetime
    start: datetime
    end: datetime | None
    scope: Scope
    zone: str
    status: PriceStatus
    rules: object
    book: TariffBook
    source: str
    legacy: dict
    peak_history: dict
    peak_shaving: bool
    optimize: bool
    comparison_peak_kw: Decimal | None

    @property
    def simulation(self):
        return self.status == PriceStatus.DRAFT

    def component(self, at, as_of):
        local = at.astimezone(ZoneInfo(self.zone))
        # The last night is ambiguous in published guidance. Keep the
        # contested slice unallocated until the billing practice is verified.
        if (isinstance(self.rules, AustrianRules) and self.rules.timed_work_measured
                and self.scope.level == 7 and local.month == 4 and local.day == 1
                and local.year >= 2028 and local.hour < 5
                and self.rules.work_component(self.scope, local, as_of, self.simulation)
                in ("winap", "winap_transition")):
            return None
        return self.rules.work_component(self.scope, local, as_of, self.simulation)

    def price(self, component, at, as_of):
        return self.book.resolve(self.scope, component, at, as_of, simulation=self.simulation)

    def peak_basis(self):
        if self.scope.country != "AT":
            return None, "not_applicable"
        history = self.peak_history
        result = existing_connection_power(
            self.scope,
            established_on=date.fromisoformat(history["established_on"]) if history.get("established_on") else None,
            contracted_on=date.fromisoformat(history["contracted_on"]) if history.get("contracted_on") else None,
            agreed_on_2026_end_kw=history.get("agreed_on_2026_end_kw"),
            history=tuple(PeakYear(**{**row, "monthly_kw": tuple(tuple(item) for item in row["monthly_kw"])})
                          for row in history.get("years", ())),
        )
        return serial(result.power_kw), result.issue


def decode(row):
    if row["schema"] != 1 or row["revision"] != fingerprint({k: v for k, v in row.items() if k != "revision"}):
        raise ValueError("invalid_grid_tariff_history")
    known, start = (utc(datetime.fromisoformat(row[key])) for key in ("known_at", "valid_from"))
    end = utc(datetime.fromisoformat(row["valid_to"])) if row["valid_to"] else None
    if end is not None and end <= start:
        raise ValueError("invalid_grid_tariff_validity")
    zone = ZoneInfo(row["zone"])
    model = row["rulebook"]
    source = row["source"] or "configuration"
    status = PriceStatus.MANUAL if row["price_source"] == "legacy" else PriceStatus(row["price_source"])
    legal = row["legal_basis"] or None
    if status == PriceStatus.PUBLISHED and (not legal or not row["source"]):
        raise ValueError("missing_grid_tariff_source")
    scope = Scope("AT" if model == "austria_2027" else "manual", row["area"], row["level"], row["connection"])
    if (model not in ("manual", "austria_2027") or not 1 <= scope.level <= 7
            or scope.connection not in CONNECTIONS or model == "austria_2027" and (not scope.area or zone.key != "Europe/Vienna")):
        raise ValueError("invalid_grid_tariff_scope")
    switches = ()
    if row["regular_from"]:
        switch = date.fromisoformat(row["regular_from"])
        if model != "austria_2027" or scope.level != 7:
            raise ValueError("invalid_grid_tariff_switch")
        # Regional regulatory dates require evidence. An individual manual
        # assumption is allowed only as a simulation.
        switches = (RegionalSwitch(scope.area, switch, known, row["revision"], status, source, legal),)
    if model == "austria_2027":
        rules = AustrianRules(row["timed_work"], row["agreed_kw"], row.get("flexible_kw", "0"),
                              row.get("small_unmetered_kw"), switches)
    else:
        windows = (Window("snap", frozenset(range(4, 10)), time(10), time(16)),) if "snap" in row["prices"] else ()
        demand_mode = "flat" if "flat" in row["prices"] else "linear" if "demand" in row["prices"] else "none"
        rules = ManualRules(windows, demand_mode=demand_mode)
    versions = tuple(
        Version(scope, key, start, end, known, row["revision"], status, source,
                Price(value, PRICE_UNITS[key], 0 if key == "export" and row["price_source"] == "legacy"
                      else row["vat_percent"], row["tax_included"]), legal)
        for key, value in row["prices"].items()
    )
    result = Profile(row["revision"], known, start, end, scope, zone.key, status, rules, TariffBook(versions),
                     source, row["legacy"], row["peak_history"], row["peak_shaving"], row["optimize"],
                     quantity(row["comparison_peak_kw"]) if row.get("comparison_peak_kw") is not None else None)
    result.peak_basis()
    return result


def history(options):
    rows = tuple(decode(row) for row in options.get(HISTORY, ()))
    if len({row.revision for row in rows}) != len(rows):
        raise ValueError("duplicate_grid_tariff_profile")
    return rows


def select(profiles, at, as_of, *, simulation=False):
    eligible = [row for row in profiles if row.known <= as_of and row.start <= at
                and (row.end is None or at < row.end) and row.simulation == simulation]
    if not eligible:
        return None
    # A later effective version supersedes the preceding one. Among
    # corrections for the same effective time, use the latest knowledge.
    key = lambda row: (row.start, row.status == PriceStatus.MANUAL, row.known)
    best = max(eligible, key=key)
    if sum(key(row) == key(best) for row in eligible) != 1:
        raise ValueError("conflicting_grid_tariff_profiles")
    return best


def append(options, record):
    rows = list(options.get(HISTORY, ()))
    history(options)
    # Re-submitting identical values with no explicit effective date is
    # idempotent. Explicit retrospective revisions retain their own dates.
    if rows:
        ignored = {"known_at", "revision"}
        if record["known_at"] == record["valid_from"] and rows[-1]["known_at"] == rows[-1]["valid_from"]:
            ignored.add("valid_from")
        if {k: v for k, v in rows[-1].items() if k not in ignored} == {
            k: v for k, v in record.items() if k not in ignored
        }:
            return rows
    return [*rows, record]


def serial(value):
    return float(value) if value is not None else None


def amount(money):
    return {"net": serial(money.net), "gross": serial(money.gross)} if money is not None else None


def active(options, now):
    if not options.get(ENABLED):
        return None
    return select(history(options), utc(now), utc(now), simulation=options.get("grid_tariff_simulation", False))


def current_attributes(options, now):
    try:
        profile = active(options, now)
        if profile is None:
            return {"status": "tariff_unavailable"}
        now = utc(now)
        component = profile.component(now, now)
        version = profile.price(component, now, now)
        local = now.astimezone(ZoneInfo(profile.zone))
        terms = profile.rules.demand_terms(profile.scope, local, now, profile.simulation)
        flat = profile.price("flat", now, now) if terms.mode == "flat" else None
        change = profile.rules.switch(profile.scope.area, now, profile.simulation) if isinstance(profile.rules, AustrianRules) else None
        start = None
        if isinstance(profile.rules, AustrianRules) and profile.scope.level == 7 and profile.scope.connection == "legacy_unmetered":
            start = change.first_regular_day.isoformat() if change else "2027-12-01"
        basis, issue = profile.peak_basis()
        return {
            "status": "draft_simulation" if profile.simulation else "preview" if version else "price_unavailable",
            "window": ("standard" if component.startswith("work") else component.removesuffix("_transition"))
            if component else None,
            "price_revision": version.revision if version else None, "profile_revision": profile.revision,
            "price_status": profile.status.value, "source": profile.source,
            "network_work_eur_kwh": amount(version.price.charge(1, "energy")) if version else None,
            "flat_tariff_eur_per_month": amount(flat.price.charge(1, "flat")) if flat else None,
            "demand_mode": terms.mode, "peak_billing_from": start,
            "regional_revision": change.revision if change else None,
            "agreed_kw": serial(getattr(profile.rules, "agreed_kw", None)),
            "existing_connection_kw": basis, "existing_connection_status": issue,
        }
    except (ValueError, TypeError, KeyError, ArithmeticError, AttributeError):
        return {"status": "invalid_tariff_history"}


def pricing_segments(profiles, start, end, as_of, simulation):
    """Split UTC spans at option boundaries and local minute-based bands."""
    points = {start}
    points.update(edge for row in profiles for edge in (row.start, row.end) if edge and start < edge < end)
    if any(not isinstance(row.rules, ManualRules) or row.rules.windows for row in profiles):
        tick = start.replace(second=0, microsecond=0) + timedelta(minutes=1)
        while tick < end:
            points.add(tick)
            tick += timedelta(minutes=1)
    previous = None
    left = start
    for point in sorted(points):
        profile = select(profiles, point, as_of, simulation=simulation)
        component = profile.component(point, as_of) if profile else None
        state = profile, component
        if point != start and state != previous:
            yield left, point, *previous
            left = point
        previous = state
    if previous is not None:
        yield left, end, *previous


def canonical_preview(options, rows, cutoff, now, pending, zone_name):
    """Rebuild preview from canonical closed intervals without writing a ledger."""
    profiles = history(options)
    simulation = options.get("grid_tariff_simulation", False)
    zone = ZoneInfo(zone_name)
    months = defaultdict(list)
    seen = set()
    for row in rows:
        if row.start < cutoff or row.start + QUARTER > now:
            continue
        if row.start in seen:
            raise ValueError("duplicate_canonical_measurement")
        seen.add(row.start)
        months[row.start.astimezone(zone).strftime("%Y-%m")].append(row)
    results = {}
    for month, quarters in sorted(months.items()):
        first = date.fromisoformat(month + "-01")
        end_day = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
        month_start, month_end = (utc(datetime.combine(day, time(), zone)) for day in (first, end_day))
        elapsed = (min(now.replace(minute=now.minute // 15 * 15, second=0, microsecond=0), month_end)
                   - max(cutoff, month_start)) // QUARTER
        grouped = defaultdict(Decimal)
        sources = defaultdict(int)
        selected_revisions = set()
        priced = defaultdict(int)
        imports = []
        for row in quarters:
            end = row.start + QUARTER
            segments = tuple(pricing_segments(profiles, row.start, end, now, simulation))
            for channel in ("import", "export"):
                authoritative = getattr(row, "authoritative_" + channel + "_wh")
                measured = getattr(row, channel + "_wh")
                wh = authoritative if authoritative is not None else measured
                if channel == "import" and wh is not None:
                    imports.append(wh)
                if wh is None:
                    continue
                quality = getattr(row, "authority_" + channel + "_quality")
                label = "authority_" + (quality or "unclassified") if authoritative is not None else "local_measured"
                sources[channel + "_" + label] += 1
                versions = {profile.price(component if channel == "import" else "export", left, now)
                            if profile and (component is not None or channel == "export") else None
                            for left, _, profile, component in segments}
                if len(versions) != 1 or None in versions:
                    continue
                version = versions.pop()
                with localcontext(CALCULATION):
                    grouped[channel, version] += Decimal(wh.numerator) / Decimal(wh.denominator) / 1000
                priced[channel] += 1
                selected_revisions.add(version.revision)
        costs = {}
        for (channel, version), kwh in sorted(grouped.items(), key=lambda item: (item[0][0], item[0][1].revision, item[0][1].component)):
            profile = next(row for row in profiles if row.revision == version.revision)
            with localcontext(CALCULATION):
                if channel == "import" and getattr(profile.rules, "round_billing_quantities", False):
                    kwh = kwh.quantize(Decimal(1), rounding=ROUND_HALF_UP)
                money = version.price.charge(kwh, "energy")
                costs[channel] = costs[channel] + money if channel in costs else money
        with localcontext(CALCULATION):
            peak = max(imports) if imports else None
            peak = Decimal(peak.numerator) / Decimal(peak.denominator) / 250 if peak is not None else None
        profiles_in_month = {selected.revision if selected else None
                             for selected in profiles_for_span(profiles, month_start, month_end, now, simulation)}
        profile = select(profiles, month_start, now, simulation=simulation)
        demand = None
        comparison = None
        projected = None
        billing_issue = "mixed_tariff_month" if len(profiles_in_month) != 1 else "tariff_unavailable"
        if profile and len(profiles_in_month) == 1 and profile.zone == zone.key:
            complete = cutoff <= month_start and now >= month_end and len(imports) == (month_end - month_start) // QUARTER
            demand = demand_cost(profile.book, profile.rules, profile.scope, profile.zone, first, end_day,
                                 peak, as_of=now, complete=complete, simulation=simulation)
            billing_issue = demand.issue
            if peak is not None and demand.issue == "incomplete_peak":
                projected = demand_cost(profile.book, profile.rules, profile.scope, profile.zone, first, end_day,
                                        peak, as_of=now, complete=True, simulation=simulation)
            if demand.mode in ("flat", "none", "rated_tiered"):
                comparison = peak_savings(demand, demand)
            elif demand.demand is not None and profile.comparison_peak_kw is not None:
                reduced = demand_cost(profile.book, profile.rules, profile.scope, profile.zone, first, end_day,
                                      min(peak, profile.comparison_peak_kw), as_of=now, complete=True,
                                      simulation=simulation)
                comparison = peak_savings(demand, reduced)
        revision = fingerprint(sorted((row.start.isoformat(), row.revision, row.authority_revision) for row in quarters))
        results[month] = {
            "import_work_eur": amount(costs.get("import")), "export_credit_eur": amount(costs.get("export")),
            "import_complete": elapsed > 0 and priced["import"] == elapsed,
            "export_complete": elapsed > 0 and priced["export"] == elapsed,
            "expected_intervals": elapsed, "priced_intervals": dict(priced), "measurement_sources": dict(sources),
            "measurement_revision": revision, "tariff_revisions": sorted(selected_revisions),
            "replacement_value_classification": (
                "provider_declared" if any(key.endswith("_statutory_replacement") for key in sources)
                else "unclassified_authority" if any(key.endswith("_unclassified") for key in sources)
                else "no_declared_replacement"
            ),
            "observed_peak_kw": serial(peak), "billed_kw": serial(demand.billed_kw) if demand else None,
            "demand_eur": amount(demand.demand) if demand else None,
            "transition_flat_eur": amount(demand.flat) if demand else None,
            "projected_demand_at_observed_peak_eur": amount(projected.demand) if projected else None,
            "billing_issue": billing_issue, "peak_savings_eur": amount(comparison),
        }
    current = now.astimezone(zone).strftime("%Y-%m")
    next_day = (date.fromisoformat(current + "-28") + timedelta(days=4)).replace(day=1)
    following = (next_day.replace(day=28) + timedelta(days=4)).replace(day=1)
    left, right = (utc(datetime.combine(day, time(), zone)) for day in (next_day, following))
    future = None
    future_profiles = profiles_for_span(profiles, left, right, now, simulation)
    profile = future_profiles[0]
    if profile and profile.zone == zone.key and all(row == profile for row in future_profiles):
        observed = results.get(current, {}).get("observed_peak_kw")
        prediction = demand_cost(profile.book, profile.rules, profile.scope, profile.zone, next_day, following,
                                 str(observed) if observed is not None else None, as_of=now,
                                 complete=observed is not None, simulation=simulation)
        future = {"month": next_day.strftime("%Y-%m"), "basis": "current_observed_peak_scenario",
                  "observed_reference_kw": observed, "demand_eur": amount(prediction.demand),
                  "flat_eur": amount(prediction.flat), "issue": prediction.issue,
                  "profile_revision": profile.revision}
    return {"status": "draft_simulation" if simulation else "grid_tariff_cost_preview",
            "billing_quality": "preview_not_invoice", "cutover_utc": cutoff.isoformat(),
            "pending_open_deltas": pending, "months": results, "next_month_scenario": future}


def profiles_for_span(profiles, start, end, as_of, simulation=False):
    edges = {start, *(edge for row in profiles for edge in (row.start, row.end)
                      if edge and start < edge < end)}
    return tuple(select(profiles, edge, as_of, simulation=simulation) for edge in sorted(edges))


def planner_prices(options, start, end, settings):
    """Return one tariff basis for both advisory backends."""
    profiles = history(options)
    active_profile = select(profiles, start, start)
    if active_profile is None or not active_profile.optimize or options.get("grid_tariff_simulation"):
        return None
    result = []
    unavailable = False
    for left, right, profile, component in pricing_segments(profiles, start, end, start, False):
        work = profile.price(component, left, start) if profile and component else None
        export = profile.price("export", left, start) if profile else None
        if work is None or export is None:
            unavailable = True
            continue
        buy = work.price.charge(1, "energy").gross * 100
        sell = export.price.charge(1, "energy").gross * 100
        buy += Decimal(str(settings["energy_ct"])) + Decimal(str(
            settings["electricity_tax_ct"] + settings["renewables_ct"] + settings["loss_contribution_ct"]
        )) * (1 + Decimal(str(settings["vat_pct"])) / 100)
        result.append(((left - start).total_seconds(), (right - start).total_seconds(),
                       float(buy), float(sell), work.revision, work.component))
    revision = fingerprint([active_profile.revision, sorted({(row[4], row[5]) for row in result}), unavailable])
    demand = []
    zone = ZoneInfo(active_profile.zone)
    cursor = start.astimezone(zone).date().replace(day=1)
    while cursor <= (end - timedelta(microseconds=1)).astimezone(zone).date():
        following = (cursor.replace(day=28) + timedelta(days=4)).replace(day=1)
        left, right = (utc(datetime.combine(day, time(), zone)) for day in (cursor, following))
        month = cursor.strftime("%Y-%m")
        profile = select(profiles, left, start)
        if profile is not None and all(row == profile for row in profiles_for_span(profiles, left, right, start)):
            context = demand_cost(profile.book, profile.rules, profile.scope, profile.zone, cursor, following,
                                  0, as_of=start, complete=True)
            if context.mode in ("none", "flat", "rated_tiered"):
                demand.append((month, 0., 0., 0., 0.))
            elif context.issue is None:
                terms = profile.rules.demand_terms(profile.scope, left.astimezone(zone), start, False)
                slopes = [float(row.price.charge(1, "demand").gross) for row in context.prices]
                demand.append((month, float(terms.minimum_kw), float(terms.tier_kw or 0),
                               slopes[0], slopes[-1]))
        cursor = following
    if unavailable:
        result = [(0., (end - start).total_seconds(), 0., 0., revision, "unavailable")]
    return tuple(result), revision, active_profile.peak_shaving, tuple(demand), not unavailable
