
"""Validate a snapshot independently of Home Assistant."""

from datetime import datetime
from math import isfinite


def snapshot(grid, energy, forecast, target, now):
    try:
        expected_units = ["W", "kWh", "kW", "kW"]
        sources = (grid, energy, forecast, target)

        if [source["unit"] for source in sources] != expected_units:
            raise ValueError("invalid_units")

        g, e, f, t = [
            float(source["value"])
            for source in sources
        ]

        attributes = forecast["attributes"]

        start, end = [
            datetime.fromisoformat(attributes[key])
            for key in ("quarter_start", "quarter_end")
        ]

        used = float(attributes["used_kwh"])

        if (
            not all(isfinite(value) for value in (g, e, f, t, used))
            or min(e, f, used) < 0
            or t <= 0
        ):
            raise ValueError("invalid_values")

        if (
            not start <= now < end
            or (end - start).total_seconds() != 900
            or start.minute % 15
            or start.second
            or start.microsecond
        ):
            raise ValueError("invalid_window")

        if attributes.get("estimated_start") is not False:
            raise ValueError("estimated_window")

        power_age = (now - grid["updated"]).total_seconds()
        energy_age = (now - energy["updated"]).total_seconds()
        forecast_age = (now - forecast["updated"]).total_seconds()

        # Live-Daten müssen weiterhin aktuell sein.
        if (
            power_age < 0
            or power_age > 60
            or forecast_age < 0
            or forecast_age > 60
        ):
            raise ValueError("stale_data")

        # Ein kumulativer Netzbezugszähler kann bei PV-Einspeisung
        # lange unverändert bleiben. Sein letzter Zustandswechsel
        # ist daher kein zuverlässiger Aktualitätsnachweis.
        #
        # Der Zählerwert wird weiterhin auf Gültigkeit geprüft.
        # Sein Alter wird diagnostisch ausgewiesen, blockiert
        # aber nicht die Planung.
        if energy_age < 0:
            raise ValueError("invalid_energy_timestamp")

        energy_counter_status = (
            "recent"
            if energy_age <= 120
            else "unchanged_over_120s"
        )

        return {
            "status": "valid",
            "grid_w": g,
            "used_kwh": used,
            "remaining_s": (end - now).total_seconds(),
            "limit_kw": t,
            "energy_age_s": energy_age,
            "power_age_s": power_age,
            "forecast_age_s": forecast_age,
            "energy_counter_status": energy_counter_status,
        }

    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        return {
            "status": "invalid_data",
            "reason": str(exc),
        }



def battery_snapshot(soc, power, reserve_pct=50.0):
    """Validate battery values; positive signed power means charging."""
    try:
        soc_pct, power_w, reserve_pct = map(float, (soc, power, reserve_pct))
        if not all(isfinite(x) for x in (soc_pct, power_w, reserve_pct)):
            raise ValueError("non_finite_value")
        if not 0 <= soc_pct <= 100 or not 0 <= reserve_pct <= 100:
            raise ValueError("out_of_range")
        return {
            "status": "valid", "soc_pct": soc_pct, "power_w": power_w,
            "reserve_pct": reserve_pct, "above_reserve": soc_pct >= reserve_pct,
            "charging_w": max(0.0, power_w),
            "discharging_w": max(0.0, -power_w),
        }
    except (TypeError, ValueError, OverflowError) as exc:
        return {"status": "invalid_data", "reason": str(exc)}


def pv_forecast_snapshot(watts):
    """Validate timezone-aware Forecast.Solar power points."""
    try:
        if not isinstance(watts, dict) or not watts:
            raise ValueError("missing_forecast")
        points = []
        for timestamp, value in watts.items():
            when = datetime.fromisoformat(timestamp)
            if when.tzinfo is None or when.utcoffset() is None:
                raise ValueError("timezone_required")
            power_w = float(value)
            if not isfinite(power_w) or power_w < 0:
                raise ValueError("invalid_power")
            points.append((when, power_w))
        points.sort(key=lambda row: row[0])
        if len({when for when, _ in points}) != len(points):
            raise ValueError("duplicate_timestamp")
        return {
            "status": "valid", "point_count": len(points), "points": points,
            "first_timestamp": points[0][0].isoformat(),
            "last_timestamp": points[-1][0].isoformat(),
        }
    except (TypeError, ValueError, OverflowError, AttributeError) as exc:
        return {"status": "invalid_data", "reason": str(exc)}
