"""Immutable, validated planning inputs shared by advisory backends."""
from bisect import bisect_right
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from math import isfinite

from .tariffs import tariff_rate
from .grid_budget import PLANNING_MARGIN_KWH

DEFAULT_HORIZON_HOURS = 6
MAX_HORIZON_HOURS = 48
MAX_FORECAST_INTERVAL_S = 3600
LIVE_PV_ESTIMATE_S = 300


@dataclass(frozen=True)
class Interval:
    start: float
    end: float
    quarter: int
    pv_w: float
    forecast: bool
    buy_ct: float
    sell_ct: float
    load_w: float = 0.0


def _forecast_offsets(points, origin):
    try:
        rows = [
            ((at - origin).total_seconds(), float(power))
            for at, power in points if at.utcoffset() is not None
        ]
        if len(rows) != len(points) or any(not isfinite(w) or w < 0 for _, w in rows):
            return []
        rows.sort()
        return rows if all(a[0] < b[0] for a, b in zip(rows, rows[1:])) else []
    except (AttributeError, TypeError, ValueError, OverflowError):
        return []


def _intervals(bounds, end, now, points, live_pv_w, settings, prices=()):
    origin = now.astimezone(timezone.utc)
    forecast = _forecast_offsets(points, origin)
    timestamps = [t for t, _ in forecast]
    live_end = min(LIVE_PV_ESTIMATE_S, end)
    edges = sorted({*bounds, live_end, *(t for t in timestamps if 0 < t < end),
                    *(row[0] for row in prices)})
    price_starts = [row[0] for row in prices]
    result = []
    for start, stop in zip(edges, edges[1:]):
        index = bisect_right(timestamps, start) - 1
        covered = (
            0 <= index < len(forecast) - 1
            and timestamps[index + 1] - timestamps[index] <= MAX_FORECAST_INTERVAL_S
        )
        if covered:
            pv_w = min(forecast[index][1], forecast[index + 1][1])
            if start < live_end:
                pv_w = min(pv_w, live_pv_w)
        else:
            pv_w = live_pv_w if start < live_end else 0.0
        midpoint = (origin + timedelta(seconds=(start + stop) / 2)).astimezone(now.tzinfo)
        if prices:
            _, _, buy, sell, _, _ = prices[bisect_right(price_starts, start) - 1]
        else:
            rate = tariff_rate(midpoint, settings)
            buy, sell = rate["total_ct_kwh"], rate["export_ct_kwh"]
        result.append(Interval(
            start, stop, bisect_right(bounds, start) - 1, pv_w, covered,
            buy, sell,
        ))
    return result


def _baseline(snapshot, live, battery):
    grid = snapshot["grid_w"]
    if battery["status"] not in ("disabled", "valid"):
        raise ValueError("battery_data_unavailable")
    charging = battery.get("currently_charging_w", 0.0)
    discharging = battery.get("currently_discharging_w", 0.0)
    if not all(isfinite(value) and value >= 0 for value in (charging, discharging)):
        raise ValueError("battery_data_unavailable")
    if battery["status"] == "valid":
        soc, reserve = battery["soc_pct"], battery["reserve_pct"]
        if not (0 <= soc <= 100 and 0 <= reserve <= 100):
            raise ValueError("battery_data_unavailable")
        if soc < reserve:
            raise ValueError("battery_below_reserve")
    if live is None:
        if grid < 0:
            raise ValueError("grid_sign_unverified")
        return grid + discharging, 0.0
    pv, house = live
    if not all(isfinite(v) and v >= 0 for v in (pv, house)):
        raise ValueError("pv_or_house_data_unavailable")
    expected_grid = house + charging - discharging - pv
    tolerance = max(300.0, 0.15 * max(pv, house, charging, discharging))
    if abs(grid - expected_grid) > tolerance or (
        abs(grid) > 100 and abs(expected_grid) > 100 and grid * expected_grid < 0
    ):
        raise ValueError("power_balance_inconsistent")
    return max(0.0, grid, house + charging), pv


@dataclass(frozen=True)
class PlanningDevice:
    id: str
    priority: int
    activity: str
    watts: float | None
    duration_s: float | None


@dataclass(frozen=True)
class PlanningInputs:
    origin: datetime
    local_time: datetime
    horizon_s: int
    bounds: tuple[float, ...]
    months: tuple[str, ...]
    month_peaks: tuple[tuple[str, float], ...]
    intervals: tuple[Interval, ...]
    devices: tuple[PlanningDevice, ...]
    base_quarter_kwh: tuple[float, ...]
    gross_w: float
    reserve_w: float
    limit_kw: float
    used_kwh: float
    initial_margin_kwh: float
    expires_at: datetime
    battery_soc_pct: float | None
    battery_reserve_pct: float | None
    strategy: str
    measurement_revision: str | None = None
    budget_quality: str = "legacy"
    tariff_revision: str | None = None
    peak_shaving: bool = True
    demand_prices: tuple[tuple[str, float, float, float, float], ...] = ()
    tariff_prices_available: bool = True


def demand_delta(data, peaks, reference):
    if data.tariff_revision is None:
        return None
    prices = {row[0]: row[1:] for row in data.demand_prices}
    if any(month not in prices for month in peaks):
        return None
    total = 0.0
    for month, peak in peaks.items():
        minimum, tier, low, high = prices[month]
        base = max(minimum, reference[month])
        total += low * max(0., peak - base) + (high - low) * max(0., peak - max(base, tier))
    return total


def _planning_devices(profiles, activities):
    devices = []
    for item in sorted(profiles, key=lambda p: (p["priority"], p["id"])):
        try:
            watts, duration = float(item["watts"]), float(item["minutes"]) * 60
        except (KeyError, TypeError, ValueError, OverflowError):
            watts = duration = 0.0
        if not isfinite(watts) or watts <= 0 or not isfinite(duration) or duration <= 0:
            watts = duration = None
        devices.append(PlanningDevice(
            item["id"], item["priority"], activities.get(item["id"], "unverified"), watts, duration,
        ))
    if len({device.id for device in devices}) != len(devices):
        raise ValueError("duplicate_device")
    return tuple(devices)


def prepare_planning(snapshot, profiles, activities, *, now, settings, battery, live=None,
                     forecast_points=(), month_peaks=None, horizon_hours=DEFAULT_HORIZON_HOURS,
                     reserve_w=200, strategy="balanced", grid_tariff_options=None):
    """Normalize one snapshot. Missing forecasts retain the conservative basis."""
    if snapshot["status"] != "valid":
        raise ValueError(snapshot.get("reason"))
    try:
        remaining, used, limit, grid, power_age, energy_age = (
            float(snapshot[k]) for k in
            ("remaining_s", "used_kwh", "limit_kw", "grid_w", "power_age_s", "energy_age_s")
        )
        reserve = float(reserve_w)
    except (KeyError, TypeError, ValueError, OverflowError):
        raise ValueError("invalid_planning_inputs")
    if (
        now.utcoffset() is None
        or not all(isfinite(v) for v in (remaining, used, limit, grid, power_age, energy_age, reserve))
        or not (0 < remaining <= 900 and used >= 0 and limit > 0 and reserve >= 0 and 0 <= power_age <= 60)
        or energy_age < 0 or (snapshot.get("quarter_source") != "flux_internal" and energy_age > 120)
        or type(horizon_hours) is not int or not 1 <= horizon_hours <= MAX_HORIZON_HOURS
        or strategy not in ("balanced", "pv_priority", "peak_priority")
    ):
        raise ValueError("invalid_planning_inputs")
    try:
        gross, pv_now = _baseline({**snapshot, "grid_w": grid}, live, battery)
    except (ValueError, KeyError, TypeError, OverflowError) as exc:
        raise ValueError(str(exc)) from exc

    origin = now.astimezone(timezone.utc)
    horizon = horizon_hours * 3600
    bounds = [0.0, remaining]
    while bounds[-1] < horizon:
        bounds.append(bounds[-1] + 900)
    # Model the complete final quarter for its hard limit, even when the
    # planning horizon ends partway through that quarter.
    prices, tariff_revision, peak_shaving, demand_prices, tariff_prices_available = (), None, True, (), True
    if grid_tariff_options:
        from .grid_tariff_integration import planner_prices

        try:
            pricing = planner_prices(grid_tariff_options, origin, origin + timedelta(seconds=bounds[-1]), settings)
        except (KeyError, TypeError, ArithmeticError, AttributeError) as exc:
            raise ValueError("invalid_grid_tariff_history") from exc
        if pricing is not None:
            prices, tariff_revision, peak_shaving, demand_prices, tariff_prices_available = pricing
            if strategy == "peak_priority" and not peak_shaving:
                strategy = "balanced"
    intervals = _intervals(bounds, bounds[-1], now, forecast_points if live is not None else (),
                           pv_now, settings, prices)
    months = [(origin + timedelta(seconds=start)).astimezone(now.tzinfo).strftime("%Y-%m")
              for start in bounds[:-1]]
    if not set(months) <= {row[0] for row in demand_prices}:
        demand_prices = ()
    evidence = snapshot.get("precision")
    initial_margin = PLANNING_MARGIN_KWH if evidence is None else evidence.budget.margin_kwh
    validity_s = min(remaining, 60 - power_age)
    if snapshot.get("quarter_source") not in ("flux_internal", "flux_precision"):
        initial_margin += max(0.0, grid) * min(energy_age, 900 - remaining) / 3600000
        validity_s = min(validity_s, 120 - energy_age)
    if evidence is not None:
        if reserve != evidence.budget.reserve_w or used != evidence.budget.planning_used_kwh:
            raise ValueError("inconsistent_precision_budget")
        validity_s = min(validity_s, 30 - (origin - evidence.quarter.observed_until).total_seconds())
        if evidence.approval_eligible:
            validity_s = min(validity_s, 5, 60 - energy_age)
    hard = [(gross + reserve) * (end - start) / 3600000 for start, end in zip(bounds, bounds[1:])]
    hard[0] += used + initial_margin
    return PlanningInputs(
        origin, now, horizon, tuple(bounds), tuple(months),
        tuple(
            (month, peak) for month, peak in (month_peaks or {}).items()
            if month in months and isinstance(peak, (int, float)) and isfinite(peak) and peak >= 0
        ),
        tuple(intervals), _planning_devices(profiles, activities), tuple(hard), gross, reserve,
        limit, used, initial_margin, origin + timedelta(seconds=validity_s),
        battery.get("soc_pct") if battery["status"] == "valid" else None,
        battery.get("reserve_pct") if battery["status"] == "valid" else None,
        strategy,
        evidence.revision if evidence is not None else None,
        ("proven_model" if evidence.approval_eligible else "heuristic_only") if evidence is not None
        else ("legacy_fallback" if snapshot.get("precision_fallback") else "legacy"),
        tariff_revision, peak_shaving, demand_prices, tariff_prices_available,
    )


def candidate_starts(data, device):
    """Yield starts and quarter overlaps in kWh. No feasibility decision here."""
    if device.activity != "idle" or device.duration_s is None or device.watts is None:
        return
    bounds = data.bounds
    for index, start in enumerate(bounds[:-1]):
        end = start + device.duration_s
        if end > data.horizon_s:
            break
        overlap = {}
        for quarter in range(index, len(bounds) - 1):
            if bounds[quarter] >= end:
                break
            overlap[quarter] = device.watts * (min(end, bounds[quarter + 1]) - bounds[quarter]) / 3600000
        yield start, end, overlap
