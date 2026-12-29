"""Installation-wide quota and serialized Home Assistant entry writes."""

from asyncio import CancelledError, Lock, ensure_future, shield
from contextlib import asynccontextmanager
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from hashlib import sha256
from enum import Enum, auto
import json
from pathlib import Path
from uuid import uuid4

from .device_counting import COMMUNITY_LIMIT
from .devices import DEVICE_CHANNEL_DOMAINS, migrate_device_profiles
from .identity_catalog import file_lock
from .identity_models import CatalogError, alias_digest
from .quota_inventory import WITNESS, InventoryCatalog

DOMAIN = "flux_energy_manager"
LOCK = "flux_options_write_lock"
ASSIGNMENTS = "flux_consumer_assignments"
OPERATION = "flux_consumer_operation"
INVENTORY = "flux_consumer_inventory_receipt"
INVENTORY_ORIGIN = "flux_consumer_inventory_origin"
PROTECTED = frozenset(("devices", ASSIGNMENTS, OPERATION, INVENTORY, INVENTORY_ORIGIN))
_UNSET = object()


class OptionsConflict(ValueError):
    """The displayed draft no longer matches the current entry or evidence."""


@dataclass(frozen=True, slots=True)
class Quota:
    confirmed: tuple[str, ...]
    unresolved: tuple[tuple[str, str], ...]
    revision: str
    infrastructure: tuple[str, ...] = ()
    edition: str = "community"
    limit: int = COMMUNITY_LIMIT

    @property
    def free(self):
        return None if self.unresolved else max(0, self.limit - len(self.confirmed))

    @property
    def over_limit(self):
        return max(0, len(self.confirmed) - self.limit)


def _digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _profiles(options):
    values = options.get("devices", ())
    if not isinstance(values, (list, tuple)) or any(
        not isinstance(profile, Mapping) or not isinstance(profile.get("id"), str) or not profile["id"]
        for profile in values
    ):
        raise OptionsConflict("quota_unresolved")
    profiles = {profile["id"]: dict(profile) for profile in values}
    if len(profiles) != len(values):
        raise OptionsConflict("quota_unresolved")
    return profiles


def _records(options):
    raw = options.get(ASSIGNMENTS, {"version": 1, "profiles": {}})
    if not isinstance(raw, Mapping) or raw.get("version") != 1 or not isinstance(raw.get("profiles"), Mapping):
        raise OptionsConflict("quota_unresolved")
    return dict(raw["profiles"])


def _roles(profile):
    connection = profile.get("connection", profile)
    if not isinstance(connection, Mapping):
        raise OptionsConflict("quota_unresolved")
    return {key: connection[key] for key in DEVICE_CHANNEL_DOMAINS if connection.get(key)}


def _confirmed(record, profile, entry_id):
    return (
        isinstance(record, Mapping) and isinstance(record.get("id"), str) and bool(record["id"])
        and record.get("entry") == entry_id and record.get("profile") == profile["id"]
        and record.get("classification") == "managed_consumer" and record.get("roles") == _roles(profile)
        and record.get("source") == _source(profile)
        and record.get("kind") in ("administrator_confirmation", "registry_binding")
        and bool(record.get("operation")) and bool(record.get("revision"))
    )


def _source(profile):
    connection = profile.get("connection", profile)
    return connection.get("source", "ha_entity")


def confirmed_profiles(entry_id, options):
    """Read entry-owned assignments before applying live registry conflicts."""
    try:
        records = _records(options)
        confirmed = {
            profile_id: records[profile_id]["id"]
            for profile_id, profile in _profiles(options).items()
            if _confirmed(records.get(profile_id), profile, entry_id)
        }
    except OptionsConflict:
        return {}
    return confirmed


def quota(entries, *, replacement=None, registry_get=None):
    """Derive occupancy from every extant Flux Entry, including unloaded ones."""
    confirmed = set()
    unresolved = registry_conflicts(entries, registry_get, replacement)
    evidence = []
    infrastructure = set()
    for entry in entries:
        options = replacement[1] if replacement is not None and replacement[0] == entry.entry_id else entry.options
        for key in ("grid_power_entity", "import_energy_entity", "export_energy_entity",
                    "battery_power_entity", "battery_soc_entity", "pv_power_entity", "house_power_entity"):
            if isinstance(options.get(key), str) and options[key]:
                infrastructure.add(options[key])
        data = getattr(entry, "data", {})
        infrastructure.update(data[key] for key in ("grid", "energy", "export_energy") if isinstance(data.get(key), str))
        try:
            profiles, records = _profiles(options), _records(options)
            for profile_id, profile in profiles.items():
                record = records.get(profile_id)
                key = (entry.entry_id, profile_id)
                if key not in unresolved and _confirmed(record, profile, entry.entry_id):
                    confirmed.add(record["id"])
                    evidence.append((entry.entry_id, profile_id, record["id"], record["revision"]))
                else:
                    unresolved.add(key)
            unresolved.update((entry.entry_id, key) for key in records.keys() - profiles.keys())
        except OptionsConflict:
            unresolved.add((entry.entry_id, ""))
    return Quota(tuple(sorted(confirmed)), tuple(sorted(unresolved)),
                 _digest((sorted(evidence), sorted(unresolved))), tuple(sorted(infrastructure)))


def _entries(hass):
    return hass.config_entries.async_entries(DOMAIN)


def options_lock(hass):
    return hass.data.setdefault(LOCK, Lock())


def _live_entry(hass, entry):
    current = hass.config_entries.async_get_entry(entry.entry_id)
    if current is None or current is not entry:
        raise OptionsConflict("options_changed")
    return current


async def write_options(hass, entry, updates, *, expected=None):
    """Transform current options once; the caller returns a form or abort, never data."""
    async with options_lock(hass):
        entry = _live_entry(hass, entry)
        current = dict(entry.options)
        patch = updates(current) if callable(updates) else updates
        if PROTECTED.intersection(patch):
            raise OptionsConflict("options_changed")
        if expected is not None and any(current.get(key, _UNSET) != expected.get(key, _UNSET) for key in patch):
            raise OptionsConflict("options_changed")
        if any(current.get(key, _UNSET) != value for key, value in patch.items()):
            hass.config_entries.async_update_entry(entry, options={**current, **patch})


async def migrate_options(hass, entry):
    async with options_lock(hass):
        if entry.version == 1:
            options = dict(entry.options)
            profiles = options.get("devices", ())
            if not isinstance(profiles, (list, tuple)) or any(not isinstance(p, dict) for p in profiles):
                return False
            if "devices" in options:
                options["devices"] = migrate_device_profiles(profiles)
            hass.config_entries.async_update_entry(entry, version=2, options=options)
        return entry.version == 2


def _footprint(entry_id, options):
    profiles, records = _profiles(options), _records(options)
    evidence = {}
    for profile_id in sorted(profiles.keys() | records.keys()):
        profile, record = profiles.get(profile_id), records.get(profile_id)
        logical = record["id"] if profile is not None and _confirmed(record, profile, entry_id) else None
        facts = [_roles(profile), _source(profile)] if profile is not None else []
        # Persist only opaque profile/entry keys, logical IDs and digested
        # binding evidence. Display names, state and readings are excluded.
        evidence[alias_digest(profile_id)] = [_digest([facts, record]), logical]
    receipt = options.get(INVENTORY)
    return {"receipt": receipt, "profiles": evidence} if evidence or receipt is not None else None


def _observed(entries):
    observed, invalid = {}, set()
    for entry in entries:
        alias = alias_digest(entry.entry_id)
        try:
            if (value := _footprint(entry.entry_id, entry.options)) is not None:
                observed[alias] = value
        except (OptionsConflict, TypeError, ValueError):
            invalid.add(alias)
    return observed, invalid


def _foreign_origins(entries, snapshot):
    if snapshot is None:
        return set()
    instance = snapshot[0]["installation"]
    return {alias_digest(entry.entry_id) for entry in entries
            if entry.options.get(INVENTORY_ORIGIN) not in (None, instance)}


def _view(live, observed, invalid, snapshot):
    uncertain = set(live.unresolved)
    confirmed = set(live.confirmed)
    uncertain.update((alias, "invalid_inventory") for alias in invalid)
    if snapshot is None:
        uncertain.add(("", "inventory_unavailable"))
        head = None
    else:
        head, rows, pending = snapshot
        if pending is not None:
            uncertain.add((pending["alias"], "inventory_pending"))
        for alias, row in rows.items():
            value = observed.get(alias)
            if not row["removed"]:
                confirmed.update(fact[1] for fact in row["evidence"]["profiles"].values() if fact[1] is not None)
                if value != row["evidence"]:
                    uncertain.add((alias, "inventory_mismatch"))
            elif value is not None:
                uncertain.add((alias, "retired_inventory_reappeared"))
        uncertain.update((alias, "inventory_unrecorded") for alias in observed.keys() - rows.keys())
    issues = tuple(sorted(uncertain))
    return replace(live, confirmed=tuple(sorted(confirmed)), unresolved=issues,
                   revision=_digest([live.revision, head, issues]))


async def _job(hass, method, *args, close_on_cancel=False):
    pending = ensure_future(hass.async_add_executor_job(method, *args))
    cancellation = None
    while not pending.done():
        try:
            await shield(pending)
        except CancelledError as exc:
            cancellation = exc
    if cancellation is not None:
        if not pending.cancelled() and pending.exception() is None and close_on_cancel:
            result = pending.result()
            if result is not None:
                result.close()
        raise cancellation
    return pending.result()


@asynccontextmanager
async def _inventory(hass):
    storage = Path(hass.config.path(".storage"))
    witness = Path(hass.config.path(WITNESS))
    try:
        # Keep the lock in the existing HA configuration root, even before
        # provisioning. Never unlink it or use its existence as authority.
        lease = await _job(hass, file_lock, witness.with_name(WITNESS + ".lock"), close_on_cancel=True)
    except (CatalogError, OSError):
        lease = None
    if lease is None:
        yield None
        return
    try:
        yield InventoryCatalog(storage, witness)
    finally:
        lease.close()


async def _reconcile(hass, catalog, observed):
    if catalog is None:
        return None
    try:
        return await _job(hass, catalog.reconcile, observed)
    except (CatalogError, OSError, ValueError, TypeError, KeyError):
        return None


async def live_quota(hass, *, registry_get=None):
    if registry_get is None:
        from homeassistant.helpers import entity_registry

        registry_get = entity_registry.async_get(hass).async_get

    async with options_lock(hass), _inventory(hass) as catalog:
        entries = _entries(hass)
        observed, invalid = _observed(entries)
        snapshot = await _reconcile(hass, catalog, observed)
        fresh = _entries(hass)
        current, current_invalid = _observed(fresh)
        view = quota(fresh, registry_get=registry_get)
        return _view(view, current, current_invalid | _foreign_origins(fresh, snapshot), snapshot)


def _bootstrap_history_complete(storage, aliases):
    """Use extant D1 aliases to reject a contradictory initial inventory.

    This is a read of D1 evidence only. A meter detach or tombstone is
    never used to delete a quota row or to mint free capacity.
    """
    from .history_lifecycle import DIRECTORY
    from .history_storage import HistoryCatalog

    directory = Path(storage) / DIRECTORY
    marker = directory.with_name(DIRECTORY + ".enabled")
    try:
        directory.lstat()
    except FileNotFoundError:
        try:
            marker.lstat()
        except FileNotFoundError:
            return True
        return False
    return HistoryCatalog.quota_entry_aliases(directory) <= aliases


def _baseline(entries):
    aliases = {alias_digest(entry.entry_id) for entry in entries}
    observed, invalid = _observed(entries)
    if invalid or any(INVENTORY in entry.options or INVENTORY_ORIGIN in entry.options for entry in entries):
        raise OptionsConflict("quota_unresolved")
    return aliases, observed, _digest([sorted(aliases), observed])


async def inventory_setup_preview(hass):
    """Return a one-use digest for a deliberate first attestation, if eligible."""
    async with options_lock(hass), _inventory(hass) as catalog:
        if catalog is None:
            return None
        try:
            if not await _job(hass, catalog.is_unprovisioned):
                return None
            aliases, observed, digest = _baseline(_entries(hass))
            if not await _job(hass, _bootstrap_history_complete, catalog.directory.parent, aliases):
                return None
            return digest, len(aliases), sum(len(row["profiles"]) for row in observed.values())
        except (CatalogError, OSError, ValueError, TypeError):
            return None


async def establish_inventory(hass, expected):
    """Attest a pre-R1 inventory explicitly. Never recreate a damaged witness."""
    async with options_lock(hass), _inventory(hass) as catalog:
        if catalog is None:
            raise OptionsConflict("quota_unresolved")
        try:
            aliases, observed, digest = _baseline(_entries(hass))
            if not expected or expected != digest:
                raise OptionsConflict("options_changed")
            if not await _job(hass, _bootstrap_history_complete, catalog.directory.parent, aliases):
                raise OptionsConflict("quota_unresolved")
            if _baseline(_entries(hass))[2] != digest:
                raise OptionsConflict("options_changed")
            rows = {alias: {"removed": False, "evidence": value} for alias, value in observed.items()}
            head = await _job(hass, catalog.establish, rows)
            # Stamp surviving entries without replacing device options. A
            # restored Config Entry can then independently disprove first use
            # even if both inventory files were omitted from the restore.
            current = _entries(hass)
            footprints, invalid = _observed(current)
            for entry in current:
                alias = alias_digest(entry.entry_id)
                if (alias in aliases and alias not in invalid and footprints.get(alias) == observed.get(alias)
                        and INVENTORY_ORIGIN not in entry.options):
                    hass.config_entries.async_update_entry(
                        entry, options={**entry.options, INVENTORY_ORIGIN: head["installation"]},
                    )
        except (CatalogError, OSError) as exc:
            raise OptionsConflict("quota_unresolved") from exc


async def retire_entry(hass, entry):
    """Record an actual HA removal. Missing entries found at startup stay held."""
    if getattr(getattr(entry, "state", None), "name", None) == "FAILED_UNLOAD":
        return False
    async with options_lock(hass), _inventory(hass) as catalog:
        if catalog is None or hass.config_entries.async_get_entry(entry.entry_id) is not None:
            return False
        try:
            footprint = _footprint(entry.entry_id, entry.options)
            if footprint is None:
                return True
            observed, _ = _observed(_entries(hass))
            snapshot = await _reconcile(hass, catalog, observed)
            if snapshot is None or snapshot[2] is not None or _foreign_origins((entry,), snapshot):
                return False
            if hass.config_entries.async_get_entry(entry.entry_id) is not None:
                return False
            await _job(hass, catalog.retire, snapshot[0], alias_digest(entry.entry_id), footprint)
        except (CatalogError, OSError, TypeError, ValueError, KeyError):
            return False
        return True

def current_assignment(entry, profile_id):
    return _records(entry.options).get(profile_id)


class RegistryBinding(Enum):
    CONFIRMED = auto()
    INSUFFICIENT = auto()
    CONFLICTING = auto()


def _registry_binding(profile, registry_get):
    """Distinguish positive contradictions from missing corroboration."""
    evidence = {}
    for role, entity_id in _roles(profile).items():
        entity = registry_get(entity_id)
        if entity is not None and not entity.disabled_by and entity.device_id:
            evidence[role] = (entity.id, entity.device_id)
    devices = {device for _, device in evidence.values()}
    distinct = {identifier for identifier, _ in evidence.values()}
    if len(devices) > 1:
        return RegistryBinding.CONFLICTING, None, evidence
    if len(distinct) >= 2:
        return RegistryBinding.CONFIRMED, next(iter(devices)), evidence
    return RegistryBinding.INSUFFICIENT, None, evidence


def registry_conflicts(entries, registry_get, replacement=None):
    """Find profiles unsafe to plan or confirm, including unassigned registry conflicts."""
    groups = {}
    blocked = set()
    conflicting_groups = set()
    device_owners = {}
    for entry in entries:
        options = replacement[1] if replacement and replacement[0] == entry.entry_id else entry.options
        try:
            profiles, records = _profiles(options), _records(options)
        except OptionsConflict:
            blocked.add((entry.entry_id, ""))
            continue
        for profile_id, item in profiles.items():
            key = (entry.entry_id, profile_id)
            try:
                status, registry_id, current = (
                    _registry_binding(item, registry_get) if registry_get is not None
                    else (RegistryBinding.INSUFFICIENT, None, {})
                )
                record = records.get(profile_id)
                if not _confirmed(record, item, entry.entry_id):
                    if profile_id in records or status is RegistryBinding.CONFLICTING:
                        blocked.add(key)
                    continue
                logical_id = record["id"]
                group = groups.setdefault(logical_id, (set(), set()))
                group[0].add(key)
                if status is RegistryBinding.CONFLICTING:
                    conflicting_groups.add(logical_id)
                preserved = record.get("registry_roles", {})
                saved_device = record.get("registry_device")
                if (not isinstance(preserved, Mapping)
                        or any(role not in record["roles"] or not isinstance(proof, (tuple, list))
                               or len(proof) != 2 or not all(isinstance(value, str) and value for value in proof)
                               for role, proof in preserved.items())
                        or (saved_device is not None and not isinstance(saved_device, str))):
                    conflicting_groups.add(logical_id)
                    continue
                if registry_get is not None and any(tuple(proof) != current.get(role) for role, proof in preserved.items()):
                    conflicting_groups.add(logical_id)
                group[1].update(proof[1] for proof in (*current.values(), *preserved.values()))
                if saved_device:
                    group[1].add(saved_device)
                for device_id in {saved_device, registry_id} - {None, ""}:
                    device_owners.setdefault(device_id, set()).add(logical_id)
            except (OptionsConflict, TypeError, ValueError):
                blocked.add(key)
    conflicting_groups.update(identity for identity, (_, devices) in groups.items() if len(devices) > 1)
    conflicting_groups.update(identity for identities in device_owners.values() if len(identities) > 1
                              for identity in identities)
    blocked.update(key for identity in conflicting_groups for key in groups[identity][0])
    return blocked


def registry_binding_candidates(entries, registry_id):
    return {
        identity
        for entry in entries
        for profile_id, identity in confirmed_profiles(entry.entry_id, entry.options).items()
        if _records(entry.options)[profile_id].get("registry_device") == registry_id
    } if registry_id else set()


async def write_profile(hass, entry, *, operation, profile_id, expected, candidate,
                        choice=None, expected_assignment=None, registry_get, validate):
    """Revalidate and write one profile, its binding and the operation receipt."""
    async with options_lock(hass), _inventory(hass) as catalog:
        entry = _live_entry(hass, entry)
        entries = _entries(hass)
        observed, invalid = _observed(entries)
        snapshot = await _reconcile(hass, catalog, observed)
        _live_entry(hass, entry)
        if _observed(_entries(hass)) != (observed, invalid):
            raise OptionsConflict("options_changed")
        options = dict(entry.options)
        before_live = quota(entries, registry_get=registry_get)
        foreign = _foreign_origins(entries, snapshot)
        before = _view(before_live, observed, invalid | foreign, snapshot)
        identity = _digest((profile_id, candidate, choice))
        receipt = options.get(OPERATION, {})
        if isinstance(receipt, Mapping) and receipt.get("id") == operation:
            if receipt.get("identity") != identity or _profiles(options).get(profile_id) != candidate:
                raise OptionsConflict("options_changed")
            if before.unresolved:
                raise OptionsConflict("transaction_unconfirmed")
            return before
        profiles, records = _profiles(options), _records(options)
        old = profiles.get(profile_id)
        if (old != expected or records.get(profile_id) != expected_assignment
                or (old is None and candidate is None)):
            raise OptionsConflict("options_changed")
        unchanged = False
        if candidate is None:
            profiles.pop(profile_id)
            records.pop(profile_id, None)
        else:
            validate(candidate, old)
            before_record = records.get(profile_id)
            roles = _roles(candidate)
            source = _source(candidate)
            unchanged = old is not None and roles == _roles(old) and source == _source(old)
            if not (unchanged and choice is None):
                binding, registry_id, evidence = _registry_binding(candidate, registry_get)
                if binding is RegistryBinding.CONFLICTING:
                    raise OptionsConflict("identity_conflict")
                matches = registry_binding_candidates(entries, registry_id)
                if len(matches) > 1:
                    raise OptionsConflict("quota_unresolved")
                existing = before_record["id"] if old is not None and _confirmed(before_record, old, entry.entry_id) else None
                bound = next(iter(matches), None)
                if unchanged and existing and choice not in (None, existing):
                    raise OptionsConflict("identity_conflict")
                if choice == "new":
                    if bound:
                        raise OptionsConflict("identity_conflict")
                    logical_id = existing if unchanged and existing else uuid4().hex
                elif choice in before_live.confirmed and (bound is None or bound == choice):
                    if registry_id and any(
                        _records(row.options)[key].get("registry_device") not in (None, registry_id)
                        for row in entries for key, identity in confirmed_profiles(row.entry_id, row.options).items()
                        if identity == choice
                    ):
                        raise OptionsConflict("identity_conflict")
                    logical_id = choice
                elif choice is None and bound:
                    logical_id = bound
                elif choice is None and unchanged and existing:
                    logical_id = existing
                else:
                    raise OptionsConflict("identity_confirmation_required")
                records[profile_id] = {
                    "id": logical_id, "entry": entry.entry_id, "profile": profile_id,
                    "classification": "managed_consumer", "roles": roles, "source": source,
                    "registry_roles": evidence, "registry_device": registry_id,
                    "kind": "registry_binding" if choice is None else "administrator_confirmation",
                    "operation": operation, "confirmed_at": datetime.now(timezone.utc).isoformat(),
                    "revision": _digest((before.revision, roles, evidence, operation)),
                }
            profiles[profile_id] = candidate
        updated = {**options, "devices": list(profiles.values()),
                   ASSIGNMENTS: {"version": 1, "profiles": records}}
        live_after = quota(entries, replacement=(entry.entry_id, updated), registry_get=registry_get)
        if candidate is not None and (not unchanged or choice is not None):
            if (entry.entry_id, profile_id) in registry_conflicts(entries, registry_get, (entry.entry_id, updated)):
                raise OptionsConflict("identity_conflict")
        alias = alias_digest(entry.entry_id)
        old_scope, new_scope = _footprint(entry.entry_id, options), _footprint(entry.entry_id, updated)
        changed = old_scope != new_scope
        if changed:
            if snapshot is None or snapshot[2] is not None or alias in foreign:
                raise OptionsConflict("quota_unresolved")
            head, rows, _ = snapshot
            record = rows.get(alias)
            if ((record is not None and (record["removed"] or record["evidence"] != old_scope))
                    or (record is None and old_scope is not None)):
                raise OptionsConflict("quota_unresolved")
            # A confirmation of existing legacy evidence can expose an
            # over-limit installation. It is not a new consumer admission.
            if candidate is not None and (old is None or not unchanged):
                if before.unresolved or live_after.unresolved:
                    raise OptionsConflict("quota_unresolved")
                if set(live_after.confirmed) - set(before_live.confirmed) and live_after.over_limit:
                    raise OptionsConflict("quota_limit_reached")
            updated[INVENTORY] = {"installation": head["installation"], "operation": operation}
            updated[INVENTORY_ORIGIN] = head["installation"]
            new_scope = _footprint(entry.entry_id, updated)
            try:
                await _job(hass, catalog.stage, head, alias, old_scope, new_scope)
            except (CatalogError, OSError, ValueError, TypeError, KeyError) as exc:
                raise OptionsConflict("quota_unresolved") from exc
            _live_entry(hass, entry)
            current_entries = _entries(hass)
            if (entry.options != options or _observed(current_entries) != (observed, invalid)
                    or _foreign_origins(current_entries, snapshot) != foreign
                    or quota(current_entries, registry_get=registry_get) != before_live
                    or quota(current_entries, replacement=(entry.entry_id, updated), registry_get=registry_get) != live_after):
                raise OptionsConflict("options_changed")
            if candidate is not None:
                validate(candidate, old)
        updated[OPERATION] = {"id": operation, "identity": identity, "revision": live_after.revision}
        hass.config_entries.async_update_entry(entry, options=updated)
        if changed:
            fresh, _ = _observed(_entries(hass))
            snapshot = await _reconcile(hass, catalog, fresh)
            if (snapshot is None or snapshot[2] is not None or fresh.get(alias) != new_scope
                    or snapshot[1].get(alias) != {"removed": False, "evidence": new_scope}):
                raise OptionsConflict("transaction_unconfirmed")
            current = _entries(hass)
            current_observed, errors = _observed(current)
            return _view(quota(current, registry_get=registry_get), current_observed,
                         errors | _foreign_origins(current, snapshot), snapshot)
        return _view(live_after, observed, invalid | foreign, snapshot)
