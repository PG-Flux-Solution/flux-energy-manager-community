"""Asynchronous history ownership and drain before lifecycle transitions."""

import asyncio
from concurrent.futures import Future
import os
from pathlib import Path

from .history_identity import MeterSource, canonical_binding
from .history_storage import HistoryCatalog, sync_directory
from .identity_models import CatalogError


RUNTIME_KEY = "flux_history_runtime"
DIRECTORY = "flux_history"
PROSPECTIVE = "history_provenance_required"


class HistoryStore:
    """Entry-scoped facade used by existing sensor checkpoint paths."""

    def __init__(self, runtime, hass, entry, role):
        self._runtime = runtime
        self._hass = hass
        self._entry = entry
        self._role = role
        self._revision = None
        self._lease = runtime.lease(entry.entry_id)
        self.path = runtime.catalog.path

    async def async_load(self):
        try:
            snapshot = await self._runtime.read(self._entry.entry_id, self._lease)
            self._revision, payload = snapshot[self._role]
            return payload
        except (CatalogError, KeyError) as exc:
            raise OSError("history read blocked") from exc

    async def async_save(self, payload):
        try:
            proof = await async_entry_proof(self._hass, self._entry)
            self._revision = await self._runtime.write(
                self._entry.entry_id, self._role, self._revision, payload, proof, self._lease,
            )
        except CatalogError as exc:
            raise OSError("history write blocked") from exc

    async def async_verify_binding(self):
        proof = await async_entry_proof(self._hass, self._entry)
        await self._runtime.verify_writer(self._entry.entry_id, self._lease, proof)


async def async_history_runtime(hass, *, fresh=False):
    """Open an explicitly prepared catalogue, with one owner per HA runtime."""
    async with hass.data.setdefault(RUNTIME_KEY + "_lock", asyncio.Lock()):
        if RUNTIME_KEY in hass.data:
            return hass.data[RUNTIME_KEY]
        directory = Path(hass.config.path(".storage", DIRECTORY))
        allow_provision = fresh and not hass.data.get(RUNTIME_KEY + "_legacy_seen")
        if allow_provision:
            allow_provision = len(hass.config_entries.async_entries("flux_energy_manager")) == 1

        def open_existing():
            marker = directory.with_name(DIRECTORY + ".enabled")
            def write_marker():
                with marker.open("xb") as handle:
                    handle.write(b"2\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                sync_directory(directory.parent)

            try:
                directory.lstat()
            except FileNotFoundError:
                try:
                    marker.lstat()
                except FileNotFoundError:
                    if not allow_provision:
                        return None
                    candidates = (
                        "flux_month_history_*", "flux_monthly_peak_*", "flux_energy_manager_costs_*",
                        "flux_precision_quarter.sqlite*", "flux_approvals.sqlite*",
                        "flux_mobile_notification_attempts*",
                    )
                    directory.parent.mkdir(exist_ok=True)
                    if any(next(directory.parent.glob(pattern), None) is not None for pattern in candidates):
                        raise CatalogError("existing Flux persistence requires a controlled cutover")
                    if not hasattr(os, "O_DIRECTORY"):
                        raise CatalogError("history directory sync unavailable")
                    write_marker()
                    return HistoryCatalog.provision(directory)
                raise CatalogError("managed history directory missing")
            catalog = HistoryCatalog(directory)
            try:
                if not marker.is_file():
                    write_marker()
                if marker.read_bytes() != b"2\n":
                    raise CatalogError("invalid managed history marker")
            except BaseException:
                catalog.close()
                raise
            return catalog

        job = asyncio.ensure_future(hass.async_add_executor_job(open_existing))
        try:
            catalog = await asyncio.shield(job)
        except asyncio.CancelledError:
            catalog = await job
            if catalog is not None:
                await hass.async_add_executor_job(catalog.close)
            raise
        if catalog is None:
            hass.data[RUNTIME_KEY + "_legacy_seen"] = True
            return None
        if hass.data.get(RUNTIME_KEY + "_legacy_seen"):
            await hass.async_add_executor_job(catalog.close)
            raise CatalogError("history cutover requires a stopped runtime")
        from .history_deletion import open_ha_history_stores

        runtime = HistoryRuntime(
            catalog, hass.async_add_executor_job, legacy_journal=directory.parent / "flux_approvals.sqlite",
        )
        try:
            stores = await runtime._job(open_ha_history_stores, catalog, directory.parent)
            if stores is not None:
                await runtime.configure_managed_deletion(stores)
        except BaseException:
            await runtime._job(catalog.close)
            raise
        hass.data[RUNTIME_KEY] = runtime
        return runtime


def entry_meter_sources(hass, entry):
    from homeassistant.helpers import device_registry, entity_registry
    from .quarter import grid_power_entity, import_meter_entity

    entities, devices = entity_registry.async_get(hass), device_registry.async_get(hass)
    identities = []
    export_id = entry.options.get("export_energy_entity", entry.data.get("export_energy"))
    channels = [
        ("power", grid_power_entity(entry), "signed", ("W", "kW")),
        ("import", import_meter_entity(entry), "import", ("Wh", "kWh")),
    ]
    if export_id:
        channels.append(("export", export_id, "export", ("Wh", "kWh")))
    for role, entity_id, direction, units in channels:
        entity = entities.async_get(entity_id) if entity_id else None
        state = hass.states.get(entity_id) if entity_id else None
        device = devices.async_get(entity.device_id) if entity and entity.device_id else None
        unit = state.attributes.get("unit_of_measurement") if state else None
        if entity is None or entity.disabled or device is None or unit not in units:
            raise CatalogError("metering identity unavailable")
        identities.append(MeterSource(role, entity.platform, entity.unique_id, tuple(device.identifiers), unit, direction))
    return identities


async def async_entry_proof(hass, entry):
    return await hass.async_add_executor_job(canonical_binding, entry_meter_sources(hass, entry))


async def async_legacy_inventory(hass, entry):
    """Absence must be demonstrated before authorizing a clean target."""
    from homeassistant.helpers import entity_registry

    registry = entity_registry.async_get(hass)
    costs_registered = bool(registry.async_get_entity_id(
        "sensor", "flux_energy_manager", entry.entry_id + "_energy_costs"
    ))
    names = {
        "month": "flux_month_history_",
        "original_peak": "flux_monthly_peak_",
        "costs": "flux_energy_manager_costs_",
    }
    root = Path(hass.config.path(".storage"))

    def exists():
        sources = {}
        for role, prefix in names.items():
            path = root / (prefix + entry.entry_id)
            try:
                path.lstat()
                sources[role] = "present"
            except FileNotFoundError:
                if any(root.glob(path.name + ".corrupt.*")):
                    sources[role] = "damaged"
        if costs_registered:
            sources.setdefault("costs", "registered")
        return sources

    return await hass.async_add_executor_job(exists)


class HistoryRuntime:
    def __init__(self, catalog, run_job, *, legacy_journal=None):
        self.catalog = catalog
        self._run_job = run_job
        self._lock = asyncio.Lock()
        self._entries = {}
        self._managed_deletion = None
        self._legacy_journal = legacy_journal

    async def _job(self, call, *args):
        pending = asyncio.ensure_future(self._run_job(call, *args))
        cancellation = None
        while not pending.done():
            try:
                await asyncio.shield(pending)
            except asyncio.CancelledError as exc:
                cancellation = exc
        if cancellation is not None:
            if not pending.cancelled():
                pending.exception()
            raise cancellation
        return pending.result()

    async def attach(self, alias, proof):
        async with self._lock:
            row = await self._job(self.catalog.inspect_alias, alias)
            if row is None or row["status"] != "active" or row["alias_status"] != "active":
                raise CatalogError("history recovery pending")
            await self._job(self.catalog.verify_proof, row["uuid"], proof)
            if row["published_operation"] is None:
                raise CatalogError("history publication pending")
            await self._job(self.catalog.read_history, row["uuid"], row["generation"], alias)
            self._entries[alias] = (row["uuid"], row["generation"], proof, object())

    async def unregister(self, alias):
        async with self._lock:
            self._entries.pop(alias, None)

    async def read(self, alias, lease):
        async with self._lock:
            identity, generation, _ = self._check_lease(alias, lease)
            return await self._job(self.catalog.read_history, identity, generation, alias)

    async def write(self, alias, role, revision, value, proof, lease):
        async with self._lock:
            identity, generation, original = self._check_lease(alias, lease)
            if proof != original:
                self._entries.pop(alias, None)
                raise CatalogError("physical binding changed")
            return await self._job(self.catalog.write_history, identity, generation, alias, role, revision, value)

    async def verify_writer(self, alias, lease, proof):
        async with self._lock:
            identity, generation, original = self._check_lease(alias, lease)
            if proof != original:
                self._entries.pop(alias, None)
                raise CatalogError("physical binding changed")
            try:
                await self._job(self.catalog.read_history, identity, generation, alias)
            except CatalogError:
                self._entries.pop(alias, None)
                raise

    async def detach(self, alias):
        async with self._lock:
            self._entries.pop(alias, None)
            return await self._job(self.catalog.detach_alias, alias)

    async def enrol(self, alias, proof, *, confirm=None, ownership=None):
        from .cost_ledger import new_ledger
        from .monthly_forecast import empty_history
        from .identity_models import digest

        async with self._lock:
            existing = await self._job(self.catalog.inspect_alias, alias)
            if confirm is not None:
                await confirm()
            if existing is None:
                identity = await self._job(self.catalog.enrol, alias, proof)
            else:
                if existing["generation"] != 0 or existing["published_operation"] is not None:
                    raise CatalogError("entry already has published catalogue evidence")
                identity = existing["uuid"]
                await self._job(self.catalog.verify_proof, identity, proof)
            objects = {"month": empty_history(), "costs": new_ledger()}
            if ownership is None:
                await self._job(
                    self.catalog.publish_history, identity, 0, alias, alias, digest(proof), "initialize", objects,
                )
            else:
                await self._job(self._deletion_stores().initialize, identity, alias, proof, objects, ownership)
            return identity

    async def restore_preview(self, source, target, proof):
        async with self._lock:
            row, manifest, objects = await self._job(self.catalog.preview_restore, source, target, proof)
            return row, manifest, sorted(objects)

    async def restore_details(self, source, target, proof):
        async with self._lock:
            return await self._job(self.catalog.restore_details, source, target, proof)

    async def inventory(self, alias):
        async with self._lock:
            row = await self._job(self.catalog.inspect_alias, alias)
            return {"catalogue_status": row["status"] if row is not None else "pending"}

    async def configure_managed_deletion(self, stores):
        async with self._lock:
            if stores.catalogue is not self.catalog or self._managed_deletion is not None:
                raise CatalogError("invalid managed deletion adapter")
            await self._job(stores.resume)
            self._managed_deletion = stores

    @property
    def managed_stores(self):
        return self._managed_deletion

    async def verify_safety_lease(self, alias, lease):
        async with self._lock:
            identity, generation, _ = self._check_lease(alias, lease)
            await self._job(self.catalog.read_history, identity, generation, alias)

    async def verify_native_writer(self, alias, proof, evidence):
        async with self._lock:
            identity, generation, current = self._check_lease(alias, self.lease(alias))
            if current != proof:
                raise CatalogError("native writer physical binding changed")
            await self._job(self._deletion_stores().verify_native_writer, identity, generation, alias, evidence)

    def _deletion_stores(self):
        if self._managed_deletion is None:
            raise CatalogError("managed deletion authority unavailable")
        return self._managed_deletion

    async def deletion_preview(self, alias):
        from .history_storage import encode
        from .identity_models import digest

        async with self._lock:
            details = await self._job(self.catalog.inspect_deletion, alias)
            if self._managed_deletion is not None:
                try:
                    plan = await self._job(self._managed_deletion.preview, alias)
                except CatalogError:
                    return details
                if (details["uuid"], details["generation"]) != (plan["uuid"], plan["generation"]):
                    raise CatalogError("deletion inventory changed")
                return {
                    **details,
                    "manifest_digest": digest(encode(plan)), "binding_digest": plan["binding"],
                    "exclusive_meters": len(plan["meters"]), "exclusive_tariffs": len(plan["tariffs"]),
                    "shared_meters": len(plan["shared"]),
                    "excluded": ["legacy", "safety", "recorder", "backups"],
                }
            return details

    async def confirm_deletion(self, alias, manifest_digest, consume, authorized):
        from .history_storage import encode
        from .identity_models import digest

        async with self._lock:
            stores = self._deletion_stores()
            plan = await self._job(stores.preview, alias)
            if (any(value[0] == plan["uuid"] for value in self._entries.values())
                    or digest(encode(plan)) != manifest_digest):
                raise CatalogError("deletion preview changed or writers still admitted")

            loop = asyncio.get_running_loop()

            def on_loop(check):
                result = Future()

                def invoke():
                    try:
                        result.set_result(check())
                    except BaseException as exc:
                        result.set_exception(exc)

                loop.call_soon_threadsafe(invoke)
                return result.result()

            await self._job(stores.commit, alias, plan, lambda: on_loop(consume), lambda: on_loop(authorized))
            await self._job(stores.resume)
            return await self._job(stores.status, alias)

    async def deletion_status(self, alias):
        async with self._lock:
            stores = self._deletion_stores()
            await self._job(stores.resume)
            return await self._job(stores.status, alias)

    async def write_managed_precision(self, alias, lease, method, *args, **kwargs):
        """Serialize precision writer admission, completion and detach."""
        from functools import partial

        async with self._lock:
            identity, generation, _ = self._check_lease(alias, lease)
            stores = self._deletion_stores()
            return await self._job(partial(stores.write, identity, generation, alias, method, *args, **kwargs))

    async def tariff_epochs(self, alias):
        async with self._lock:
            identity, _, _ = self._check_lease(alias, self.lease(alias))
            return await self._job(self.catalog.tariff_epochs, identity)

    async def mobile_restored_at(self, alias):
        async with self._lock:
            identity, _, _ = self._check_lease(alias, self.lease(alias))
            return await self._job(self.catalog.mobile_restored_at, identity)

    async def restore(self, source, target, proof, identity, generation, manifest, *, confirm=None, ownership=None):
        async with self._lock:
            if self._managed_deletion is not None and ownership is None:
                raise CatalogError("restore requires verified safety binding")
            if confirm is not None:
                await confirm()
            self._entries.pop(target, None)
            if ownership is not None:
                return await self._job(
                    self._deletion_stores().restore, source, target, proof, identity, generation, manifest, ownership,
                )
            return await self._job(self._restore_legacy, source, target, proof, identity, generation, manifest)

    def _restore_legacy(self, source, target, proof, identity, generation, manifest):
        if self._legacy_journal is None:
            return self.catalog.restore_verified(source, target, proof, identity, generation, manifest)
        from datetime import datetime, timezone
        from .approval_journal import JournalError, SQLiteDispatchJournal

        journal = SQLiteDispatchJournal.open_existing(self._legacy_journal)
        try:
            with journal.history_fence_guard(None, (), datetime.now(timezone.utc), require_clear=True):
                return self.catalog.restore_verified(source, target, proof, identity, generation, manifest)
        except JournalError as exc:
            raise CatalogError("legacy restore safety authority unavailable") from exc

    async def reconcile_missing(self, entry_exists):
        async with self._lock:
            missing = await self._job(self.catalog.published_active_entries)
            for alias in missing:
                if not entry_exists(alias) and alias not in self._entries:
                    await self._job(self.catalog.detach_alias, alias)

    def lease(self, alias):
        entry = self._entries.get(alias)
        if entry is None:
            raise CatalogError("history writer is not admitted")
        return entry[3]

    def _check_lease(self, alias, lease):
        if self.lease(alias) is not lease:
            raise CatalogError("history writer lease is superseded")
        return self._entries[alias][:3]
