"""Conservative battery advisory; no speculative future discharge or control."""
from math import isfinite


def battery_budget(soc_pct, reserve_pct, capacity_kwh, signed_power_w=0):
    """Return current usable energy above reserve, never a future guarantee.

    Positive signed power denotes charging. The budget is diagnostic only:
    without an inverter dispatch forecast it must not reduce grid import
    assumptions in the peak-limited scheduler.
    """
    try:
        soc, reserve, capacity, power = map(
            float, (soc_pct, reserve_pct, capacity_kwh, signed_power_w)
        )
        if not all(isfinite(x) for x in (soc, reserve, capacity, power)):
            raise ValueError("nonfinite")
        if not (0 <= soc <= 100 and 0 <= reserve <= 100 and capacity > 0):
            raise ValueError("out_of_range")
        available = max(0.0, (soc - reserve) / 100 * capacity)
        return {
            "status": "valid",
            "soc_pct": soc,
            "reserve_pct": reserve,
            "capacity_kwh": capacity,
            "usable_above_reserve_kwh": round(available, 3),
            "currently_charging_w": max(0.0, power),
            "currently_discharging_w": max(0.0, -power),
            "future_discharge_credit_kwh": 0.0,
            "policy": "diagnostic_only_no_future_dispatch_assumption",
        }
    except (ValueError, TypeError, OverflowError) as exc:
        return {"status": "invalid_data", "reason": str(exc)}
