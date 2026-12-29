"""Advisory-only economic comparison of safe Flux start windows.

A valid peak-limited scenario is a prerequisite. No device control.
"""
from datetime import timedelta
from math import isfinite
from .tariffs import tariff_rate


def compare_windows(now, profiles, planned, forecast_points, settings, pv_now_w,
                    house_now_w, battery, strategy="balanced"):
    if (not forecast_points or not all(isfinite(x) and x >= 0 for x in
            (pv_now_w, house_now_w))):
        return {"status": "insufficient_forecast_or_live_data"}
    if battery.get("status") not in ("valid", "disabled"):
        return {"status": "battery_data_unavailable"}
    if battery.get("status") == "valid" and battery["soc_pct"] < battery["reserve_pct"]:
        battery_note = "below_reserve_no_battery_credit"
    else:
        battery_note = "no_future_battery_discharge_assumed"
    forecast_points = sorted(
        (at, power) for at, power in forecast_points
        if isinstance(power, (int, float)) and isfinite(power) and power >= 0
    )
    if not forecast_points:
        return {"status": "insufficient_forecast_or_live_data"}
    baseline = max(0.0, house_now_w)
    rows = []
    for profile in profiles:
        scenario = next((p for p in planned if p["device"] == profile["id"]), None)
        if scenario is None or scenario.get("start_in_s") is None:
            continue
        # The existing engine only certifies the proposed start, not alternate
        # windows. Never label unverified alternatives peak-safe.
        start = now + timedelta(seconds=scenario["start_in_s"])
        end = start + timedelta(minutes=profile["minutes"])
        intervals = []
        cursor = start
        while cursor < end:
            segment_end = min(end, cursor + timedelta(minutes=15))
            midpoint = cursor + (segment_end - cursor) / 2
            eligible = [point for point in forecast_points if point[0] <= midpoint]
            if not eligible:
                intervals = []
                break
            predicted_pv = eligible[-1][1]
            if (midpoint - eligible[-1][0]).total_seconds() > 3600:
                intervals = []
                break
            # Conservative estimate: assume current household demand persists.
            spare_pv_w = max(0.0, predicted_pv - baseline)
            device_w = float(profile["watts"])
            solar_w = min(device_w, spare_pv_w)
            hours = (segment_end - cursor).total_seconds() / 3600
            rate = tariff_rate(midpoint, settings)
            imported_kwh = (device_w - solar_w) / 1000 * hours
            solar_kwh = solar_w / 1000 * hours
            intervals.append({
                "import_kwh": imported_kwh, "solar_kwh": solar_kwh,
                "cost_eur": (imported_kwh * rate["total_ct_kwh"]
                             + solar_kwh * rate["export_ct_kwh"]) / 100,
            })
            cursor = segment_end
        if not intervals:
            rows.append({"device": profile["id"], "status": "forecast_coverage_missing"})
            continue
        rows.append({
            "device": profile["id"],
            "status": "estimated",
            "start_at": start.isoformat(),
            "grid_import_kwh": round(sum(i["import_kwh"] for i in intervals), 3),
            "pv_use_kwh": round(sum(i["solar_kwh"] for i in intervals), 3),
            "economic_cost_eur": round(sum(i["cost_eur"] for i in intervals), 3),
            "battery_policy": battery_note,
            "safety": "existing_peak_limited_start_only",
            "assumptions": "constant_device_load_and_household_baseline",
        })
    return {"status": "estimated", "strategy": strategy, "devices": rows,
            "control": "read_only"}


def economic_slot_scorer(now, profiles, forecast_points, settings, pv_now_w,
                         house_now_w):
    """Return a cost function for the peak-limited planner, or None.

    Uses measured gross household consumption as a constant baseline. This is
    deliberately an estimate; it does not promise a future PV surplus.
    """
    if (not forecast_points or not all(isfinite(x) for x in
            (pv_now_w, house_now_w)) or pv_now_w < 0 or house_now_w < 0):
        return None
    points = sorted(
        (at, power) for at, power in forecast_points
        if isinstance(power, (int, float)) and isfinite(power) and power >= 0
    )
    if not points:
        return None
    profiles_by_id = {item["id"]: item for item in profiles}
    baseline = max(0.0, house_now_w)

    def score(device, start_seconds):
        profile = profiles_by_id[device.name]
        cursor = now + timedelta(seconds=start_seconds)
        end = cursor + timedelta(minutes=profile["minutes"])
        total = 0.0
        while cursor < end:
            segment_end = min(end, cursor + timedelta(minutes=15))
            midpoint = cursor + (segment_end - cursor) / 2
            available = [p for p in points if p[0] <= midpoint]
            if not available or (midpoint - available[-1][0]).total_seconds() > 3600:
                # Missing forecast must not remove a safe start window.
                # Score the uncovered segment as fully grid-supplied.
                solar = 0.0
            else:
                solar = min(float(profile["watts"]),
                            max(0.0, available[-1][1] - baseline))
            hours = (segment_end - cursor).total_seconds() / 3600
            rate = tariff_rate(midpoint, settings)
            total += hours / 1000 * (
                (float(profile["watts"]) - solar) * rate["total_ct_kwh"]
                + solar * rate["export_ct_kwh"]
            ) / 100
            cursor = segment_end
        return total

    return score
