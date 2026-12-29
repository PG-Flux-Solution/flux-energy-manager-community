"""Read and validate Home Assistant states for versioned device profiles."""
from collections.abc import Mapping
from datetime import datetime
from math import isfinite

from .devices import DEVICE_CHANNEL_DOMAINS, DEVICE_MAX_AGE_S, DEVICE_PROFILE_VERSION, DEVICE_SOURCES


SOURCE_PLATFORMS = {"modbus_tcp": "modbus", "modbus_rtu": "modbus", "mqtt": "mqtt"}
CHANNELS = {
    "power": "power_sensor",
    "status": "status_sensor",
    "mode": "mode_sensor",
    "availability": "availability_sensor",
    "feedback": "feedback_sensor",
    "switch_target": "control_entity",
}
MQTT_RECOVERY_KEY = "flux_mqtt_recovery"
MQTT_INITIALIZED_AT = "flux_mqtt_initialized_at"
SWITCH_ROLES = ("switch_target", "feedback")
REGISTRY_ORIGIN_FIELDS = frozenset(("unique_id", "config_entry_id", "config_subentry_id"))
REGISTRY_EVIDENCE_FIELDS = REGISTRY_ORIGIN_FIELDS | {"device_id", "disabled_by", "platform"}


def source_matches(registry_entry, source):
    platform = SOURCE_PLATFORMS.get(source)
    if registry_entry is None:
        return source == "ha_entity"
    return not registry_entry.disabled_by and (platform is None or registry_entry.platform == platform)


def _switch_binding_identity(connection, registry_get):
    target_id = connection.get("control_entity")
    feedback_id = connection.get("feedback_sensor")
    if not target_id or not feedback_id or not target_id.startswith("switch."):
        return None
    target, feedback = registry_get(target_id), registry_get(feedback_id)
    if target is None or feedback is None:
        return None
    source = connection["source"]
    if (target.device_id and target.device_id == feedback.device_id
            and source_matches(target, source) and source_matches(feedback, source)):
        return target.device_id
    return None


def switch_binding(connection, registry_get):
    """Verify that an explicitly selected switch and feedback belong to one HA device."""
    return _switch_binding_identity(connection, registry_get) is not None


def _mqtt_sample_time(state, received):
    """Read a producer timestamp bound to the reported value, through HA attributes."""
    evidence = state.attributes.get("device_sample")
    if not isinstance(evidence, Mapping) or "value" not in evidence or str(evidence["value"]) != state.state:
        return None
    timestamp = evidence.get("timestamp")
    if not isinstance(timestamp, str):
        return None
    try:
        sampled_at = datetime.fromisoformat(timestamp)
    except ValueError:
        return None
    if sampled_at.utcoffset() is None or sampled_at > received:
        return None
    return sampled_at


def power_metadata_valid(state):
    if state is None:
        return False
    attrs = state.attributes
    return (
        attrs.get("unit_of_measurement") == "W"
        and attrs.get("device_class") in (None, "power")
        and attrs.get("state_class") in (None, "measurement")
    )


def legacy_state(state, now, registry_entry=None, *, power=False):
    """Keep legacy channel mappings while rejecting stale or missing observations."""
    at = getattr(state, "last_reported", getattr(state, "last_updated", None))
    if (
        isinstance(at, datetime) and at.utcoffset() is not None
        and 0 <= (now - at).total_seconds() <= DEVICE_MAX_AGE_S
        and state.state not in ("unknown", "unavailable", "")
    ):
        if power and not power_metadata_valid(state):
            return None
        if getattr(registry_entry, "platform", None) == "mqtt":
            at = _mqtt_sample_time(state, at)
            if at is None or (now - at).total_seconds() > DEVICE_MAX_AGE_S:
                return None
        return state.state
    return None


def _read(role, entity_id, connection, states_get, registry_get, now, after, report, initialized_at, mqtt_entities):
    state = states_get(entity_id)
    attrs = state.attributes if state is not None else {}
    unit = attrs.get("unit_of_measurement")
    at = getattr(state, "last_reported", getattr(state, "last_updated", None))
    if report is not None and report[0] == entity_id and state is not None:
        at = report[1]
    result = {
        "value": None, "unit": unit, "timestamp": at.isoformat() if isinstance(at, datetime) else None,
        "available": False, "quality": "missing",
    }
    registered = registry_get(entity_id)
    if (registered is None and entity_id in mqtt_entities) or not source_matches(registered, connection["source"]):
        return {**result, "quality": "wrong_source"}
    if state is None:
        return result
    value = state.state
    if value in ("unknown", "unavailable", ""):
        return {**result, "quality": "unavailable"}
    result["available"] = True
    if not isinstance(at, datetime) or at.utcoffset() is None or at > now:
        return {**result, "quality": "invalid_timestamp"}
    if (now - at).total_seconds() > connection["max_age_s"]:
        return {**result, "quality": "stale"}
    if getattr(registered, "platform", None) == "mqtt":
        result["received_at"] = result["timestamp"]
        at = _mqtt_sample_time(state, at)
        result["timestamp"] = at.isoformat() if at is not None else None
        if at is None:
            return {**result, "quality": "freshness_unverified"}
        if (now - at).total_seconds() > connection["max_age_s"]:
            return {**result, "quality": "stale_device_sample"}
        if initialized_at is not None and (after is None or after < initialized_at):
            after = initialized_at
    if after is not None and at < after:
        return {**result, "quality": "awaiting_refresh"}

    if role == "power":
        try:
            value = float(value)
        except (TypeError, ValueError, OverflowError):
            return {**result, "quality": "invalid_value"}
        if not power_metadata_valid(state):
            return {**result, "quality": "invalid_unit_or_class"}
        if not isfinite(value) or value < 0:
            return {**result, "quality": "invalid_value"}
    elif role in ("availability", "feedback", "switch_target"):
        if value not in ("on", "off"):
            return {**result, "quality": "invalid_value"}
    elif connection.get(role + "_values") and value not in connection[role + "_values"]:
        return {**result, "quality": "invalid_value"}
    return {**result, "value": value, "quality": "valid"}


def device_snapshot(connection, states_get, registry_get, now, *, after=None, availability_after=None,
                    report=None, initialized_at=None, mqtt_entities=frozenset()):
    """Read configured channels and require current evidence before planning."""
    result = {
        "available": False, "quality": "invalid_profile", "channels": {},
        "capabilities": {"control_mode": "read_only", "switch_feedback_verified": False},
    }
    if (
        not isinstance(connection, dict)
        or connection.get("version") != DEVICE_PROFILE_VERSION
        or connection.get("source") not in DEVICE_SOURCES
        or connection.get("control_mode") != "read_only"
        or not connection.get("power_sensor")
        or type(connection.get("max_age_s")) is not int
        or not 10 <= connection["max_age_s"] <= 3600
    ):
        return result
    for key, domains in DEVICE_CHANNEL_DOMAINS.items():
        if key in connection:
            entity = connection[key]
            if not isinstance(entity, str) or entity.partition(".")[0] not in domains or not entity.partition(".")[2]:
                return result

    channels = result["channels"]
    available_id = connection.get("availability_sensor")
    online = True
    if available_id:
        sample = _read("availability", available_id, connection, states_get, registry_get, now,
                       availability_after, report, initialized_at, mqtt_entities)
        channels["availability"] = sample
        online = sample["quality"] == "valid" and sample["value"] == "on"
        if online:
            online_since = getattr(states_get(available_id), "last_changed", None)
            if isinstance(online_since, datetime) and online_since.utcoffset() is not None:
                after = max(after, online_since) if after is not None else online_since
            else:
                online = False

    for role, key in CHANNELS.items():
        if role != "availability" and connection.get(key):
            channels[role] = _read(role, connection[key], connection, states_get, registry_get, now,
                                   after, report, initialized_at, mqtt_entities)

    valid = {role: sample["quality"] == "valid" for role, sample in channels.items()}
    capabilities = result["capabilities"]
    capabilities.update({role: valid.get(role, False) and online for role in ("power", "status", "mode", "availability")})
    requested_switch = "control_entity" in connection or "feedback_sensor" in connection
    if requested_switch:
        capabilities["switch_feedback_verified"] = bool(
            online and valid.get("switch_target") and valid.get("feedback")
            and switch_binding(connection, registry_get)
            and channels["switch_target"]["value"] == channels["feedback"]["value"]
        )
    result["available"] = online and all(sample["available"] for sample in channels.values())
    if not online:
        result["quality"] = "unavailable"
    elif not all(valid.values()):
        result["quality"] = "invalid_measurement"
    elif requested_switch and not capabilities["switch_feedback_verified"]:
        result["quality"] = "feedback_unverified"
    else:
        result["quality"] = "valid"
    return result


def mqtt_profile(connection, registry_get):
    return connection.get("source") == "mqtt" or any(
        getattr(registry_get(entity), "platform", None) == "mqtt"
        for key in CHANNELS.values() if (entity := connection.get(key))
    )


def _source_identity(connection):
    return (connection.get("version"), connection.get("source"),
            tuple(connection.get(key) for key in CHANNELS.values()))


def initialize_mqtt_evidence(hass, now):
    """Set the conservative time floor once for this Home Assistant instance."""
    hass.data.setdefault(MQTT_INITIALIZED_AT, now)


def mqtt_recovery(hass, entry_id, profile, registry_get, *, observe):
    """Keep process-local restart evidence with the entry across sensor reloads."""
    entries = hass.data.get(MQTT_RECOVERY_KEY, {})
    profiles = entries.get(entry_id, {})
    profile_id = profile["id"]
    connection = profile["connection"]
    source = _source_identity(connection)
    saved = profiles.get(profile_id)
    if saved is not None and saved[0] == source:
        return saved[1]
    retained = set()
    if saved is not None:
        retained = (set(saved[0][2]) & set(source[2])) - {None}
    if not mqtt_profile(connection, registry_get) and not (saved and saved[1].mqtt_entities & retained):
        return None
    recovery = MqttRecovery(hass.data.get(MQTT_INITIALIZED_AT))
    if saved is not None:
        old_source, old_recovery = saved
        # A reconfiguration can retain some of the very same HA sources.
        # Keep their existing time requirement until all sources change.
        if retained:
            recovery.after = old_recovery.after
            recovery.mqtt_entities.update(old_recovery.mqtt_entities & retained)
            availability = tuple(CHANNELS).index("availability")
            if old_source[2][availability] == source[2][availability]:
                recovery.availability_after = old_recovery.availability_after
    if observe:
        hass.data.setdefault(MQTT_RECOVERY_KEY, {}).setdefault(entry_id, {})[profile_id] = (source, recovery)
    return recovery


def prune_mqtt_recovery(hass, entry_id, profiles):
    entries = hass.data.get(MQTT_RECOVERY_KEY, {})
    saved = entries.get(entry_id)
    if saved is not None:
        versioned = {item["id"] for item in profiles if "connection" in item}
        for profile_id in saved.keys() - versioned:
            del saved[profile_id]
        if not saved:
            entries.pop(entry_id)


class MqttRecovery:
    """Keep the profile's restart boundary and the recovery of each configured channel."""

    def __init__(self, initialized_at=None):
        self.initialized_at = initialized_at
        self.after = None
        self.availability_after = None
        self.observed = {}
        self.binding_identity = None
        self.mqtt_entities = set()
        self.registry_valid = {}
        self.registry_event_at = {}

    @staticmethod
    def _valid(role, sample):
        return sample["quality"] == "valid" and (role != "availability" or sample["value"] == "on")

    def _record_loss(self, at, *, availability=False):
        if self.after is None or at > self.after:
            self.after = at
        if availability and (self.availability_after is None or at > self.availability_after):
            self.availability_after = at

    def _registry_source_valid(self, row, entity, source):
        return not (row is None and entity in self.mqtt_entities) and source_matches(row, source)

    def _observe_registry_phase(self, entity, valid, now):
        previous = self.registry_valid.get(entity)
        if previous is None:
            self.registry_valid[entity] = None, valid
        elif previous[1] != valid:
            self.registry_valid[entity] = now, valid
        return previous

    def _observe(self, role, valid, at, checked_at, previous_valid=False):
        last_at, was_valid = self.observed.get(role, (None, True))
        delayed = last_at is not None and checked_at < last_at
        if not delayed:
            self.observed[role] = checked_at, valid
        if not valid and (previous_valid or (was_valid and not delayed)):
            self._record_loss(at, availability=role == "availability")

    def _registry_device_change(self, connection, registry_get, entity, old_device):
        target, feedback = (connection.get(CHANNELS[role]) for role in SWITCH_ROLES)
        if not (target and feedback) or entity not in (target, feedback):
            return True
        current = _switch_binding_identity(connection, registry_get)
        was_bound = self.observed.get("switch_binding", (None, True))[1]
        if current is not None:
            # A normal return from a known mismatch only restores the binding.
            rebound = self.binding_identity is not None and current != self.binding_identity
            return was_bound or old_device == current or rebound
        # With both ends already changed, an old value on this side cannot
        # rule out a temporary match. The channel's device identity also changed.
        return True

    def _observe_registry(self, connection, registry_get, entity, roles, payload, at, now):
        """Apply HA's old-field evidence independently of the current measurement phase."""
        action = payload.get("action")
        changes = payload.get("changes") or {}
        changed = REGISTRY_EVIDENCE_FIELDS.intersection(changes)
        new_entity = payload.get("entity_id")
        old_entity = payload.get("old_entity_id")
        renamed_away = old_entity == entity and new_entity != entity
        if action not in ("create", "remove") and old_entity is None and not changed:
            return
        signature = (action, old_entity, new_entity,
                     tuple((field, changes[field]) for field in sorted(changed)))
        live = registry_get(entity)
        valid = self._registry_source_valid(live, entity, connection["source"])
        previous = self._observe_registry_phase(entity, valid, now)
        previous_since, was_valid = previous or (None, False)
        # A healthy poll cannot disprove a historical loss reported later.
        # Only an actual, observed phase change can account for a recovery.
        already_observed = previous_since is not None and at <= previous_since
        unseen_loss = valid and (previous is None or was_valid and not already_observed)
        expected = SOURCE_PLATFORMS.get(connection["source"])
        availability = "availability" in roles
        covered = self.availability_after if availability else self.after
        last_at, seen = self.registry_event_at.get(entity, (at, {}))
        delayed = at < last_at
        # Older deliveries already covered by this role's cutoff cannot
        # create a new epoch. Keep uncovered signatures across benign edits.
        seen = {when: edits for when, edits in seen.items() if covered is None or when >= covered}
        self.registry_event_at[entity] = max(last_at, at), seen
        if covered is not None and (covered > at or delayed and covered == at):
            return
        same_time = seen.setdefault(at, set())
        if signature in same_time:
            return
        same_time.add(signature)

        membership_lost = action == "remove" or renamed_away
        replaced = (action == "create" or old_entity is not None) and was_valid and unseen_loss
        activation_lost = "disabled_by" in changed and (changes["disabled_by"] is None or unseen_loss)
        platform_lost = "platform" in changed and (expected is None or changes["platform"] == expected or unseen_loss)
        origin_changed = changed & REGISTRY_ORIGIN_FIELDS
        device_changed = "device_id" in changed and self._registry_device_change(
            connection, registry_get, entity, changes["device_id"],
        )
        # A known restoration can share an update with a source change.
        # Explicit origin edits also matter while the role remains blocked.
        if membership_lost or replaced or activation_lost or platform_lost or origin_changed or device_changed:
            self._record_loss(now if valid or delayed else at, availability=availability)

    def read(self, connection, states_get, registry_get, now, *, observe, event=None,
             report_time=None, registry_event=None):
        if observe:
            for key in CHANNELS.values():
                entity_id = connection.get(key)
                if entity_id is None or (event is not None and event[0] != entity_id):
                    continue
                row = registry_get(entity_id)
                if getattr(row, "platform", None) == "mqtt":
                    self.mqtt_entities.add(entity_id)
                elif row is not None:
                    self.mqtt_entities.discard(entity_id)
                if event is None:
                    valid = self._registry_source_valid(row, entity_id, connection["source"])
                    self._observe_registry_phase(entity_id, valid, now)

        def snapshot(read, at, report=None):
            return device_snapshot(connection, read, registry_get, at,
                                   after=self.after, availability_after=self.availability_after, report=report,
                                   initialized_at=self.initialized_at, mqtt_entities=self.mqtt_entities)

        current = snapshot(states_get, now)
        if not observe:
            return current

        if event is None:
            at = checked_at = now
            reported = current
            entity = old_state = None
        else:
            entity, old_state, at, checked_at = event
            # A report has an immutable receive time even if HA subsequently
            # updates last_reported on the same State object. Registry events
            # instead validate the live state at the time it is read.
            report = (entity, report_time) if report_time is not None else None
            reported = current if checked_at == now and report is None else snapshot(states_get, checked_at, report)
        boundary = self.after, self.availability_after
        switch_entities = tuple(connection.get(CHANNELS[role]) for role in SWITCH_ROLES)
        if registry_event is not None:
            roles = {role for role, key in CHANNELS.items() if entity is not None and connection.get(key) == entity}
            if roles:
                self._observe_registry(connection, registry_get, entity, roles, registry_event, at, now)
                if boundary != (self.after, self.availability_after):
                    reported = snapshot(states_get, checked_at)
        old_channels = None
        for role, sample in reported["channels"].items():
            if entity is not None and connection.get(CHANNELS[role]) != entity:
                continue
            # A replay waiting on an existing boundary is neither a recovery
            # nor a new loss. Sustained invalidity leaves the boundary stable.
            if sample["quality"] == "awaiting_refresh":
                continue
            valid = self._valid(role, sample)
            previous_valid = False
            if not valid and old_state is not None:
                # The actual old state can prove a recovery whose listener
                # callback has not arrived, including in a late loss event.
                if old_channels is None:
                    old_channels = snapshot(lambda key: old_state if key == entity else states_get(key),
                                            checked_at)["channels"]
                previous_valid = role in old_channels and self._valid(role, old_channels[role])
            self._observe(role, valid, at, checked_at, previous_valid)
        if all(switch_entities) and (entity is None or entity in switch_entities):
            # Registry bindings are live observations, even if a data event
            # for the same entity was delivered late.
            identity = _switch_binding_identity(connection, registry_get)
            binding_at = at if checked_at == now else now
            if identity is not None and self.binding_identity is not None and identity != self.binding_identity:
                self._observe("switch_binding", False, binding_at, now, previous_valid=True)
            self._observe("switch_binding", identity is not None, binding_at, now)
            if identity is not None:
                self.binding_identity = identity
            channels = reported["channels"]
            if identity is not None and all(channels.get(role, {}).get("quality") == "valid" for role in SWITCH_ROLES):
                target, feedback = (channels[role]["value"] for role in SWITCH_ROLES)
                self._observe("switch_agreement", target == feedback, at, checked_at)
        if boundary != (self.after, self.availability_after):
            return snapshot(states_get, now)
        return current
