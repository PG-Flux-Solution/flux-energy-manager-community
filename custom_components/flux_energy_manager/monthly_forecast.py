"""Pure monthly peak history and next-month forecast (no external sensors)."""
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from math import isfinite
from zoneinfo import ZoneInfo

MAX_HISTORY_DAYS = 400
MIN_DAYS_FOR_FORECAST = 14
MIN_QUARTERS_FOR_FORECAST = 96


def _local(iso, timezone_name):
    dt = datetime.fromisoformat(iso)
    if dt.tzinfo is None:
        raise ValueError("timezone_required")
    return dt.astimezone(ZoneInfo(timezone_name))


def empty_history():
    return {"version": 1, "quarters": {}, "months": {}}


def _valid_month_peak(value):
    """Return a safe month summary, or None for damaged persisted data."""
    if not isinstance(value, dict):
        return None
    try:
        peak = float(value["peak_kw"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    if not isfinite(peak) or peak < 0:
        return None
    return {"peak_kw": peak, "peak_at": value.get("peak_at")}


def record_quarter(history, quarter, timezone_name="Europe/Vienna"):
    """Idempotent ingestion. A quarter belongs to its LOCAL start month."""
    start = _local(quarter["start"], timezone_name)
    end = _local(quarter["end"], timezone_name)
    if end.astimezone(timezone.utc) - start.astimezone(timezone.utc) != timedelta(minutes=15):
        raise ValueError("invalid_quarter_duration")
    # A billed quarter must begin on a real 00/15/30/45-minute boundary.
    # Check in UTC to remain unambiguous during daylight-saving transitions.
    utc_start = start.astimezone(timezone.utc)
    if utc_start.minute % 15 or utc_start.second or utc_start.microsecond:
        raise ValueError("invalid_quarter_boundary")
    value = float(quarter["average_kw"])
    if not isfinite(value) or value < 0 or not quarter.get("estimated", False):
        raise ValueError("invalid_quarter")
    key = start.isoformat()
    if key in history["quarters"]:
        return False
    month = start.strftime("%Y-%m")
    history["quarters"][key] = round(value, 6)
    previous = _valid_month_peak(history["months"].get(month))
    if previous is None or value > previous["peak_kw"]:
        history["months"][month] = {"peak_kw": round(value, 6), "peak_at": key}
    return True


def prune(history, current_month, timezone_name="Europe/Vienna"):
    """Retain 400 days of quarter samples; preserve monthly summaries."""
    today = datetime.fromisoformat(current_month + "-01").replace(tzinfo=ZoneInfo(timezone_name))
    cutoff = today - timedelta(days=MAX_HISTORY_DAYS)
    retained = {}
    for stamp, value in history["quarters"].items():
        try:
            local = _local(stamp, timezone_name)
            numeric = float(value)
        except (TypeError, ValueError, OverflowError):
            continue
        if isfinite(numeric) and numeric >= 0 and local >= cutoff:
            retained[stamp] = numeric
    history["quarters"] = retained


def month_before(month):
    year, number = map(int, month.split("-"))
    return f"{year-1:04d}-12" if number == 1 else f"{year:04d}-{number-1:02d}"


def month_after(month):
    year, number = map(int, month.split("-"))
    return f"{year+1:04d}-01" if number == 12 else f"{year:04d}-{number+1:02d}"


def _quantile(values, q):
    ordered = sorted(values)
    index = (len(ordered) - 1) * q
    lo = int(index)
    hi = min(lo + 1, len(ordered) - 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (index - lo)


def next_month_forecast(history, current_month, timezone_name="Europe/Vienna"):
    """Forecast a monthly maximum, not an average consumption.

    Blend recent daily peaks, time-of-week distributions, and seasonal
    month-to-month peak ratios where historical coverage permits.
    Uncertainty reflects daily peak dispersion, not a statistical guarantee.
    """
    target = month_after(current_month)
    current_end = datetime.fromisoformat(target + "-01").replace(tzinfo=ZoneInfo(timezone_name))
    cutoff = current_end - timedelta(days=90)
    last = None
    quarters = 0
    by_day = {}
    by_slot = defaultdict(list)
    for stamp, value in history.get("quarters", {}).items():
        try:
            local = _local(stamp, timezone_name)
            numeric = float(value)
        except (TypeError, ValueError, OverflowError):
            # A damaged persisted sample must not break the entire forecast.
            continue
        if not isfinite(numeric) or numeric < 0 or local >= current_end:
            continue
        if last is None or local > last:
            last = local
        if local >= cutoff:
            day = local.date()
            by_day[day] = max(by_day.get(day, 0), numeric)
            by_slot[(local.weekday() >= 5, local.hour * 4 + local.minute // 15)].append(numeric)
            quarters += 1
    if last is None:
        return {"status": "insufficient_data", "target_month": target, "days": 0, "quarters": 0}
    # Do not extrapolate an old history as though it were recent.
    if last < current_end - timedelta(days=45):
        return {"status": "insufficient_data", "target_month": target, "days": 0, "quarters": 0, "reason": "stale_history"}
    days = len(by_day)
    if days < MIN_DAYS_FOR_FORECAST or quarters < MIN_QUARTERS_FOR_FORECAST:
        return {"status": "insufficient_data", "target_month": target, "days": days, "quarters": quarters}
    daily_peaks = list(by_day.values())
    # Conservative tail of daily maxima captures rare peaks better than
    # the arithmetic mean; avoid treating a single outlier as a certainty.
    tail = _quantile(daily_peaks, .90)
    slot_tail = max((_quantile(v, .90) for v in by_slot.values() if len(v) >= 3), default=tail)
    estimate = .75 * tail + .25 * slot_tail
    # Apply a bounded seasonal adjustment only if matching prior-year
    # months have stored peak summaries.
    last_year_current = f"{int(current_month[:4])-1:04d}{current_month[4:]}"
    last_year_target = f"{int(target[:4])-1:04d}{target[4:]}"
    months = history.get("months", {})
    prior_current = (_valid_month_peak(months.get(last_year_current)) or {}).get("peak_kw", 0)
    prior_target = (_valid_month_peak(months.get(last_year_target)) or {}).get("peak_kw", 0)
    seasonal_factor = 1.0
    if prior_current > 0 and prior_target > 0:
        seasonal_factor = max(.75, min(1.35, prior_target / prior_current))
    estimate *= seasonal_factor
    spread = max(.15 * estimate, (_quantile(daily_peaks, .90) - _quantile(daily_peaks, .10)) / 2)
    return {
        "status": "provisional" if days < 45 else "estimated",
        "target_month": target,
        "peak_kw": round(estimate, 3),
        "low_kw": round(max(0, estimate - spread), 3),
        "high_kw": round(estimate + spread, 3),
        "days": days, "quarters": quarters,
        "seasonal_factor": round(seasonal_factor, 3),
        "method": "daily_peak_p90_and_weekly_slot_p90",
        "confidence": "heuristic_range_not_guaranteed",
    }


def month_metrics(history, current_month, timezone_name="Europe/Vienna"):
    previous = month_before(current_month)
    return {
        "previous": _valid_month_peak(history.get("months", {}).get(previous)),
        "current": _valid_month_peak(history.get("months", {}).get(current_month)),
        "next": next_month_forecast(history, current_month, timezone_name),
    }
