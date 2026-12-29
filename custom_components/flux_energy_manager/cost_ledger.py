"""Counter-delta energy cost ledger.

Pure Python, independent of Home Assistant. Values are estimates between
observations: the current interval's tariff is applied to the entire delta.
Never interpolate across a counter reset or a missing measurement.
"""
from datetime import datetime, timedelta, timezone
from calendar import monthrange
from math import isfinite
from .tariffs import tariff_rate, fixed_monthly


def new_ledger():
    return {"last": None, "first_observed": None, "days": {}, "months": {}, "years": {},
            "skipped_intervals": 0, "estimated_intervals": 0}


def _numbers(import_kwh, export_kwh):
    imp, exp = float(import_kwh), float(export_kwh)
    if not all(isfinite(x) and x >= 0 for x in (imp, exp)):
        raise ValueError("invalid_counter")
    return imp, exp


def observe(ledger, when, import_kwh, export_kwh, settings,
            max_gap_seconds=3600):
    """Update mutable ledger from monotonically increasing import/export counters.

    A skipped interval establishes a new baseline, never invents consumption.
    Counters must be sampled in local timezone; dates follow that timezone.
    """
    if not isinstance(when, datetime) or when.tzinfo is None or when.utcoffset() is None:
        raise ValueError("timezone_required")
    imp, exp = _numbers(import_kwh, export_kwh)
    previous = ledger.get("last")
    if previous is None:
        if not ledger.get("first_observed"):
            ledger["first_observed"] = when.isoformat()
        ledger["last"] = {"when": when.isoformat(), "import_kwh": imp,
                          "export_kwh": exp}
        return {"status": "baseline_initialized"}
    try:
        prior_when = datetime.fromisoformat(previous["when"])
        prior_imp, prior_exp = _numbers(previous["import_kwh"],
                                      previous["export_kwh"])
        seconds = (when.astimezone(timezone.utc) -
                   prior_when.astimezone(timezone.utc)).total_seconds()
    except (KeyError, ValueError, TypeError, OverflowError):
        ledger["skipped_intervals"] += 1
        ledger["last"] = {"when": when.isoformat(), "import_kwh": imp,
                          "export_kwh": exp}
        return {"status": "skipped_invalid_baseline"}
    delta_imp = imp - prior_imp
    delta_exp = exp - prior_exp
    # Validate tariff before mutating the baseline: invalid options must not
    # silently discard a valid interval.
    rate = tariff_rate(when, settings)
    ledger["last"] = {"when": when.isoformat(), "import_kwh": imp,
                      "export_kwh": exp}
    if (seconds <= 0 or seconds > max_gap_seconds or
            delta_imp < 0 or delta_exp < 0 or
            prior_when.date() != when.date() or
            tariff_rate(prior_when, settings)["summer_low"] != rate["summer_low"]):
        # A day boundary is not attributed entirely to the following day.
        # Missing data or crossing a tariff boundary is safer than\n        # assigning the entire interval to an incorrect tariff.
        ledger["skipped_intervals"] += 1
        return {"status": "skipped_gap_reset_or_day_boundary"}

    import_cost = delta_imp * rate["total_ct_kwh"] / 100
    export_credit = delta_exp * rate["export_ct_kwh"] / 100
    _book(ledger, when, delta_imp, delta_exp, import_cost, export_credit)
    return {"status": "estimated", "import_kwh": delta_imp,
            "export_kwh": delta_exp, "import_cost_eur": round(import_cost, 5),
            "export_credit_eur": round(export_credit, 5),
            "net_variable_cost_eur": round(import_cost - export_credit, 5),
            "assumption": "interval_valued_at_end_tariff"}


def _book(ledger, when, delta_imp, delta_exp, import_cost, export_credit):
    day = when.date().isoformat()
    month = when.strftime("%Y-%m")
    year = str(when.year)
    for bucket, key in (("days", day), ("months", month), ("years", year)):
        record = ledger[bucket].setdefault(key, {
            "import_kwh": 0.0, "export_kwh": 0.0,
            "import_cost_eur": 0.0, "export_credit_eur": 0.0,
            "estimated_intervals": 0,
        })
        record["import_kwh"] += delta_imp
        record["export_kwh"] += delta_exp
        record["import_cost_eur"] += import_cost
        record["export_credit_eur"] += export_credit
        record["estimated_intervals"] += 1
    ledger["estimated_intervals"] += 1


def observe_sources(ledger, reports, settings):
    """Price each meter's progress only within a supported calendar and price interval.

    HA state-change timestamps bound observed delivery, not physical consumption.
    Repeated unchanged readings never move the last progress timestamp.
    """
    reports = tuple(None if report is None else (report[0], float(report[1])) for report in reports)
    if len(reports) != 2 or not any(reports) or any(
        stamp.utcoffset() is None or not isfinite(value) or value < 0
        for stamp, value in (report for report in reports if report is not None)
    ):
        raise ValueError("invalid_meter_report")
    previous = ledger.get("last")
    sources = ledger.setdefault("meter_progress", {})
    unresolved = ledger.setdefault("unallocated_kwh", {"import": 0.0, "export": 0.0})
    status = "unchanged"
    for (channel, rate_key), report in zip(
        (("import", "total_ct_kwh"), ("export", "export_ct_kwh")), reports, strict=True,
    ):
        anchor = sources.get(channel)
        if anchor is None and previous:
            anchor = {"stamp": previous["when"], "value": previous[channel + "_kwh"], "tariff": None}
        if report is None:
            if anchor is not None:
                sources[channel] = anchor if anchor["tariff"] == settings else {**anchor, "tariff": None}
            continue
        stamp, value = report
        if anchor is None:
            sources[channel] = {"stamp": stamp.isoformat(), "value": value, "tariff": dict(settings)}
            ledger["first_observed"] = ledger.get("first_observed") or stamp.isoformat()
            status = "baseline_initialized"
            continue
        start = datetime.fromisoformat(anchor["stamp"]).astimezone(stamp.tzinfo)
        if value == anchor["value"]:
            sources[channel] = anchor if anchor["tariff"] == settings else {**anchor, "tariff": None}
            continue
        if stamp.astimezone(timezone.utc) <= start.astimezone(timezone.utc):
            status = "out_of_order_counter"
            continue
        delta = value - anchor["value"]
        sources[channel] = {"stamp": stamp.isoformat(), "value": value, "tariff": dict(settings)}
        if delta < 0:
            ledger["skipped_intervals"] += 1
            status = "counter_reset"
            continue
        rate = tariff_rate(stamp, settings)[rate_key]
        same_day = start.date() == stamp.date()
        boundaries = (stamp.replace(hour=h, minute=0, second=0, microsecond=0) for h in (10, 16))
        constant = same_day and all(
            tariff_rate(at, settings)[rate_key] == rate
            for at in (start, *(point for point in boundaries if start < point <= stamp))
        )
        if anchor["tariff"] != settings or not constant:
            unresolved[channel] += delta
            ledger["skipped_intervals"] += 1
            status = "unallocated_energy"
            continue
        cost = delta * rate / 100
        if channel == "import":
            _book(ledger, stamp, delta, 0, cost, 0)
        else:
            _book(ledger, stamp, 0, delta, 0, cost)
        if status not in {"unallocated_energy", "counter_reset", "out_of_order_counter"}:
            status = "estimated"
    ledger["last"] = None
    return {"status": status}


def totals(ledger, period, key):
    if period not in ("days", "months", "years"):
        raise ValueError("invalid_period")
    row = ledger.get(period, {}).get(key, {})
    return {
        "import_kwh": round(row.get("import_kwh", 0), 3),
        "export_kwh": round(row.get("export_kwh", 0), 3),
        "import_cost_eur": round(row.get("import_cost_eur", 0), 2),
        "export_credit_eur": round(row.get("export_credit_eur", 0), 2),
        "net_variable_cost_eur": round(
            row.get("import_cost_eur", 0) - row.get("export_credit_eur", 0), 2),
        "estimated_intervals": row.get("estimated_intervals", 0),
        "fixed_charges_included": False,
    }


def ensure_meter_identity(ledger, import_entity, export_entity):
    """Reset only the counter baseline if either physical meter changes.

    Historical day/month/year totals are retained; a changed counter must
    never be subtracted from a reading belonging to another entity.
    """
    current = {"import": str(import_entity), "export": str(export_entity)}
    if ledger.get("meter_ids") == current:
        return False
    ledger["meter_ids"] = current
    ledger["last"] = None
    ledger.pop("meter_progress", None)
    return True


def managed_baseline_interrupted(ledger, reports, max_gap_seconds=3600):
    """Keep the original anchor when continuity cannot be established."""
    for channel, report in zip(("import", "export"), reports, strict=True):
        if report is None:
            continue
        stamp, reading = report
        anchor = ledger.get("meter_progress", {}).get(channel)
        if anchor is None and (last := ledger.get("last")) is not None:
            anchor = {"stamp": last["when"], "value": last[channel + "_kwh"]}
        if anchor is None:
            continue
        age = (stamp.astimezone(timezone.utc) - datetime.fromisoformat(anchor["stamp"])).total_seconds()
        if reading < anchor["value"] or (reading != anchor["value"] and age > max_gap_seconds):
            return True
    return False


def restore_ledger(saved):
    """Validate stored data without trusting malformed or partial records."""
    empty = new_ledger()
    if not isinstance(saved, dict):
        return empty
    discarded = 0
    for bucket in ("days", "months", "years"):
        rows = saved.get(bucket)
        if not isinstance(rows, dict):
            return empty
        cleaned = {}
        for key, record in rows.items():
            if not isinstance(key, str) or not isinstance(record, dict):
                discarded += 1
                continue
            try:
                fields = ("import_kwh", "export_kwh",
                          "import_cost_eur", "export_credit_eur")
                # Missing cost fields must not silently become zero:
                # that would understate historic bills after a restart.
                if any(field not in record for field in fields):
                    discarded += 1
                    continue
                values = {field: float(record[field])
                          for field in fields}
                count = record.get("estimated_intervals", 0)
                if (not all(isfinite(v) and v >= 0 for v in values.values())
                        or type(count) is not int or count < 0):
                    discarded += 1
                    continue
                cleaned[key] = {**values, "estimated_intervals": count}
            except (ValueError, TypeError, OverflowError):
                discarded += 1
                continue
        empty[bucket] = cleaned
    empty["discarded_saved_records"] = discarded + max(0, saved.get("discarded_saved_records", 0)) if type(saved.get("discarded_saved_records", 0)) is int else discarded
    for field in ("skipped_intervals", "estimated_intervals"):
        value = saved.get(field, 0)
        empty[field] = value if type(value) is int and value >= 0 else 0
    previous = saved.get("last")
    if isinstance(previous, dict):
        try:
            timestamp = datetime.fromisoformat(previous["when"])
            if timestamp.tzinfo is None or timestamp.utcoffset() is None:
                raise ValueError("timezone_required")
            imp, exp = _numbers(previous["import_kwh"],
                                previous["export_kwh"])
            empty["last"] = {
                "when": timestamp.isoformat(), "import_kwh": imp,
                "export_kwh": exp,
            }
        except (ValueError, TypeError, KeyError, OverflowError):
            pass
    first = saved.get("first_observed")
    if isinstance(first, str):
        try:
            parsed = datetime.fromisoformat(first)
            if parsed.tzinfo is not None and parsed.utcoffset() is not None:
                empty["first_observed"] = parsed.isoformat()
        except (ValueError, OverflowError):
            pass
    meter_ids = saved.get("meter_ids")
    if (isinstance(meter_ids, dict)
            and isinstance(meter_ids.get("import"), str)
            and isinstance(meter_ids.get("export"), str)):
        empty["meter_ids"] = {
            "import": meter_ids["import"], "export": meter_ids["export"]
        }
    if "meter_progress" in saved:
        progress = saved["meter_progress"]
        if not isinstance(progress, dict) or progress.keys() - {"import", "export"}:
            raise ValueError("invalid_meter_progress")
        for row in progress.values():
            if (not isinstance(row, dict) or datetime.fromisoformat(row["stamp"]).utcoffset() is None
                    or not isfinite(row["value"]) or row["value"] < 0
                    or (row["tariff"] is not None and not isinstance(row["tariff"], dict))):
                raise ValueError("invalid_meter_progress")
        empty["meter_progress"] = progress
    if "baseline_interrupted" in saved:
        if saved["baseline_interrupted"] is not True:
            raise ValueError("invalid_baseline_interruption")
        empty["baseline_interrupted"] = True
    if "unallocated_kwh" in saved:
        energy = saved["unallocated_kwh"]
        imp, exp = _numbers(energy["import"], energy["export"])
        empty["unallocated_kwh"] = {"import": imp, "export": exp}
    if "recovery" in saved:
        recovery = saved["recovery"]
        if (not isinstance(recovery, dict)
                or recovery.get("earlier_costs") != "unknown"
                or not isinstance(recovery.get("confirmed_by"), str)
                or not recovery["confirmed_by"]
                or datetime.fromisoformat(recovery["started_at"]).utcoffset() is None):
            raise ValueError("invalid_cost_recovery")
        empty["recovery"] = dict(recovery)
    return empty


def billing_estimate(ledger, when, settings, period="month"):
    """Calendar-period estimate, including accrued fixed fees.

    Fixed monthly charges are prorated by elapsed calendar days, including
    today. Variable consumption is only measured from the first observation;
    gaps are not backfilled. Not a supplier invoice.
    """
    if period not in ("day", "month", "year"):
        raise ValueError("invalid_billing_period")
    if not isinstance(when, datetime) or when.tzinfo is None:
        raise ValueError("timezone_required")
    first_observed = ledger.get("first_observed") or "unknown_start"
    recovery = ledger.get("recovery")
    recovery_date = (datetime.fromisoformat(recovery["started_at"]).astimezone(when.tzinfo).date()
                     if recovery else None)

    def fixed_through(date, price_at):
        start = date.replace(day=1).date()
        if recovery_date is not None:
            start = max(start, recovery_date)
        days = max(0, (date.date() - start).days + 1)
        return fixed_monthly(settings, price_at) * days / monthrange(date.year, date.month)[1]

    if period == "day":
        key, bucket = when.date().isoformat(), "days"
        fraction = 1 / monthrange(when.year, when.month)[1]
        fixed = (fixed_monthly(settings, when) * fraction
                 if recovery_date is None or when.date() >= recovery_date else 0.)
    elif period == "month":
        key, bucket = when.strftime("%Y-%m"), "months"
        fixed = fixed_through(when, when)
    else:
        key, bucket = str(when.year), "years"
        fixed = 0.0
        for month in range(1, when.month + 1):
            monthly_date = when if month == when.month else when.replace(
                month=month, day=monthrange(when.year, month)[1],
            )
            # Keep the legacy price effective at the start of each month.
            fixed += fixed_through(monthly_date, monthly_date.replace(day=1))
    variable = totals(ledger, bucket, key)
    return {
        **variable,
        "fixed_accrued_eur": round(fixed, 2),
        "net_estimated_cost_eur": round(
            variable["net_variable_cost_eur"] + fixed, 2),
        "fixed_charges_included": True,
        "fixed_charge_method": "calendar_day_proration_since_recovery" if recovery else "calendar_day_proration",
        "coverage": "metered_since_first_observation_only",
        "quality": "estimate_not_invoice",
        "metered_since": first_observed,
        "missing_intervals": ledger.get("skipped_intervals", 0),
    }
