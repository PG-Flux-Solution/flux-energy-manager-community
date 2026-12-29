"""Server-owned capability catalog and read-only physical inspection.

An entry requires an audited provider contract for independent, non-restored reports
and an authoritative queue-empty signal. Phase 4A ships no qualified providers.
"""
from dataclasses import dataclass
from datetime import timedelta

from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import device_registry, entity_registry

from .approval_journal import dispatch_receipt
from .approval_planning import revision
from .quarter import grid_power_entity, import_meter_entity


@dataclass(frozen=True)
class Capability:
    entry_id: str
    profile_id: str
    profile_revision: str
    device_identity: tuple[str, str]
    switch_registry_id: str
    feedback_registry_id: str
    pending_entity_id: str
    pending_registry_id: str
    service: str = "switch.turn_on"
    allowed_initial: tuple[str, ...] = ("off",)
    expected_feedback: str = "on"

    def __post_init__(self):
        if (self.service != "switch.turn_on" or self.allowed_initial != ("off",)
                or self.expected_feedback != "on"
                or len({self.switch_registry_id, self.feedback_registry_id, self.pending_registry_id}) != 3
                or not all(self.device_identity)):
            raise ValueError("invalid_capability")

    @property
    def binding_ref(self):
        return revision(vars(self))


QUALIFIED_CAPABILITIES: tuple[Capability, ...] = ()


def inspect_idle(hass, entries, expected, now):
    """Return the oldest fresh observation, or refuse clearance."""
    target_ref, meter_ref, binding, status, _ = expected
    matches = [cap for cap in QUALIFIED_CAPABILITIES if cap.binding_ref == binding]
    if status != "unclear" or len(matches) != 1:
        return None
    cap = matches[0]
    entry = entries.get(cap.entry_id)
    if entry is None or entry.state is not ConfigEntryState.LOADED:
        return None
    profile = next((item for item in entry.options.get("devices", []) if item["id"] == cap.profile_id), None)
    if profile is None or revision(profile) != cap.profile_revision:
        return None

    registry = entity_registry.async_get(hass)
    conf = profile.get("connection", {})
    def registered(entity):
        return registry.async_get(entity) if entity else None

    switch = registered(conf.get("control_entity"))
    feedback = registered(conf.get("feedback_sensor"))
    pending = registered(cap.pending_entity_id)
    if not all((switch, feedback, pending)) or (switch.id, feedback.id, pending.id) != (
        cap.switch_registry_id, cap.feedback_registry_id, cap.pending_registry_id,
    ):
        return None
    if (not switch.entity_id.startswith("switch.") or not feedback.entity_id.startswith("binary_sensor.")
            or not pending.entity_id.startswith("binary_sensor.")
            or switch.platform in (feedback.platform, pending.platform)
            or any(reg.disabled_by or reg.platform in ("mqtt", "modbus") or reg.device_id != switch.device_id
                   for reg in (switch, feedback, pending))):
        return None
    device = device_registry.async_get(hass).async_get(switch.device_id) if switch.device_id else None
    if device is None or cap.device_identity not in device.identifiers:
        return None
    grid, energy = (registered(entity) for entity in (grid_power_entity(entry), import_meter_entity(entry)))
    if not grid or not energy or not grid.device_id or grid.device_id != energy.device_id or grid.disabled_by or energy.disabled_by:
        return None
    ref = dispatch_receipt("", device.id, grid.device_id, now)
    if (ref.target_ref, ref.meter_ref) != (target_ref, meter_ref):
        return None

    observations = []
    for reg in (switch, feedback, pending):
        state = hass.states.get(reg.entity_id)
        if (state is None or state.state not in cap.allowed_initial
                or state.attributes.get("restored") or state.context.user_id is not None):
            return None
        at = state.last_reported
        if not timedelta(0) <= now - at <= timedelta(seconds=15):
            return None
        observations.append(at)
    return min(observations), switch.entity_id
