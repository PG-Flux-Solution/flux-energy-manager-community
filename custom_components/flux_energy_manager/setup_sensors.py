"""Read-only validation and conservative suggestions for guided setup."""
import re
from math import isfinite
from unicodedata import normalize


IMPORT_HINTS = {"import", "netzbezug", "bezugszaehler", "bezugszähler",
                "netzbezugszaehler", "netzbezugszähler"}
EXPORT_HINTS = {"export", "einspeisung", "einspeisezaehler", "einspeisezähler"}
OTHER_COUNTER_HINTS = {"battery", "batterie", "akku", "pv", "solar", "photovoltaik",
                       "home", "house", "haus", "hausverbrauch", "gesamtverbrauch",
                       "consumption", "load", "pverzeugung", "batteriespeicher"}


# Only these adjacent full-token sequences are equivalent role evidence.
# Split feed-in labels act as import vetoes without creating export suggestions.
COUNTER_WORD_PAIRS = {
    ("netz", "bezug"): "netzbezug",
    ("einspeise", "zähler"): "netzeinspeisung",
    ("einspeise", "zaehler"): "netzeinspeisung",
    ("gesamt", "verbrauch"): "gesamtverbrauch",
}
IMPORT_WORD_TRIPLES = {
    ("netz", "bezugs", "zähler"),
    ("netz", "bezugs", "zaehler"),
}


# Unit, device class, accepted state classes, role tokens, incompatible tokens.
ROLES = {
    "grid": ("W", "power", {"measurement"}, {"grid", "netz", "netzleistung"}, {"import", "export", "bezug", "einspeisung", "pv", "battery", "house"}),
    "energy": ("kWh", "energy", {"total_increasing"}, IMPORT_HINTS,
               EXPORT_HINTS | OTHER_COUNTER_HINTS
               | {"netzeinspeisung", "netzeinspeisezähler", "netzeinspeisezaehler"}),
    "export_energy": ("kWh", "energy", {"total_increasing"}, EXPORT_HINTS,
                      IMPORT_HINTS | {"battery", "pv"}),
    "pv_power_entity": ("W", "power", {"measurement"}, {"pv", "solar", "photovoltaik"}, {"grid", "netz", "battery", "batterie", "house", "haus"}),
    "house_power_entity": ("W", "power", {"measurement"}, {"house", "home", "haus", "hausverbrauch"}, {"grid", "netz", "battery", "batterie", "pv", "solar"}),
    "battery_soc_entity": ("%", "battery", {"measurement"}, {"battery", "batterie", "akku", "soc", "ladezustand"}, set()),
    "battery_power_entity": ("W", "power", {"measurement"}, {"battery", "batterie", "akku"}, {"grid", "netz", "pv", "solar"}),
}


def sensor_value_ok(state, role, *, strict=False):
    if state is None or not state.entity_id.startswith("sensor."):
        return False
    unit, device_class, state_classes, _, _ = ROLES[role]
    attributes = state.attributes
    if attributes.get("unit_of_measurement") != unit:
        return False
    actual_device_class = attributes.get("device_class")
    if actual_device_class != device_class and (strict or actual_device_class is not None):
        return False
    actual_state_class = attributes.get("state_class")
    # An explicitly selected energy counter may be declared total rather
    # than total_increasing. The runtime still checks for counter resets.
    if not strict and device_class == "energy":
        state_classes = state_classes | {"total"}
    if actual_state_class not in state_classes and (strict or actual_state_class is not None):
        return False
    try:
        value = float(state.state)
    except (TypeError, ValueError, OverflowError):
        return False
    if not isfinite(value):
        return False
    if role == "battery_soc_entity":
        return 0 <= value <= 100
    if role in {"grid", "battery_power_entity"}:
        return True
    return value >= 0


def suggest_sensors(states, roles):
    """Return only unique candidates with matching metadata and role hints."""
    candidates = {role: [] for role in roles}
    for state in states:
        label = str(state.attributes.get("friendly_name", ""))
        words = set()
        counter_words = set()
        for name in (state.entity_id, label):
            words.update(re.findall(r"[^\W_]+", name.casefold()))
            tokens = re.findall(r"[^\W_]+", normalize("NFC", name).casefold())
            counter_words.update(tokens)
            for pair in zip(tokens, tokens[1:]):
                hint = COUNTER_WORD_PAIRS.get(pair)
                if hint is not None:
                    counter_words.add(hint)
            if IMPORT_WORD_TRIPLES.intersection(zip(tokens, tokens[1:], tokens[2:])):
                counter_words.add("netzbezug")
        for role in roles:
            _, _, _, hints, excluded = ROLES[role]
            role_words = counter_words if role in {"energy", "export_energy"} else words
            if (role_words & hints and not role_words & excluded
                    and sensor_value_ok(state, role, strict=True)):
                candidates[role].append(state.entity_id)
    unique = {role: ids[0] for role, ids in candidates.items() if len(ids) == 1}
    return {role: entity for role, entity in unique.items()
            if list(unique.values()).count(entity) == 1}
