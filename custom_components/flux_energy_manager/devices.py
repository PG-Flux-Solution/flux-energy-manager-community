"""Persistent device profiles and read-only advisory scenarios."""

from math import isfinite

from .engine import Device, plan

BOILER_MODES = {
    0: "Aus",
    1: "Wärmepumpe",
    2: "Nur elektrisch",
    3: "Wärmepumpe + elektrisch",
    4: "Kessel",
    5: "Kessel + Wärmepumpe",
}
ELECTRIC_READY_MODES = {1, 2, 3, 5}
DEVICE_CATEGORIES = ("household", "heating", "climate", "hot_water", "electromobility", "pool", "other")
DEVICE_TYPES = ("generic", "washer", "dryer", "dishwasher", "boiler")
DEVICE_SOURCES = ("ha_entity", "modbus_tcp", "modbus_rtu", "mqtt")
DEVICE_PROFILE_VERSION = 1
DEVICE_MAX_AGE_S = 120
DEVICE_CHANNEL_DOMAINS = {
    "power_sensor": {"sensor"},
    "status_sensor": {"sensor", "binary_sensor"},
    "mode_sensor": {"sensor", "binary_sensor", "select"},
    "availability_sensor": {"binary_sensor"},
    "control_entity": {"switch"},
    "feedback_sensor": {"binary_sensor", "sensor"},
}
DEVICE_VALUE_FIELDS = ("mode_values", "status_values", "idle_status_values")
LEGACY_DEVICE_TYPES = {
    "waschmaschine": "washer",
    "trockner": "dryer",
    "geschirrspüler": "dishwasher",
    "geschirrspuler": "dishwasher",
    "boiler": "boiler",
}


def migrate_device_profiles(profiles):
    """Add stable types without rebuilding or reordering stored profiles."""
    migrated = []
    for item in profiles:
        if "device_type" in item:
            migrated.append(dict(item))
            continue
        name = str(item.get("name", "")).strip().casefold()
        device_type = LEGACY_DEVICE_TYPES.get(name, "generic")
        if item.get("category") == "hot_water" and device_type == "generic":
            device_type = "boiler"
        migrated.append({**item, "device_type": device_type})
    return migrated

# Only these fields belong to the pure calculation engine.
PLAN_INPUT_KEYS = (
    "grid_w",
    "used_kwh",
    "remaining_s",
    "limit_kw",
    "energy_age_s",
    "power_age_s",
)


def plan_inputs(snapshot_data):
    """Extract calculation inputs without passing diagnostic metadata to plan()."""
    inputs = {key: snapshot_data[key] for key in PLAN_INPUT_KEYS}
    if snapshot_data.get("quarter_source") == "flux_internal":
        inputs["quarter_validated"] = True
    return inputs


def _allowed_values(raw):
    if not isinstance(raw, str):
        raise ValueError("invalid_device_values")
    values = list(dict.fromkeys(value.strip() for value in raw.split(",") if value.strip()))
    if len(values) > 32 or any(len(value) > 80 for value in values):
        raise ValueError("invalid_device_values")
    return values


def device_connection(values):
    """Validate new profile fields without accessing a device or the HA state machine."""
    source = values["source"]
    if source not in DEVICE_SOURCES:
        raise ValueError("invalid_device_source")
    max_age = float(values.get("max_age_s", DEVICE_MAX_AGE_S))
    if not isfinite(max_age) or not 10 <= max_age <= 3600 or not max_age.is_integer():
        raise ValueError("invalid_device_timeout")
    channels = {}
    for key, domains in DEVICE_CHANNEL_DOMAINS.items():
        entity = values.get(key)
        if entity:
            if not isinstance(entity, str) or entity.partition(".")[0] not in domains or not entity.partition(".")[2]:
                raise ValueError("invalid_device_entity")
            channels[key] = entity
    if "power_sensor" not in channels:
        raise ValueError("missing_device_power")
    if bool(channels.get("control_entity")) != bool(channels.get("feedback_sensor")):
        raise ValueError("missing_device_feedback")
    allowed = {key: _allowed_values(values.get(key, "")) for key in DEVICE_VALUE_FIELDS}
    if (
        (allowed["mode_values"] and "mode_sensor" not in channels)
        or (any(allowed[key] for key in ("status_values", "idle_status_values")) and "status_sensor" not in channels)
        or (allowed["status_values"] and not set(allowed["idle_status_values"]) <= set(allowed["status_values"]))
    ):
        raise ValueError("invalid_device_values")
    return {
        "version": DEVICE_PROFILE_VERSION, "source": source, "control_mode": "read_only",
        "max_age_s": int(max_age), **channels, **allowed,
    }


def profile(values, ident, *, legacy_category=None):
    name = str(values["name"]).strip()
    watts, minutes, priority = (
        float(values[key]) for key in ("watts", "minutes", "priority")
    )
    if (
        not name
        or len(name) > 80
        or not all(isfinite(value) for value in (watts, minutes, priority))
        or not (1 <= watts <= 100000)
        or not (1 <= minutes <= 360 and minutes.is_integer())
        or not (1 <= priority <= 100 and priority.is_integer())
    ):
        raise ValueError("invalid_profile")

    category = values.get("category", "other")
    if category not in DEVICE_CATEGORIES and (legacy_category is None or category != legacy_category):
        raise ValueError("invalid_category")

    device_type = values.get("device_type", "generic")
    if device_type not in DEVICE_TYPES:
        raise ValueError("invalid_device_type")

    boiler = {}
    for key in ("temperature_sensor", "mode_sensor"):
        if values.get(key):
            boiler[key] = str(values[key])
    for key, low, high in (
        ("target_temperature", 30, 75),
        ("summer_watts", 1, 100000),
        ("winter_watts", 1, 100000),
        ("summer_minutes", 1, 360),
        ("winter_minutes", 1, 360),
    ):
        if values.get(key) is not None:
            value = float(values[key])
            if not isfinite(value) or not low <= value <= high:
                raise ValueError("invalid_boiler_setting")
            if key.endswith("minutes") and not value.is_integer():
                raise ValueError("invalid_boiler_duration")
            boiler[key] = int(value) if key.endswith("minutes") else value

    result = {
        **boiler,
        "category": category,
        "device_type": device_type,
        "id": ident,
        "name": name,
        "watts": watts,
        "minutes": int(minutes),
        "priority": int(priority),
        **{
            key: values[key]
            for key in ("power_sensor", "status_sensor")
            if values.get(key)
        },
    }
    if "source" in values:
        result["connection"] = device_connection(values)
    return result


def device_activity(power_value, threshold_w=500.0):
    if power_value is None:
        return "unknown"
    try:
        watts = float(power_value)
    except (TypeError, ValueError):
        return "unknown"
    if not isfinite(watts) or watts < 0:
        return "unknown"
    if watts >= threshold_w:
        return "running"
    return "idle"


def washer_activity(status_value, power_value):
    """Use cycle status and fail closed on missing sensor readings."""
    power_activity = device_activity(power_value)
    if power_activity == "unknown":
        return "unknown"
    if status_value == "Läuft":
        return "running"
    if status_value in ("Aus", "Fertig"):
        return "running" if power_activity == "running" else "idle"
    return "unknown"


def dryer_activity(status_value, power_value):
    """Conservative Home Connect status plus Shelly power check."""
    try:
        watts = float(power_value)
    except (TypeError, ValueError):
        return "unknown"
    if not isfinite(watts) or watts < 0:
        return "unknown"
    # The dryer has a measured peak near 515 W; 15 W flags active draw.
    if watts >= 15:
        return "running"
    status = str(status_value).strip().lower() if status_value is not None else ""
    if status in {"run", "pause", "delayedstart", "actionrequired", "aborting"}:
        return "running"
    if status in {"inactive", "ready", "finished"}:
        return "idle"
    return "unknown"


def dishwasher_activity(status_value):
    """Classify Home Connect dishwasher state without a power sensor."""
    status = str(status_value).strip().lower() if status_value is not None else ""
    if status in {"run", "pause", "delayedstart", "actionrequired", "aborting"}:
        return "running"
    if status in {"inactive", "ready", "finished"}:
        return "idle"
    return "unknown"


def classify_boiler_mode(value):
    raw_value = str(value) if value is not None else "unavailable"
    try:
        text = str(value).strip()
        mode = int(text)
        if text != str(mode):
            raise ValueError("invalid_mode_format")
    except (TypeError, ValueError):
        return {
            "mode_value": raw_value,
            "mode_name": "Unbekannt",
            "mode_known": False,
            "electric_ready": False,
            "mode_change_required": None,
        }

    if mode not in BOILER_MODES:
        return {
            "mode_value": str(mode),
            "mode_name": "Unbekannt",
            "mode_known": False,
            "electric_ready": False,
            "mode_change_required": None,
        }

    electric_ready = mode in ELECTRIC_READY_MODES
    return {
        "mode_value": str(mode),
        "mode_name": BOILER_MODES[mode],
        "mode_known": True,
        "electric_ready": electric_ready,
        "mode_change_required": not electric_ready,
    }


def schedule(snapshot, profiles, activities=None, reserve_w=200, slot_cost=None):
    if snapshot["status"] != "valid":
        return {"status": "invalid_data", "reason": snapshot.get("reason"), "devices": []}

    activities = activities or {}
    eligible = [
        item
        for item in profiles
        if activities.get(item["id"], "unverified") not in ("running", "unknown")
    ]
    longest_minutes = max((item["minutes"] for item in eligible), default=0)
    horizon = int(min(192, max(16, 2 + (longest_minutes * 60 + snapshot["remaining_s"] + 899) // 900)))
    result = plan(
        **plan_inputs(snapshot),
        horizon=horizon,
        reserve_w=reserve_w,
        slot_cost=slot_cost,
        devices=[
            Device(item["id"], item["watts"], item["minutes"], item["priority"])
            for item in eligible
        ],
    )
    result["activity"] = activities
    return result
