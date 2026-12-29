"""Independent replay of a proposed joint schedule against a prepared snapshot."""
from datetime import datetime, timedelta, timezone
from math import fsum

from .planning_inputs import PlanningInputs, demand_delta


def _reject(reason):
    return {"status": "invalid_plan", "reason": reason}


def validate_plan(data, starts, *, as_of, reference_starts=None):
    """Accept only (device ID, seconds from snapshot) pairs.

    Runtime and energy allocations are reconstructed from the input snapshot.
    An optional verified reference imposes a lexicographic priority floor;
    this function does not certify optimality.
    """
    if not isinstance(data, PlanningInputs):
        return _reject("unvalidated_inputs")
    if not isinstance(as_of, datetime) or as_of.utcoffset() is None:
        return _reject("invalid_validation_time")
    at = as_of.astimezone(timezone.utc)
    quarter_end = data.origin + timedelta(seconds=data.bounds[1])
    if at < data.origin or at > data.expires_at or at >= quarter_end:
        return _reject("stale_planning_inputs")
    if data.battery_soc_pct is not None and data.battery_soc_pct < data.battery_reserve_pct:
        return _reject("battery_below_reserve")

    devices = {device.id: device for device in data.devices}
    allowed = set(data.bounds[:-1])
    selected = {}
    try:
        for device_id, start in starts:
            if device_id in selected:
                return _reject("duplicate_device")
            device = devices.get(device_id)
            if device is None or device.activity != "idle" or device.duration_s is None or device.watts is None:
                return _reject("device_ineligible")
            if type(start) not in (float, int) or start not in allowed:
                return _reject("invalid_start")
            if data.origin + timedelta(seconds=start) < at:
                return _reject("start_elapsed")
            end = start + device.duration_s
            if end > data.horizon_s:
                return _reject("incomplete_runtime")
            selected[device_id] = (start, end, device.watts)
    except (TypeError, ValueError, OverflowError):
        return _reject("invalid_start_list")

    runs = tuple(selected.values())
    quarter_energy = []
    for start, end in zip(data.bounds, data.bounds[1:]):
        device_kwh = fsum(
            watts * max(0.0, min(end, finish) - max(start, begin)) / 3600000
            for begin, finish, watts in runs
        )
        base = (data.gross_w + data.reserve_w) * (end - start) / 3600000
        if start == 0:
            base += data.used_kwh + data.initial_margin_kwh
        total = base + device_kwh
        if device_kwh > 0 and total > data.limit_kw / 4 + 1e-9:
            return _reject("quarter_grid_limit")
        quarter_energy.append(total)

    # Replay all simultaneous loads over the union of run and source edges.
    # No backend-provided overlap table or PV allocation enters this check.
    run_edges = {edge for begin, end, _ in runs for edge in (begin, end)}
    model_quarter = [0.0] * len(quarter_energy)
    base_import = [0.0] * len(quarter_energy)
    model_quarter[0] = data.used_kwh
    base_import[0] = data.used_kwh
    device_pv = device_import = covered_kwh = device_energy = 0.0
    cost = 0.0
    for interval in data.intervals:
        edges = sorted({interval.start, interval.end, *(
            edge for edge in run_edges if interval.start < edge < interval.end
        )})
        for left, right in zip(edges, edges[1:]):
            load = fsum(watts for start, end, watts in runs if start <= left < end)
            duration = (right - left) / 3600000
            demand = load * duration
            solar = min(load, max(0.0, interval.pv_w - data.gross_w)) * duration
            device_pv += solar
            device_import += demand - solar
            device_energy += demand
            cost += ((demand - solar) * interval.buy_ct + solar * interval.sell_ct) / 100
            if interval.forecast:
                covered_kwh += demand
            model_quarter[interval.quarter] += max(0.0, data.gross_w + load - interval.pv_w) * duration
            base_import[interval.quarter] += max(0.0, data.gross_w - interval.pv_w) * duration

    months = {}
    references = dict(data.month_peaks)
    for offset, energy, baseline in zip(data.bounds, model_quarter, base_import):
        local = (data.origin + timedelta(seconds=offset)).astimezone(data.local_time.tzinfo)
        month = local.strftime("%Y-%m")
        months[month] = max(months.get(month, 0.0), energy * 4)
        references[month] = max(references.get(month, 0.0), baseline * 4)
    counts = tuple(
        (priority, sum(devices[key].priority == priority for key in selected))
        for priority in sorted({device.priority for device in data.devices})
    )
    if reference_starts is not None:
        reference = validate_plan(data, reference_starts, as_of=as_of)
        if reference["status"] != "valid":
            return _reject("invalid_priority_reference")
        if counts < reference["priority_counts"]:
            return _reject("priority_regression")

    return {
        "status": "valid", "priority_counts": counts, "quarter_kwh": tuple(quarter_energy),
        "runs": {
            key: tuple(
                (data.origin + timedelta(seconds=offset)).astimezone(data.local_time.tzinfo).isoformat()
                for offset in (begin, end)
            )
            for key, (begin, end, _) in selected.items()
        },
        "device_energy_kwh": device_energy, "device_pv_kwh": device_pv,
        "device_import_kwh": device_import,
        "economic_cost_eur": cost if data.tariff_prices_available else None,
        **({"estimated_incremental_demand_eur": demand_delta(data, months, references)}
           if data.tariff_revision is not None else {}),
        "monthly_peak_increase_kw": sum(max(0.0, peak - references[month]) for month, peak in months.items()),
        "forecast_covered_device_kwh": covered_kwh,
        "monthly_peak_kw": months, "monthly_reference_kw": dict(data.month_peaks),
    }
