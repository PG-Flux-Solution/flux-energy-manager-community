"""Opt-in HA presentation of the precision store, isolated from planning."""

from datetime import timedelta
from fractions import Fraction
from pathlib import Path

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry, entity_registry
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import CAPTURE_KEY
from .precision_capture import (
    FRESHNESS, MAX_PENDING, CaptureConfig, CaptureSource, PrecisionCapture, _binding,
)
from .precision_quarter import QUARTER, quarter_start
from .precision_planning import capture_precision, reservation_state
from .precision_reporting import monthly_views, parse_cutover, precision_costs, quarter_display
from .precision_storage import PrecisionStorageError, tariff_history_for_epochs
from .quarter import grid_power_entity, import_meter_entity
from .tariffs import tariff_settings
from .history_lifecycle import RUNTIME_KEY
from .identity_models import CatalogError
from .grid_tariff_integration import ENABLED as GRID_TARIFF_ENABLED, canonical_preview, fingerprint


def _config(hass, entry):
    sources = {
        "import": import_meter_entity(entry), "power": grid_power_entity(entry),
        "export": entry.options.get("export_energy_entity", entry.data.get("export_energy")),
    }
    if not sources["import"] or not sources["power"]:
        raise ValueError("precision_missing_configured_sources")
    registry = entity_registry.async_get(hass)
    power = registry.async_get(sources["power"])
    device = device_registry.async_get(hass).async_get(power.device_id) if power and power.device_id else None
    if device is None or not device.identifiers:
        raise ValueError("unverified_precision_device")
    return CaptureConfig(min(device.identifiers), tuple(
        CaptureSource(channel, entity) for channel, entity in sources.items() if entity
    ))


def verified_history_binding(hass, entry, proof, store_id):
    """Derive ownership from the actual capture and approval registry bindings."""
    from .device_measurements import switch_binding
    from .history_identity import canonical_binding
    from .history_lifecycle import entry_meter_sources
    from .history_deletion import native_binding_evidence

    registry = entity_registry.async_get(hass)
    devices = device_registry.async_get(hass)
    if canonical_binding(entry_meter_sources(hass, entry)) != proof:
        raise CatalogError("native registry proof changed")
    try:
        binding = _binding(hass, _config(hass, entry))
    except ValueError as exc:
        raise CatalogError("native precision binding unavailable") from exc
    profiles = entry.options.get("devices", ())
    if not isinstance(profiles, (list, tuple)):
        raise CatalogError("native safety profiles unavailable")
    targets = []
    for profile in profiles:
        if not isinstance(profile, dict):
            raise CatalogError("native safety profile unavailable")
        connection = profile.get("connection")
        if connection is None or isinstance(connection, dict) and connection.get("source") == "manual":
            continue
        if (not isinstance(connection, dict) or connection.get("source") != "ha_entity"
                or not switch_binding(connection, registry.async_get)):
            raise CatalogError("native safety target unavailable")
        switch = registry.async_get(connection["control_entity"])
        target = devices.async_get(switch.device_id) if switch.device_id else None
        if target is None or not target.identifiers or any(
            row is None or row.disabled_by or row.device_id != target.id
            for row in (registry.async_get(connection[key]) for key in
                        ("feedback_sensor", "power_sensor", "status_sensor", "mode_sensor", "availability_sensor")
                        if connection.get(key))
        ):
            raise CatalogError("native safety target identity unavailable")
        from .approval_planning import revision

        targets.append((target.id, revision(connection)))
    return binding, native_binding_evidence(store_id, entry.entry_id, proof, binding.meter, targets)


async def async_enable_display(hass, entry):
    runtime = hass.data.get(RUNTIME_KEY)
    stores = runtime.managed_stores if runtime is not None else None
    capture = hass.data.get(CAPTURE_KEY)
    if capture is None:
        database = Path(hass.config.path(".storage", "flux_precision_quarter.sqlite"))
        capture = PrecisionCapture(hass, database, {}, dt_util.utcnow, MAX_PENDING,
                                   managed_stores=stores)
        hass.data[CAPTURE_KEY] = capture
    entry_id = entry.entry_id
    verified = None
    if stores is not None:
        from .history_lifecycle import async_entry_proof

        try:
            proof = await async_entry_proof(hass, entry)
            verified, evidence = verified_history_binding(hass, entry, proof, stores.store_id)
            await runtime.verify_native_writer(entry_id, proof, evidence)
        except CatalogError:
            capture.errors[entry_id] = "precision_ownership_unverified"
            return
    if entry_id not in capture.configs:
        try:
            config = _config(hass, entry)
        except ValueError as exc:
            capture.errors[entry_id] = str(exc)
            return
        capture.configs[entry_id] = config
        capture.display_configs.add(entry_id)
    await capture.attach(entry_id, planning=bool(entry.options.get("precision_planning")), verified_binding=verified)
    owner = capture.entries.get(entry_id)
    if owner is None or owner.view().snapshot is None:
        return
    if entry.options.get("precision_cost_cutover"):
        try:
            parse_cutover(entry.options["precision_cost_cutover"])
            demand = entry.options.get("precision_demand_eur_per_kw")
            rate = Fraction(str(demand)) if demand is not None else None
            if rate is not None and rate < 0:
                raise ValueError("invalid_precision_demand_rate")
            await owner.write_store(
                entry_id, capture.store.record_tariff, owner.binding.meter, entry_id, owner.clock(),
                tariff_settings(entry.options), rate,
            )
            owner.cost_cache.pop(entry_id, None)
        except (PrecisionStorageError, ValueError, TypeError, OverflowError, ZeroDivisionError):
            capture.cost_errors[entry_id] = "invalid_precision_cost_configuration"
    try:
        if await hass.async_add_executor_job(capture.store.legacy_migrated, owner.binding.meter):
            return
        if runtime is None:
            history = await Store(hass, 1, "flux_month_history_" + entry_id).async_load()
            original = await Store(hass, 1, "flux_monthly_peak_" + entry_id).async_load()
        else:
            snapshot = await runtime.read(entry_id, runtime.lease(entry_id))
            history = snapshot.get("month", (0, None))[1]
            original = snapshot.get("original_peak", (0, None))[1]
        await owner.write_store(entry_id, capture.store.migrate_legacy, owner.binding.meter, entry_id, history, original)
        owner.reporting_cache = None
        if owner.planning_entries:
            owner.planning_history = None
            await owner.flush()
    except (CatalogError, PrecisionStorageError, HomeAssistantError, OSError, TypeError, ValueError):
        capture.migration_errors[entry_id] = "precision_legacy_migration_failed"
        owner.planning_history = None


def _owner(hass, entry):
    capture = hass.data.get(CAPTURE_KEY)
    if capture is None:
        return None, "precision_capture_pending"
    view = capture.view(entry.entry_id)
    if view.snapshot is None:
        return None, view.issue or "precision_checkpoint_pending"
    return capture.entries[entry.entry_id], None


def display_quarter(hass, entry):
    owner, reason = _owner(hass, entry)
    if owner is None:
        return None, reason
    now = owner.clock()
    view = owner.view()
    if view.snapshot is None:
        return None, view.issue or "precision_checkpoint_pending"
    start = quarter_start(now)
    active = next((row for row in view.snapshot.quarters if row.start == start), None)
    previous = next((row for row in reversed(view.snapshot.quarters) if row.end <= start), None)
    last_wh = None if previous is None else previous.imported.measured_wh
    if last_wh is None and previous is not None:
        last_wh = previous.imported.estimated_wh
    power_sources = {source.identity for source in owner.binding.sources if source.spec.channel == "power"}
    power = next((row.value for row in owner.checkpoint.last_valid if row.channel == "power"
                  and row.source_id in power_sources and "power" not in view.stale_channels
                  and row.measured_at is not None and timedelta(0) <= now - row.measured_at <= FRESHNESS), None)

    result = {
        "source": "flux_precision", "control": "read_only", "measurement_quality": "unknown",
        "measurement_method": "unavailable", "quarter_start": start.isoformat(),
        "quarter_end": (start + QUARTER).isoformat(), "stale_channels": list(view.stale_channels),
        "remaining_seconds": ((start + QUARTER) - now).total_seconds(),
        "last_completed": float(last_wh) / 1000 if last_wh is not None else None,
        "last_completed_start": previous.start.isoformat() if previous else None,
        "last_completed_quality": previous.imported.quality if previous else None,
        "quarter_estimated": True, "safe_allowed_kw": None,
    }
    if active is not None:
        try:
            result.update(quarter_display(active, now, entry.options.get("grid_limit_kw", 5), power))
        except (ValueError, TypeError, OverflowError):
            result["measurement_quality"] = "invalid"
            return result, None
        measured = active.imported.measured_wh is not None
        quality = active.imported.quality
        if not measured and active.imported.estimated_wh is None and "conflicting_observation" in active.issues:
            quality = "invalid"
        result.update({
            "observed_until": active.observed_until.isoformat(),
            "measurement_quality": quality, "export_quality": active.exported.quality,
            "measurement_method": "counter" if measured else
            ("bounded_power_hold" if active.imported.estimated_wh is not None else quality),
            "quarter_estimated": not measured, "revision": active.revision,
            "counter_covered_seconds": float(active.imported.counter_seconds),
            "power_covered_seconds": float(active.imported.power_seconds),
            "measurement_coverage": float(active.imported.counter_seconds) / result["elapsed_seconds"],
            "issues": list(active.issues), "open_delta_count": len(active.open_deltas),
            "limit_kw": float(entry.options.get("grid_limit_kw", 5)), "used_kwh": result["energy"],
            "projection_assumption": "current_grid_import_continues_from_checkpoint",
        })
        if entry.options.get("precision_planning"):
            evidence = capture_precision(hass, entry, now)
            if evidence is not None:
                result.update(evidence.budget.attributes())
                result["planning_revision"] = evidence.revision
            else:
                result.update(remaining=None, safe_remaining_kwh=None, safe_allowed_kw=None,
                              heuristic_remaining_kwh=None, heuristic_allowed_kw=None,
                              budget_quality="unknown", reservation_status=reservation_state(hass, now))
    return result, None


def _history(store, meter, generation, now, zone, authority_generation, materialize):
    if materialize:
        rows, summaries = store.history(meter, generation, authority_generation=authority_generation)
        return rows, monthly_views(rows, summaries, now, zone)
    with store.history_rows(meter, generation, authority_generation=authority_generation) as (rows, summaries):
        return None, monthly_views(rows, summaries, now, zone)


async def _reports(hass, entry, *, materialize=False):
    runtime = hass.data.get(RUNTIME_KEY)
    if runtime is not None:
        try:
            await runtime.read(entry.entry_id, runtime.lease(entry.entry_id))
        except CatalogError:
            return None, "history_authority_unavailable"
    owner, reason = _owner(hass, entry)
    if owner is None:
        return None, reason
    capture = hass.data[CAPTURE_KEY]
    if entry.entry_id in capture.migration_errors:
        return None, capture.migration_errors[entry.entry_id]
    async with owner.reporting_lock:
        if owner.closed or owner.view().snapshot is None:
            return None, "precision_capture_unavailable"
        now = owner.clock()
        checkpoint = owner.checkpoint
        key = (checkpoint.history_generation, quarter_start(now), hass.config.time_zone,
               checkpoint.authority_generation)
        cached = owner.reporting_cache
        if cached is None or cached[0] != key or (materialize and cached[1][0] is None):
            try:
                rows, monthly = await hass.async_add_executor_job(
                    _history, owner.store, owner.binding.meter, checkpoint.generation, now, key[2], key[3],
                    materialize,
                )
            except (PrecisionStorageError, ValueError, TypeError, KeyError, OverflowError):
                return None, "precision_history_unavailable"
            if owner.closed or owner.view().snapshot is None:
                return None, "precision_capture_unavailable"
            owner.reporting_cache = key, (rows, monthly)
        return (*owner.reporting_cache[1], checkpoint.snapshot.open_deltas, owner.binding.meter, key), None


async def async_monthly_display(hass, entry, metric):
    reports, reason = await _reports(hass, entry, materialize=bool(entry.options.get("precision_cost_cutover")))
    return (reports[1][metric], None) if reports is not None else (None, reason)


async def async_cost_preview(hass, entry):
    cutover = entry.options.get("precision_cost_cutover")
    if not cutover:
        return {"status": "precision_cost_cutover_not_configured"}
    reports, reason = await _reports(hass, entry, materialize=True)
    owner, issue = _owner(hass, entry)
    if reports is None or owner is None:
        return {"status": reason or issue}
    if reports[3] != owner.binding.meter:
        return {"status": "precision_capture_unavailable"}
    grid_tariff = entry.options.get(GRID_TARIFF_ENABLED)
    if not grid_tariff and entry.entry_id in hass.data[CAPTURE_KEY].cost_errors:
        return {"status": hass.data[CAPTURE_KEY].cost_errors[entry.entry_id]}
    try:
        cutoff = parse_cutover(cutover)
        now = owner.clock()
        pending = sum(delta.end > cutoff and delta.end <= now for delta in reports[2])
        tariff_options = dict(entry.options) if grid_tariff else None
        runtime = hass.data.get(RUNTIME_KEY)
        epochs = await runtime.tariff_epochs(entry.entry_id) if runtime is not None and not grid_tariff else ()
        key = reports[4], cutoff, pending, fingerprint(tariff_options) if tariff_options else None, epochs
        cached = owner.cost_cache.get(entry.entry_id)
        if cached is not None and cached[0] == key:
            return cached[1]
        if tariff_options is not None:
            value = await hass.async_add_executor_job(
                canonical_preview, tariff_options, reports[0], cutoff, now, pending, hass.config.time_zone,
            )
        else:
            value = await hass.async_add_executor_job(
                _costs, owner.store, owner.binding.meter, entry.entry_id, reports[0],
                pending, cutoff, now, hass.config.time_zone, epochs,
            )
        if owner.closed or owner.view().snapshot is None:
            return {"status": "precision_capture_unavailable"}
        owner.cost_cache[entry.entry_id] = key, value
        return value
    except (CatalogError, PrecisionStorageError, ValueError, TypeError, OverflowError, ArithmeticError, KeyError, AttributeError):
        return {"status": "invalid_precision_cost_configuration"}


def _costs(store, meter, entry_id, rows, pending, cutoff, now, zone, epochs=()):
    tariffs = tariff_history_for_epochs(store, meter, entry_id, epochs)
    if not tariffs:
        return {"status": "precision_tariff_unavailable"}
    # A live open-delta projection ages out of the raw replay window. The
    # preview reserves its booking until an allocation is durably represented.
    preview = precision_costs(rows, (), cutoff, tariffs, now, zone)
    return {"status": "precision_cost_preview", "tariff_known_from": tariffs[0].start.isoformat(),
            "pending_open_deltas": pending, **preview}
