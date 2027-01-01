"""Read-only sensors for Flux Energy Manager."""

from datetime import timedelta, datetime, timezone
from functools import partial
from types import MappingProxyType
from asyncio import CancelledError, Lock, current_task, ensure_future, gather, shield
from copy import deepcopy
from json import load as load_json
from logging import getLogger
from pathlib import Path
from stat import S_ISREG
from time import monotonic
from math import isfinite

import voluptuous as vol
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import EVENT_HOMEASSISTANT_FINAL_WRITE
from homeassistant.core import CoreState
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from homeassistant.helpers import entity_registry
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store

from .data import battery_snapshot, pv_forecast_snapshot
from .device_measurements import (
    device_snapshot, legacy_state, mqtt_recovery, power_metadata_valid, prune_mqtt_recovery, source_matches,
)
from .battery_planning import battery_budget
from .device_quota import confirmed_profiles, registry_conflicts
from .cost_ledger import (
    new_ledger, observe_sources, billing_estimate, restore_ledger, ensure_meter_identity,
    managed_baseline_interrupted,
)
from .quarter import grid_power_entity, import_meter_entity, observe_quarter_source, quarter_plan_status, quarter_snapshot
from .monthly_forecast import empty_history, record_quarter, prune, month_metrics
from .precision_display import async_cost_preview, async_monthly_display, display_quarter
from .history_lifecycle import HistoryStore, RUNTIME_KEY
from .identity_models import CatalogError
from .grid_budget import PLANNING_MARGIN_KWH, grid_budget
from .precision_planning import (
    PLANNING_EVIDENCE_CHANGED, planning_measurement, precision_context, precision_dependencies,
    publish_planning_evidence, reservation_deadline, reservation_state,
)
from .tariffs import tariff_settings, tariff_rate, fixed_monthly
from .grid_tariff_integration import ENABLED as GRID_TARIFF_ENABLED, current_attributes
from .optimization import DEFAULT_HORIZON_HOURS, advice_text, optimize, optimize_prepared
from .planning_inputs import prepare_planning
from .planning_coordinator import KEY as PLANNING_KEY, PlanningCoordinator
from .milp_coordinator import (
    DEPLOYMENT_QUALIFIED, MilpCoordinator, backend_diagnostics, profile_revision,
)
from .devices import (
    DEVICE_CHANNEL_DOMAINS,
    classify_boiler_mode,
    device_activity,
    dishwasher_activity,
    dryer_activity,
    plan_inputs,
    washer_activity,
)
from .engine import plan
from .economics import compare_windows
from .washer_cycle import WasherCycle, update_cycle

SCAN_INTERVAL = timedelta(seconds=15)
FORECAST_REFRESH_SECONDS = 1800
FORECAST_RETRY_SECONDS = 300
FORECAST_MAX_AGE_SECONDS = 7200
COST_RECOVERY_SERVICE = "confirm_cost_baseline"
LEGACY_COST_RECOVERY_COMMAND = "flux_energy_manager/confirm_legacy_cost_baseline"
COST_MISSING_REASON = "existing_cost_ledger_missing"
_LOGGER = getLogger(__name__)

COST_RECOVERY_WS_COPY = {
    "en": {
        "unauthorized": "Legacy cost recovery requires an active authenticated administrator connection.",
        "blocked": "Legacy cost recovery could not be confirmed. Check the Flux cost sensor before retrying.",
    },
    "de": {
        "unauthorized": "Die Legacy-Kostenwiederherstellung erfordert eine aktive authentifizierte Administratorverbindung.",
        "blocked": "Die Legacy-Kostenwiederherstellung konnte nicht bestätigt werden. Prüfe vor einem erneuten Versuch den Flux-Kostensensor.",
    },
}


def _register_legacy_cost_recovery(hass, entities):
    key = "flux_legacy_cost_recovery_registered"
    if "websocket_api" not in hass.config.components or hass.data.get(key):
        return

    from homeassistant.components import websocket_api
    from homeassistant.core import callback
    from homeassistant.exceptions import Unauthorized

    @websocket_api.websocket_command({
        "type": LEGACY_COST_RECOVERY_COMMAND,
        vol.Required("entry_id"): vol.All(str, vol.Length(min=1, max=128)),
        vol.Optional("language", default="en"): vol.In(("en", "de")),
    })
    @callback
    def command(hass, connection, msg):
        copy = COST_RECOVERY_WS_COPY[msg.get("language", "en")]
        message_id = msg["id"]
        if (
            not isinstance(connection, websocket_api.ActiveConnection)
            or connection.hass is not hass
            or not connection.refresh_token_id
            or not connection.user.is_active
            or not connection.user.is_admin
            or not isinstance(connection.subscriptions, dict)
            or message_id in connection.subscriptions
        ):
            connection.send_error(message_id, "unauthorized", copy["unauthorized"])
            return

        user_id = connection.user.id
        refresh_id = connection.refresh_token_id
        open_request = True

        def disconnected():
            nonlocal open_request
            open_request = False

        def finish():
            disconnected()
            if connection.subscriptions.get(message_id) is disconnected:
                del connection.subscriptions[message_id]

        async def confirm_admin():
            current = await hass.auth.async_get_user(user_id)
            credential = hass.auth.async_get_refresh_token(refresh_id)
            if (
                not open_request
                or connection.subscriptions.get(message_id) is not disconnected
                or connection.refresh_token_id != refresh_id
                or connection.user.id != user_id
                or current is None or current.id != user_id or not current.is_active or not current.is_admin
                or credential is None or credential.user.id != user_id
                or not credential.user.is_active or not credential.user.is_admin
                or (credential.expire_at is not None and credential.expire_at <= dt_util.utcnow().timestamp())
            ):
                raise Unauthorized()

        async def recover():
            try:
                await confirm_admin()
                costs = entities.get(msg["entry_id"])
                if costs is None:
                    raise HomeAssistantError("Flux cost sensor is not loaded for that config entry.")
                await costs.async_confirm_cost_baseline(user_id, confirm_admin)
                if open_request:
                    connection.send_result(message_id, {"status": "checkpoint_verified"})
            except Unauthorized:
                if open_request:
                    connection.send_error(message_id, "unauthorized", copy["unauthorized"])
            except Exception:
                if open_request:
                    connection.send_error(message_id, "cost_recovery_blocked", copy["blocked"])
            finally:
                finish()

        connection.subscriptions[message_id] = disconnected
        job = recover()
        try:
            task = hass.async_create_background_task(job, "Flux legacy recovery request")
        except Exception:
            job.close()
            finish()
            connection.send_error(message_id, "cost_recovery_blocked", copy["blocked"])
            return
        task.add_done_callback(lambda finished: finish() if finished.cancelled() else None)

    websocket_api.async_register_command(hass, command)
    hass.data[key] = True


def _register_cost_recovery(hass):
    domain = "flux_energy_manager"
    entities = hass.data.setdefault("flux_cost_recovery_entities", {})
    if not hass.services.has_service(domain, COST_RECOVERY_SERVICE):
        async def confirm(call):
            user_id = call.context.user_id
            user = await hass.auth.async_get_user(user_id) if user_id else None
            if user is None or not user.is_active or not user.is_admin:
                raise HomeAssistantError("Cost recovery requires an authenticated administrator.")
            if call.data["confirmation"] == "start_without_cost_history":
                raise HomeAssistantError(
                    f"Use the authenticated WebSocket command {LEGACY_COST_RECOVERY_COMMAND} for legacy cost recovery.",
                    translation_domain=domain,
                    translation_key="legacy_cost_recovery_websocket_required",
                )
            costs = entities.get(call.data["entry_id"])
            if costs is None:
                raise HomeAssistantError("Flux cost sensor is not loaded for that config entry.")

            async def confirm_admin():
                current = await hass.auth.async_get_user(user_id)
                if current is None or not current.is_active or not current.is_admin:
                    raise HomeAssistantError("Cost recovery requires an authenticated administrator.")

            await costs.async_confirm_managed_baseline(confirm_admin)

        hass.services.async_register(domain, COST_RECOVERY_SERVICE, confirm, schema=vol.Schema({
            vol.Required("entry_id"): vol.All(str, vol.Length(min=1)),
            vol.Required("confirmation"): vol.In(("start_without_cost_history", "preserve_cost_history")),
        }))
    _register_legacy_cost_recovery(hass, entities)
    return entities


async def async_setup_entry(hass, entry, async_add_entities):
    from homeassistant.helpers import entity_registry as er

    profiles = entry.options.get("devices", [])
    registry = er.async_get(hass)
    prefix = entry.entry_id + "_device_"
    keep = {prefix + item["id"] for item in profiles}

    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        if (entity.platform == "flux_energy_manager" and entity.entity_id.startswith("sensor.")
                and entity.unique_id.startswith(prefix) and entity.unique_id not in keep):
            registry.async_remove(entity.entity_id)

    extra = []
    if entry.options.get("precision_display") and entry.options.get("interface_mode", "expert") == "expert":
        extra = [FluxQuarterMetric(entry, "export"), FluxQuarterMetric(entry, "last_completed")]
    cost_existed = registry.async_get_entity_id("sensor", "flux_energy_manager", entry.entry_id + "_energy_costs") is not None
    costs = FluxEnergyCosts(entry, cost_existed, _register_cost_recovery(hass))
    schedule = FluxSchedule(entry)
    prune_mqtt_recovery(hass, entry.entry_id, schedule.profiles)
    schedules = [schedule, *(FluxSchedule(entry, item) for item in profiles)]
    coordinator = PlanningCoordinator(hass, entry, schedule, dt_util.utcnow)
    hass.data.setdefault(PLANNING_KEY, {})[entry.entry_id] = coordinator
    schedule.hass = hass
    schedule._planning_views = schedules
    for view in schedules:
        view.coordinator = coordinator
    cycle_profiles = [p for p in profiles if p.get("device_type") in CYCLE_DEVICE_TYPES]
    first_washer = next((p for p in cycle_profiles if p.get("device_type") == "washer"), None)
    for cycle_profile in cycle_profiles:
        unit = FluxWasherCycle(entry, hass=hass, profile=cycle_profile,
                               legacy=cycle_profile is first_washer)
        unit_id = registry.async_get_entity_id("sensor", "flux_energy_manager", unit.unique_id)
        if unit_id is not None:
            registered = registry.async_get(unit_id)
            unit_id = unit_id if registered is not None and registered.config_entry_id == entry.entry_id else None
        if unit.power_entity or unit_id:
            extra.append(unit)
    async_add_entities(
        [FluxDiagnostic(entry), FluxQuarterMetric(entry, "energy"), FluxQuarterMetric(entry, "average"), FluxQuarterMetric(entry, "projection"), FluxQuarterMetric(entry, "remaining"), FluxMonthlyPeak(entry), FluxMonthlyMetric(entry, 'previous'), FluxMonthlyMetric(entry, 'next'), FluxEnergyForecast(entry), FluxTariff(entry), costs]
        + extra,
        True,
    )
    async_add_entities(schedules)


class FluxDiagnostic(SensorEntity):
    _attr_name = "Flux Data Quality"
    _attr_icon = "mdi:shield-check"

    def __init__(self, entry):
        self.entry = entry
        self.mapping = entry.data
        self._flux_options = entry.options
        self._attr_unique_id = entry.entry_id + "_data_quality"
        if type(self) is FluxDiagnostic:
            self._attr_translation_key = "data_quality"
        self._attr_native_value = "initializing"
        self._attr_extra_state_attributes = {}

    def _snapshot(self):
        now = dt_util.utcnow()
        return now, quarter_snapshot(self.hass, self.entry, now)

    async def async_update(self):
        _, result = self._snapshot()
        self._attr_native_value = result["status"]
        attrs = dict(result)
        if result["status"] == "valid":
            baseline = plan(**plan_inputs(result), devices=[])
            if baseline.get("status") == "scenario":
                attrs["baseline_quarter_kw"] = baseline["quarter_kw"]
                attrs["baseline_reserve_kw"] = baseline["reserve_kw"]
                attrs["baseline_current_reserve_kw"] = baseline["current_reserve_kw"]
            else:
                attrs["baseline_status"] = baseline.get("status", "invalid_data")
        if self.entry.options.get("precision_display"):
            precision, reason = display_quarter(self.hass, self.entry)
            attrs["precision"] = precision if precision is not None else {"status": reason}
        self._attr_extra_state_attributes = attrs


class FluxQuarterMetric(SensorEntity):
    """Own Flux quarter-hour metrics; no external quarter-watch sensors."""

    _CONFIG = {
        "energy": ("Flux Viertelstunde Netzbezug", "kWh", "mdi:transmission-tower"),
        "average": ("Flux Viertelstunde Durchschnittsleistung", "kW", "mdi:chart-line"),
        "projection": ("Flux Viertelstunde Prognose", "kW", "mdi:chart-timeline-variant"),
        "remaining": ("Flux Viertelstunde Restbudget", "kWh", "mdi:gauge"),
        "export": (None, "kWh", "mdi:transmission-tower-export"),
        "last_completed": (None, "kWh", "mdi:history"),
    }

    def __init__(self, entry, metric):
        self.entry = entry
        self.metric = metric
        name, unit, icon = self._CONFIG[metric]
        if name is None:
            self._attr_translation_key = "precision_" + metric
        else:
            self._attr_name = name
        self._attr_device_class = SensorDeviceClass.ENERGY if unit == "kWh" else SensorDeviceClass.POWER
        self._attr_native_unit_of_measurement = unit
        self._attr_icon = icon
        self._attr_unique_id = entry.entry_id + "_quarter_" + metric
        self._attr_available = False
        self._attr_extra_state_attributes = {"source": "flux_internal", "control": "read_only"}

    async def async_update(self):
        precision_reason = None
        if self.entry.options.get("precision_display"):
            display, precision_reason = display_quarter(self.hass, self.entry)
            if display is not None or self.metric in ("export", "last_completed"):
                value = display.get(self.metric) if display is not None else None
                self._attr_native_value = round(value, 4) if value is not None else None
                self._attr_available = value is not None
                self._attr_extra_state_attributes = display or {
                    "source": "flux_precision", "precision_status": precision_reason,
                }
                return
        now = dt_util.utcnow()
        data = quarter_snapshot(self.hass, self.entry, now)
        if data.get("status") != "valid":
            self._attr_available = False
            self._attr_native_value = None
            self._attr_extra_state_attributes = {
                "source": "flux_internal",
                "control": "read_only",
                "reason": data.get("reason", "invalid_data"),
            }
            if precision_reason:
                self._attr_extra_state_attributes["precision_status"] = precision_reason
                if self.entry.options.get("precision_planning"):
                    self._attr_extra_state_attributes.update(budget_quality="unknown", safe_allowed_kw=None)
            return

        used = data["used_kwh"]
        remaining = data["remaining_s"]
        elapsed = 900 - remaining
        limit = data["limit_kw"]
        # Project the quarter's mean power assuming current grid import
        # continues for the remaining seconds. This is an estimate, not
        # a guaranteed grid peak or a supplier billing value.
        current_import_kw = max(0.0, data["grid_w"]) / 1000
        projected_kwh = used + current_import_kw * remaining / 3600
        values = {
            "energy": used,
            "average": used * 3600 / elapsed if elapsed > 0 else None,
            "projection": projected_kwh * 4,
            "remaining": max(0.0, limit / 4 - used),
        }
        fallback_budget = None
        if precision_reason and self.entry.options.get("precision_planning"):
            try:
                fallback_budget = grid_budget(
                    limit, remaining, used, None,
                    reserve_w=self.entry.options.get("optimization_reserve_w", 200),
                    margin_kwh=PLANNING_MARGIN_KWH, reservation_status=reservation_state(self.hass, now),
                ).attributes()
            except (ValueError, TypeError, OverflowError):
                fallback_budget = {"budget_quality": "unknown", "remaining": None, "safe_allowed_kw": None}
            values["remaining"] = fallback_budget["remaining"]
        value = values[self.metric]
        self._attr_native_value = round(value, 4) if value is not None else None
        self._attr_available = value is not None
        self._attr_extra_state_attributes = {
            "source": "flux_internal",
            "control": "read_only",
            "quarter_start": data["quarter_start"],
            "quarter_end": data["quarter_end"],
            "quarter_estimated": True,
            "measurement_method": data["quarter_measurement"],
            "limit_kw": limit,
            "used_kwh": round(used, 5),
            "elapsed_seconds": elapsed,
            "remaining_seconds": remaining,
            "projection_assumption": "current_grid_import_continues",
        }
        if precision_reason:
            self._attr_extra_state_attributes["precision_status"] = precision_reason
        if fallback_budget is not None:
            self._attr_extra_state_attributes.update(fallback_budget)


class FluxMonthlyPeak(SensorEntity):
    """Current-month peak from the same persistent Flux quarter history."""
    _attr_name = "Flux Monatsspitze"
    _attr_icon = "mdi:chart-areaspline"
    _attr_native_unit_of_measurement = "kW"
    _attr_device_class = SensorDeviceClass.POWER

    def __init__(self, entry):
        self.entry = entry
        self._attr_unique_id = entry.entry_id + "_monthly_peak"
        self._attr_available = False

    async def async_update(self):
        result = (await _flux_monthly_history(self.hass, self.entry))["current"]
        precision, reason = await _precision_month(self.hass, self.entry, "current")
        if precision is not None:
            value = precision.get("peak_kw")
            self._attr_available = value is not None
            self._attr_native_value = round(value, 4) if value is not None else None
            self._attr_extra_state_attributes = {"source": "flux_precision", "control": "read_only", **precision}
            return
        self._attr_available = result is not None
        self._attr_native_value = round(result["peak_kw"], 4) if result else None
        self._attr_extra_state_attributes = {
            "source": "flux_internal", "control": "read_only",
            "peak_at": result.get("peak_at") if result else None,
            "history_available": result is not None,
            "estimated": True, "billing_authoritative": False,
        }
        if reason:
            self._attr_extra_state_attributes["precision_status"] = reason


async def _precision_month(hass, entry, metric):
    if entry.options.get("precision_display"):
        return await async_monthly_display(hass, entry, metric)
    return None, None


async def _flux_monthly_history(hass, entry):
    """One persistent history, shared by all three monthly sensors."""
    key = "flux_month_history_" + entry.entry_id
    history_runtime = hass.data.get(RUNTIME_KEY)
    state = hass.data.get(key)
    if state is None:
        state = {"lock": Lock(), "loaded": False, "history": empty_history(), "revision": 0,
                 "store": (
                     HistoryStore(history_runtime, hass, entry, "month")
                     if history_runtime is not None else Store(hass, 1, key)
                 )}
        hass.data[key] = state
    async with state["lock"]:
        if history_runtime is not None:
            try:
                await state["store"].async_verify_binding()
            except CatalogError:
                state.pop("planning_metrics", None)
                if state.pop("metrics_context", None) is not None:
                    publish_planning_evidence(hass, entry_ids=(entry.entry_id,))
                raise
        if not state["loaded"]:
            try:
                saved = await state["store"].async_load()
                legacy = None
                if history_runtime is None:
                    legacy = await Store(hass, 1, "flux_monthly_peak_" + entry.entry_id).async_load()
            except (HomeAssistantError, OSError, ValueError, TypeError):
                return month_metrics(empty_history(), dt_util.now().strftime("%Y-%m"), hass.config.time_zone)
            if isinstance(saved, dict) and isinstance(saved.get("quarters"), dict) and isinstance(saved.get("months"), dict):
                state["history"] = saved
            elif saved is not None:
                return month_metrics(empty_history(), dt_util.now().strftime("%Y-%m"), hass.config.time_zone)
            # Reconcile the original peak store once per load, even if history exists.
            # Keep the old file intact so a rollback can still read it.
            if isinstance(legacy, dict):
                legacy_month = legacy.get("month")
                legacy_peak = legacy.get("peak_kw")
                try:
                    valid_month = (
                        isinstance(legacy_month, str)
                        and len(legacy_month) == 7
                        and datetime.strptime(legacy_month, "%Y-%m").strftime("%Y-%m") == legacy_month
                    )
                    valid_peak = (
                        legacy_peak is not None
                        and isfinite(float(legacy_peak))
                        and float(legacy_peak) >= 0
                    )
                except (ValueError, TypeError, OverflowError):
                    valid_month = valid_peak = False
                existing = state["history"]["months"].get(legacy_month) if valid_month else None
                try:
                    existing_peak = (
                        float(existing["peak_kw"]) if isinstance(existing, dict)
                        else float("-inf")
                    )
                    if not isfinite(existing_peak) or existing_peak < 0:
                        existing_peak = float("-inf")
                except (KeyError, TypeError, ValueError, OverflowError):
                    existing_peak = float("-inf")
                if valid_month and valid_peak and float(legacy_peak) > existing_peak:
                    state["history"]["months"][legacy_month] = {
                        "peak_kw": round(float(legacy_peak), 6),
                        "peak_at": legacy.get("peak_at"),
                    }
                    await state["store"].async_save(state["history"])
            state["loaded"] = True
        now = dt_util.utcnow()
        timezone_name = hass.config.time_zone
        quarter_snapshot(hass, entry, now)
        completed = hass.data.get("flux_completed_quarter_" + entry.entry_id)
        if completed is not None and history_runtime is not None:
            def updated_history():
                candidate = deepcopy(state["history"])
                if record_quarter(candidate, completed, timezone_name):
                    prune(candidate, dt_util.as_local(now).strftime("%Y-%m"), timezone_name)
                    return candidate

            try:
                candidate = await hass.async_add_executor_job(updated_history)
            except (KeyError, ValueError, TypeError, OverflowError):
                candidate = None
            if candidate is not None:
                await state["store"].async_save(candidate)
                state["history"] = candidate
                state["revision"] += 1
                state.pop("planning_metrics", None)
                state.pop("metrics_context", None)
                publish_planning_evidence(hass, entry_ids=(entry.entry_id,))
        elif completed is not None:
            try:
                changed = record_quarter(state["history"], completed, timezone_name)
            except (KeyError, ValueError, TypeError, OverflowError):
                changed = False
            if changed:
                state["revision"] += 1
                state.pop("planning_metrics", None)
                state.pop("metrics_context", None)
                publish_planning_evidence(hass, entry_ids=(entry.entry_id,))
                prune(state["history"], dt_util.as_local(now).strftime("%Y-%m"), timezone_name)
                await state["store"].async_save(state["history"])
    while True:
        async with state["lock"]:
            month = dt_util.as_local(dt_util.utcnow()).strftime("%Y-%m")
            context = (state["revision"], month, hass.config.time_zone, dict(entry.options))
            if state.get("metrics_context") == context:
                return state["planning_metrics"][1]
            state.pop("planning_metrics", None)
            state.pop("metrics_context", None)
            pending = state.get("metrics_pending")
            if pending is None:
                history = state["history"]
                # Quarter values are scalars and summary records are replaced, never edited in place.
                snapshot = {"quarters": dict(history["quarters"]), "months": dict(history["months"])}
                task = ensure_future(hass.async_add_executor_job(month_metrics, snapshot, month, context[2]))
                pending = state["metrics_pending"] = (context, task)
        job_context, task = pending
        try:
            metrics = await shield(task)
        finally:
            if task.done() and state.get("metrics_pending") is pending:
                # No suspension occurs between clearing the slot and checking the context.
                state.pop("metrics_pending")
        if (state["revision"], dt_util.as_local(dt_util.utcnow()).strftime("%Y-%m"), hass.config.time_zone,
                dict(entry.options)) == job_context:
            state["metrics_context"] = job_context
            state["planning_metrics"] = (job_context[1], metrics)
            publish_planning_evidence(hass, entry_ids=(entry.entry_id,))
            return metrics


class FluxMonthlyMetric(SensorEntity):
    """Previous month's peak or heuristic next-month peak forecast."""
    _attr_native_unit_of_measurement = "kW"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_icon = "mdi:calendar-month"

    def __init__(self, entry, metric):
        self.entry = entry
        self.metric = metric
        self._attr_name = ("Flux Monatsspitze letzter Monat" if metric == "previous"
                           else "Flux Monatsspitze nächster Monat Prognose")
        self._attr_unique_id = entry.entry_id + "_monthly_" + metric
        self._attr_available = False

    async def async_update(self):
        result = (await _flux_monthly_history(self.hass, self.entry))[self.metric]
        precision, reason = await _precision_month(self.hass, self.entry, self.metric)
        if precision is not None:
            value = precision.get("peak_kw")
            self._attr_available = value is not None
            self._attr_native_value = round(value, 4) if value is not None else None
            self._attr_extra_state_attributes = {"source": "flux_precision", "control": "read_only", **precision}
            return
        if self.metric == "next":
            valid = result.get("status") in ("provisional", "estimated")
            self._attr_native_value = result.get("peak_kw") if valid else None
            self._attr_available = valid
            self._attr_extra_state_attributes = {
                **result, "source": "flux_internal",
                "control": "read_only", "billing_authoritative": False,
            }
        else:
            self._attr_available = result is not None
            self._attr_native_value = round(result["peak_kw"], 4) if result else None
            self._attr_extra_state_attributes = {
                "source": "flux_internal", "control": "read_only",
                "peak_at": result.get("peak_at") if result else None,
                "history_available": result is not None,
                "estimated": True, "billing_authoritative": False,
            }
        if reason:
            self._attr_extra_state_attributes["precision_status"] = reason


def _invalid_display(result, _cancel):
    return result, None


def _calculate_display(prepared, profiles, forecast, settings, live, battery, strategy, logical_devices, cancel):
    result = optimize_prepared(prepared, cancelled=cancel.is_set, logical_devices=logical_devices)
    estimates = None
    if forecast and live is not None and all(isfinite(value) for value in live):
        estimates = compare_windows(
            prepared.local_time, profiles, result["devices"], forecast, settings, *live, battery, strategy,
        )
    return result, estimates


class FluxSchedule(FluxDiagnostic):
    _attr_icon = "mdi:calendar-clock"

    def __init__(self, entry, profile=None):
        super().__init__(entry)
        self.profiles = entry.options.get("devices", [])
        self._flux_options = entry.options
        self.profile = profile
        self._device_outages = {}
        self.coordinator = None
        self._attr_name = (
            "Flux Schedule"
            if profile is None
            else "Flux " + profile["name"] + " Start Scenario"
        )
        self._attr_unique_id = entry.entry_id + (
            "_schedule" if profile is None else "_device_" + profile["id"]
        )

    @property
    def should_poll(self):
        return self.coordinator is None

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        if self.coordinator is not None:
            self.async_on_remove(self.coordinator.subscribe(self._publish_plan))

    def _shared_view(self):
        current = self.coordinator.current()
        if current is None:
            return "initializing", {"control": "read_only"}
        if current.views is None:
            state = None if current.status == "history_authority_unavailable" else "invalid_data"
            attrs = {"status": current.status, "reason": current.status, "control": "read_only"}
        else:
            state, attrs = current.views[self._attr_unique_id]
        return state, {
            **deepcopy(attrs),
            "planning_revision": current.revision,
            "calculated_at": current.calculated_at.isoformat(),
            "valid_until": current.valid_until.isoformat() if current.valid_until is not None else None,
        }

    @property
    def native_value(self):
        return self._shared_view()[0] if self.coordinator is not None else self._attr_native_value

    @property
    def extra_state_attributes(self):
        return self._shared_view()[1] if self.coordinator is not None else self._attr_extra_state_attributes

    def _publish_plan(self):
        self.async_write_ha_state()

    def _watch_plan(self, invalidate):
        from homeassistant.config_entries import SIGNAL_CONFIG_ENTRY_CHANGED
        from homeassistant.const import EVENT_CORE_CONFIG_UPDATE
        from homeassistant.core import callback
        from homeassistant.helpers.dispatcher import async_dispatcher_connect
        from homeassistant.helpers.event import async_track_state_change_event, async_track_state_report_event

        entities = set(self._plan_measurement_sources()) | {
            entity for profile in self.profiles for role in DEVICE_CHANNEL_DOMAINS
            if (entity := profile.get("connection", profile).get(role))
        }
        entities.update(profile["temperature_sensor"] for profile in self.profiles if profile.get("temperature_sensor"))
        if self._flux_options.get("boiler_mode_entity"):
            entities.add(self._flux_options["boiler_mode_entity"])
        precision_enabled = self._flux_options.get("precision_planning")
        previous = self._plan_evidence(dt_util.utcnow())
        active = True

        def recheck(*, binding_changed=False, reported=None):
            nonlocal previous
            if not active:
                return
            now = dt_util.utcnow()
            current = self._plan_evidence(now)
            changed = current != previous
            if reported is not None and not changed:
                entity, state = reported
                if state is not self.hass.states.get(entity):
                    changed = self._plan_evidence(
                        now, states_get=lambda key: state if key == entity else self.hass.states.get(key)
                    ) != previous
            previous = current
            if binding_changed or changed or self.coordinator.inputs_changed(now):
                invalidate()

        @callback
        def changed(event):
            if not active:
                return
            entity, state = event.data["entity_id"], event.data.get("new_state")
            now = dt_util.utcnow()
            reported_at = getattr(event, "time_fired", now)
            relevant = self._observe_plan_sources(
                entity, state, now, reported_at, old_state=event.data.get("old_state"),
                report_time=event.data.get("last_reported", reported_at),
            )
            recheck(reported=(entity, state) if relevant else None)

        @callback
        def registry_changed(event):
            if not active:
                return
            data = event.data
            changes = data.get("changes")
            cosmetic = {"name", "original_name", "original_name_unprefixed", "icon", "original_icon",
                        "aliases", "labels", "hidden_by", "area_id", "categories"}
            if (data.get("action") == "update" and not data.get("old_entity_id")
                    and isinstance(changes, dict) and changes and changes.keys() <= cosmetic):
                return
            precision_entities, _ = precision_dependencies(self.hass, self.entry) if precision_enabled else ((), None)
            references = {data.get("entity_id"), data.get("old_entity_id")} - {None}
            now = dt_util.utcnow()
            for entity in references & entities:
                self._observe_plan_sources(entity, self.hass.states.get(entity), now,
                                           getattr(event, "time_fired", now), registry_event=data)
            recheck(binding_changed=bool(references & entities or references.intersection(precision_entities)))

        @callback
        def precision_device_changed(event):
            _, device_id = precision_dependencies(self.hass, self.entry)
            if device_id is not None and device_id == event.data.get("device_id"):
                recheck()

        @callback
        def config_entry_changed(change, entry):
            if entry.domain == self.entry.domain:
                recheck(binding_changed=entry.entry_id == self.entry.entry_id and change != "updated")

        @callback
        def core_config_changed(_):
            recheck()

        @callback
        def planning_evidence_changed(event):
            if self.entry.entry_id in event.data.get("entry_ids", ()) or (
                precision_enabled and event.data.get("reservation")
            ):
                recheck()

        handles = [
            self.hass.bus.async_listen("entity_registry_updated", registry_changed),
            self.hass.bus.async_listen(EVENT_CORE_CONFIG_UPDATE, core_config_changed),
            self.hass.bus.async_listen(PLANNING_EVIDENCE_CHANGED, planning_evidence_changed),
            async_dispatcher_connect(self.hass, SIGNAL_CONFIG_ENTRY_CHANGED, config_entry_changed),
        ]
        if precision_enabled:
            handles.append(self.hass.bus.async_listen("device_registry_updated", precision_device_changed))
        if entities:
            handles.append(async_track_state_change_event(self.hass, list(entities), changed))
            handles.append(async_track_state_report_event(self.hass, list(entities), changed))

        def unsubscribe():
            nonlocal active
            active = False
            for handle in handles:
                handle()

        return unsubscribe

    def _observe_plan_sources(self, entity, state, now, reported_at, *, old_state=None,
                              registry_event=None, report_time=None):
        """Record observed discontinuities in the existing measurement owners."""
        def reported(key):
            return state if key == entity else self.hass.states.get(key)

        import_id = import_meter_entity(self.entry)
        relevant = True
        if entity in (grid_power_entity(self.entry), import_id):
            relevant = observe_quarter_source(self.hass, self.entry, entity, old_state, state,
                                              now if registry_event is not None else reported_at)
        registry_get = entity_registry.async_get(self.hass).async_get
        for profile in self.profiles:
            connection = profile.get("connection")
            if connection is not None and any(connection.get(role) == entity for role in DEVICE_CHANNEL_DOMAINS):
                recovery = mqtt_recovery(self.hass, self.entry.entry_id, profile, registry_get, observe=True)
                if recovery is None:
                    continue
                checked_at = now if registry_event is not None else reported_at
                recovery.read(connection, reported, registry_get, now, observe=True,
                              event=(entity, old_state, reported_at, checked_at), report_time=report_time,
                              registry_event=registry_event)
        return relevant

    def _plan_measurement_sources(self):
        options = self._flux_options
        sources = {
            grid_power_entity(self.entry): ("W", "grid"),
            import_meter_entity(self.entry): ("kWh", "import"),
        }
        for enabled, inputs in (
            ("pv_enabled", (("pv_power_entity", "W"), ("house_power_entity", "W"))),
            ("battery_enabled", (("battery_power_entity", "W"), ("battery_soc_entity", "%"))),
        ):
            if options.get(enabled):
                for option, unit in inputs:
                    if entity := options.get(option):
                        sources.setdefault(entity, (unit, option))
        return {entity: spec for entity, spec in sources.items() if entity}

    def _plan_evidence(self, now, device_inputs=None, blocked=None, *, states_get=None):
        """Read the validity facts shared by the event path and publication fence."""
        read_state = self.hass.states.get if states_get is None else states_get
        if device_inputs is None:
            diagnostics = {}
            activities, _, modes = self._device_activities(
                now, diagnostics, display=True, observe=False, states_get=states_get,
            )
        else:
            activities, diagnostics, modes = device_inputs
        if blocked is None:
            blocked = self._blocked_plan_profiles()
        source_quality = {}
        for entity, (unit, role) in self._plan_measurement_sources().items():
            state = read_state(entity)
            try:
                value = float(state.state) if state is not None and state.attributes.get("unit_of_measurement") == unit else None
                valid = value is not None and isfinite(value)
                if valid and role == "import":
                    valid = value >= 0
                if valid and role == "battery_soc_entity":
                    valid = 0 <= value <= 100 and value >= self._flux_options.get("battery_reserve_pct", 50)
            except (ValueError, TypeError, OverflowError):
                valid = False
            if valid and role not in ("grid", "import"):
                valid = self._legacy_measurement(entity, now, power=unit == "W", states_get=states_get) is not None
            source_quality[entity] = valid
        temperature_demand = {}
        for profile in self.profiles:
            if (entity := profile.get("temperature_sensor")) and profile.get("target_temperature") is not None:
                _, temperature_demand[profile["id"]] = self._plan_temperature(profile, read_state(entity))

        data = self.hass.data
        history = data.get("flux_month_history_" + self.entry.entry_id, {})
        forecast = data.get("flux_energy_forecast_" + self.entry.entry_id, {})
        forecast_revision = (forecast.get("config_id"), forecast.get("last_success")) if (
            self._flux_options.get("pv_enabled") and self._flux_options.get("forecast_enabled")
        ) else None
        precision_owner = reservation = None
        if self._flux_options.get("precision_planning"):
            context = precision_context(self.hass, self.entry, now)
            if context is not None:
                owner, checkpoint, view = context
                precision_owner = (owner, getattr(checkpoint, "authority_generation", 0),
                                   frozenset(view.stale_channels) & {"import", "power"})
            reservation = reservation_state(self.hass, now) == "blocked"
        runtime = data.get(RUNTIME_KEY)
        try:
            history_authority = (runtime, runtime.lease(self.entry.entry_id)) if runtime is not None else None
        except CatalogError:
            history_authority = (runtime, None)
        return {
            "time_zone": self.hass.config.time_zone, "entry_data": self.entry.data, "options": self.entry.options,
            "blocked": blocked, "activities": activities, "modes": modes,
            "device_quality": {key: value["quality"] for key, value in diagnostics.items()},
            "source_quality": source_quality, "history": (history.get("metrics_context"), history.get("revision")),
            "history_authority": history_authority, "forecast": forecast_revision,
            "precision_owner": precision_owner, "reservation_blocked": reservation, "temperature_demand": temperature_demand,
        }

    @staticmethod
    def _plan_temperature(profile, state):
        try:
            temperature = float(state.state)
            if isfinite(temperature) and state.attributes.get("unit_of_measurement") in ("°C", "C"):
                target = float(profile["target_temperature"])
                demand = "needed" if temperature < target - 2 else "target_reached" if temperature >= target else "near_target"
                return temperature, demand
        except (ValueError, TypeError, AttributeError):
            pass
        return None, "unknown"

    async def _history_allows_display(self):
        if (runtime := self.hass.data.get(RUNTIME_KEY)) is not None:
            try:
                alias = self.entry.entry_id
                await runtime.read(alias, runtime.lease(alias))
            except CatalogError:
                return False
        return True

    def _blocked_plan_profiles(self):
        conflicts = registry_conflicts(
            self.hass.config_entries.async_entries("flux_energy_manager"),
            entity_registry.async_get(self.hass).async_get,
        )
        local = {profile_id for entry_id, profile_id in conflicts if entry_id == self.entry.entry_id}
        return {profile["id"] for profile in self.profiles} if "" in local else local

    async def _capture_display(self):
        if not await self._history_allows_display():
            return None
        capture = self._capture_plan(display=True)
        now, data, activities, measurements, modes, diagnostics, params = capture
        logical = confirmed_profiles(self.entry.entry_id, self._flux_options)

        blocked = self._blocked_plan_profiles()
        validity = self._plan_evidence(now, (activities, diagnostics, modes), blocked)
        logical = {profile_id: identity for profile_id, identity in logical.items() if profile_id not in blocked}
        activities = {**activities, **{profile_id: "unknown" for profile_id in blocked}}
        group_activity = {}
        rank = {"running": 3, "unknown": 2, "unverified": 1, "idle": 0}
        for profile_id, logical_id in logical.items():
            value = activities.get(profile_id, "unverified")
            previous = group_activity.get(logical_id, "idle")
            group_activity[logical_id] = value if rank[value] > rank[previous] else previous
        activities = {**activities, **{profile_id: group_activity[logical_id] for profile_id, logical_id in logical.items()}}
        capture = now, data, activities, measurements, modes, diagnostics, params
        prepared = None
        try:
            prepared = prepare_planning(data, self.profiles, activities, **params)
        except ValueError as exc:
            reason = exc.args[0]

        deadline = prepared.expires_at if prepared is not None else None
        if deadline is not None:
            start_price = (prepared.intervals[0].buy_ct, prepared.intervals[0].sell_ct)
            for interval in prepared.intervals[1:]:
                if (interval.buy_ct, interval.sell_ct) != start_price:
                    deadline = min(deadline, prepared.origin + timedelta(seconds=interval.start))
                    break
            month = params["now"]
            next_month = (month.replace(day=28, hour=0, minute=0, second=0, microsecond=0) +
                          timedelta(days=4)).replace(day=1)
            deadline = min(deadline, next_month.astimezone(timezone.utc))
            legacy_sources = set()
            for option in ("pv_power_entity", "house_power_entity", "battery_power_entity", "battery_soc_entity"):
                if self._flux_options.get(option):
                    legacy_sources.add(self._flux_options[option])
            for profile in self.profiles:
                if "connection" not in profile:
                    legacy_sources.update(profile[key] for key in ("power_sensor", "status_sensor") if profile.get(key))
            for entity_id in legacy_sources:
                state = self.hass.states.get(entity_id)
                if state is None:
                    continue
                reported = getattr(state, "last_reported", getattr(state, "last_updated", None))
                if not isinstance(reported, datetime) or reported.utcoffset() is None:
                    continue
                if isinstance(sample := state.attributes.get("device_sample"), dict):
                    try:
                        produced = datetime.fromisoformat(sample.get("timestamp"))
                        if produced.utcoffset() is not None:
                            reported = min(reported, produced)
                    except (TypeError, ValueError):
                        pass
                end = reported + timedelta(seconds=120)
                if now < end:
                    deadline = min(deadline, end)
            for profile in self.profiles:
                maximum_age = profile.get("connection", {}).get("max_age_s", 120)
                for channel in diagnostics.get(profile["id"], {}).get("channels", {}).values():
                    timestamp = channel.get("timestamp") or channel.get("received_at")
                    if timestamp and channel.get("quality") == "valid":
                        deadline = min(deadline, datetime.fromisoformat(timestamp) + timedelta(seconds=maximum_age))
            cache = self.hass.data.get("flux_energy_forecast_" + self.entry.entry_id, {})
            if params["forecast_points"] and cache.get("last_success") is not None:
                seconds = FORECAST_MAX_AGE_SECONDS - (monotonic() - cache["last_success"])
                deadline = min(deadline, now + timedelta(seconds=seconds))

        captured_states = {}
        for view in self._planning_views:
            if view.profile is None:
                continue
            profile = view.profile
            temperature = self.hass.states.get(profile["temperature_sensor"]) if profile.get("temperature_sensor") else None
            status = self._legacy_measurement(profile.get("status_sensor"), now) if profile["id"] not in diagnostics else None
            captured_states[profile["id"]] = (temperature, status)

        if prepared is None:
            invalid = {"status": "invalid_data", "reason": reason, "devices": []}
            calculation = partial(_invalid_display, invalid)
        else:
            calculation = partial(
                _calculate_display, prepared,
                tuple(MappingProxyType({k: p[k] for k in ("id", "watts", "minutes") if k in p}) for p in self.profiles),
                tuple(tuple(point) for point in params["forecast_points"]),
                MappingProxyType(dict(params["settings"])), params["live"],
                MappingProxyType(dict(params["battery"])), params["strategy"], MappingProxyType(logical),
            )

        def project(result):
            plan_result, estimates = result
            backend = self._flux_options.get("planning_backend", "heuristic")
            info = backend_diagnostics(backend, "deployment_not_qualified") if backend == "milp" else backend_diagnostics("heuristic")
            self._render_plan(capture, plan_result, info, economic_estimates=estimates)
            views = {self._attr_unique_id: (self._attr_native_value, self._attr_extra_state_attributes)}
            rows = {row["device"]: row for row in self._attr_extra_state_attributes.get("devices", [])}
            for view in self._planning_views[1:]:
                view._render_plan(capture, plan_result, info, rendered_rows=rows,
                                  captured_state=captured_states[view.profile["id"]])
                views[view._attr_unique_id] = (view._attr_native_value, view._attr_extra_state_attributes)
            return views

        precision = data.get("precision")
        quarter_status = data["status"] if data.get("quarter_source") == "flux_internal" else None
        if precision is not None and (context := precision_context(self.hass, self.entry, now)) is not None:
            checkpoint_deadline = context[1].snapshot.as_of + timedelta(seconds=30)
            deadline = min(deadline, checkpoint_deadline) if deadline is not None else checkpoint_deadline
        if self._flux_options.get("precision_planning") and (
            precision is not None or validity["reservation_blocked"]
        ):
            status = precision.reservations if precision is not None else "blocked"
            if (budget_deadline := reservation_deadline(self.hass, now, status)) is not None:
                deadline = min(deadline, budget_deadline) if deadline is not None else budget_deadline

        def still_current(at):
            return validity == self._plan_evidence(at) and (
                precision is None or precision.reservations == reservation_state(self.hass, at)
            ) and (
                quarter_status is None or quarter_status == quarter_plan_status(self.hass, self.entry, at)
            )

        return now, deadline, calculation, project, still_current

    @staticmethod
    def _is_boiler(profile):
        return profile.get("device_type") == "boiler"

    def _read_profile(self, item, now, *, observe=True, states_get=None):
        device_id = item["id"]
        registry = entity_registry.async_get(self.hass)
        connection = item["connection"]
        read = self.hass.states.get if states_get is None else states_get
        recovery = mqtt_recovery(self.hass, self.entry.entry_id, item, registry.async_get, observe=observe)
        if recovery is not None:
            return recovery.read(connection, read, registry.async_get, now, observe=observe)
        snapshot = device_snapshot(
            connection, read, registry.async_get, now, after=self._device_outages.get(device_id),
        )
        if not observe:
            return snapshot
        channels = snapshot["channels"]
        if snapshot["quality"] == "valid":
            self._device_outages.pop(device_id, None)
        elif snapshot["quality"] == "unavailable" or any(
            value["quality"] in (
                "missing", "unavailable", "stale", "wrong_source",
                "freshness_unverified", "stale_device_sample",
            )
            for value in channels.values()
        ):
            self._device_outages.setdefault(device_id, now)
        return snapshot

    def _legacy_measurement(self, entity_id, now, *, power=False, states_get=None):
        if not entity_id:
            return None
        registry = entity_registry.async_get(self.hass)
        states_get = self.hass.states.get if states_get is None else states_get
        return legacy_state(states_get(entity_id), now, registry.async_get(entity_id), power=power)

    def _device_activities(self, now=None, diagnostics=None, *, display=False, observe=True, states_get=None):
        now = now if now is not None else dt_util.utcnow()
        activities = {}
        measurements = {}
        mode_details = {}

        for item in self.profiles:
            device_id = item["id"]
            device_type = item.get("device_type", "generic")
            if "connection" in item:
                snapshot = self._read_profile(item, now, observe=observe, states_get=states_get)
                if diagnostics is not None:
                    diagnostics[device_id] = snapshot
                channels = snapshot["channels"]
                power = channels.get("power", {}).get("value")
                measurements[device_id] = power if power is not None else "unavailable"
                activity = "unknown"
                if snapshot["quality"] == "valid":
                    status = channels.get("status", {}).get("value")
                    idle_values = item["connection"].get("idle_status_values", [])
                    if idle_values and status not in idle_values:
                        activity = "running"
                    elif not idle_values and status is not None and device_type == "washer":
                        activity = washer_activity(status, power)
                    elif not idle_values and status is not None and device_type == "dryer":
                        activity = dryer_activity(status, power)
                    elif not idle_values and status is not None and device_type == "dishwasher":
                        activity = "running" if device_activity(power) == "running" else dishwasher_activity(status)
                    elif status is not None and not idle_values:
                        # A generic state cannot prove that a low-power device is idle.
                        activity = "running" if device_activity(power) == "running" else "unknown"
                    else:
                        activity = device_activity(power)
                activities[device_id] = activity
                if self._is_boiler(item):
                    mode = channels.get("mode", {}).get("value") if snapshot["quality"] == "valid" else None
                    mode_details[device_id] = {
                        "mode_sensor": item.get("mode_sensor"),
                        **classify_boiler_mode(mode),
                    }
                continue
            power_entity = item.get("power_sensor")
            if not power_entity:
                activity = "unverified"
            else:
                value = self._legacy_measurement(power_entity, now, power=True, states_get=states_get)
                measurements[device_id] = (
                    value if value is not None else "unavailable"
                )
                activity = device_activity(value)

            if (
                device_type == "washer"
                and item.get("status_sensor")
            ):
                status_value = self._legacy_measurement(item["status_sensor"], now, states_get=states_get)
                activity = washer_activity(status_value, measurements.get(device_id))

            if (
                device_type == "dryer"
                and item.get("status_sensor")
            ):
                status_value = self._legacy_measurement(item["status_sensor"], now, states_get=states_get)
                activity = dryer_activity(status_value, measurements.get(device_id))

            if (
                device_type == "dishwasher"
                and item.get("status_sensor")
            ):
                status_value = self._legacy_measurement(item["status_sensor"], now, states_get=states_get)
                if not display or activity != "running":
                    activity = dishwasher_activity(status_value)

            if power_entity and measurements[device_id] == "unavailable":
                activity = "unknown"
            activities[device_id] = activity

            if self._is_boiler(item):
                mode_entity = item.get('mode_sensor') or self._flux_options.get('boiler_mode_entity')
                mode_value = self._legacy_measurement(mode_entity, now, states_get=states_get)
                mode_details[device_id] = {
                    "mode_sensor": mode_entity,
                    **classify_boiler_mode(mode_value),
                }

        return activities, measurements, mode_details

    def _optimization_inputs(self, now, local):
        options = self._flux_options

        def reading(key, unit):
            entity = options.get(key)
            state = self.hass.states.get(entity) if entity else None
            if state is None or state.attributes.get("unit_of_measurement") != unit:
                return float("nan")
            try:
                return float(self._legacy_measurement(entity, now, power=unit == "W"))
            except (TypeError, ValueError, OverflowError):
                return float("nan")

        pv_enabled = options.get("pv_enabled", False)
        live = (reading("pv_power_entity", "W"), reading("house_power_entity", "W")) if pv_enabled else None
        battery = {"status": "disabled"}
        if options.get("battery_enabled"):
            positive_charging = options.get("battery_positive_is_charging")
            if type(positive_charging) is bool:
                power = reading("battery_power_entity", "W")
                battery = battery_budget(
                    reading("battery_soc_entity", "%"), options.get("battery_reserve_pct", 50),
                    options.get("battery_capacity_kwh", 10), power if positive_charging else -power,
                )
            else:
                battery = {"status": "invalid_data", "reason": "battery_sign_unverified"}

        forecast = ()
        if pv_enabled and options.get("forecast_enabled"):
            cache = self.hass.data.get("flux_energy_forecast_" + self.entry.entry_id, {})
            last = cache.get("last_success")
            if (last is not None and cache.get("config_id") == options.get("forecast_config_entry")
                    and 0 <= monotonic() - last <= FORECAST_MAX_AGE_SECONDS):
                forecast = (cache.get("data") or {}).get("points", ())

        month_peaks = {}
        history = self.hass.data.get("flux_month_history_" + self.entry.entry_id, {})
        month, metrics = history.get("planning_metrics", (None, {}))
        context = (history.get("revision"), local.strftime("%Y-%m"), self.hass.config.time_zone, dict(self.entry.options))
        if month is not None and context == history.get("metrics_context"):
            if metrics.get("current"):
                month_peaks[month] = metrics["current"]["peak_kw"]
            upcoming = metrics.get("next", {})
            if upcoming.get("status") in ("provisional", "estimated"):
                month_peaks[upcoming["target_month"]] = upcoming["peak_kw"]
        return live, battery, forecast, month_peaks

    def _capture_plan(self, now=None, *, allow_fallback=True, display=False):
        if self.entry.options.get("precision_planning"):
            now = dt_util.utcnow() if now is None else now
            data = planning_measurement(self.hass, self.entry, now,
                                        lambda: quarter_snapshot(self.hass, self.entry, now),
                                        allow_fallback=allow_fallback)
        elif now is None:
            now, data = self._snapshot()
        else:
            data = quarter_snapshot(self.hass, self.entry, now)
        diagnostics = {}
        activities, measurements, mode_details = self._device_activities(now, diagnostics, display=display)
        local = dt_util.as_local(now)
        live, battery, forecast, month_peaks = self._optimization_inputs(now, local)
        if evidence := data.get("precision"):
            month_peaks = dict(evidence.month_peaks)
        settings = self._flux_options
        horizon = settings.get("planning_horizon_hours", DEFAULT_HORIZON_HOURS)
        strategy = settings.get("optimization_strategy", "balanced")
        params = dict(
            now=local, settings=tariff_settings(settings),
            live=live, battery=battery, forecast_points=forecast, month_peaks=month_peaks,
            horizon_hours=horizon, reserve_w=settings.get("optimization_reserve_w", 200),
            strategy=strategy,
        )
        if settings.get("grid_tariff_enabled"):
            params["grid_tariff_options"] = settings
        return now, data, activities, measurements, mode_details, diagnostics, params

    async def _experimental_plan(self, capture, heuristic):
        now, data, activities, _, _, _, params = capture
        prepared = prepare_planning(data, self.profiles, activities, **params)
        revision = profile_revision(self.profiles, self._flux_options)
        key = "flux_milp_" + self.entry.entry_id
        coordinator = self.hass.data.get(key)
        if coordinator is None:
            coordinator = self.hass.data[key] = MilpCoordinator()

        def refresh():
            fresh = self._capture_plan()
            fresh_now, fresh_data, fresh_activity, _, _, _, fresh_params = fresh
            current_revision = profile_revision(self.entry.options.get("devices", []), self.entry.options)
            # The original time origin is retained only for an unchanged
            # measurement and model. Ages are checked on the original capture
            # and again during preparation of the newly reported measurement.
            try:
                prepare_planning(fresh_data, self.profiles, fresh_activity, **fresh_params)
                current = prepare_planning(
                    {**fresh_data, "remaining_s": data["remaining_s"],
                     "power_age_s": data["power_age_s"], "energy_age_s": data["energy_age_s"]},
                    self.profiles, fresh_activity, **{**fresh_params, "now": params["now"]},
                ) if fresh_data.get("quarter_end") == data.get("quarter_end") else None
            except ValueError:
                current = None
            return current, current_revision, fresh_now

        result, info = await coordinator.compare(prepared, revision, heuristic, refresh)
        if result is not None:
            return capture, result, info
        fresh = self._capture_plan()
        if profile_revision(self.entry.options.get("devices", []), self.entry.options) != revision:
            return fresh, {"status": "invalid_data", "reason": "profiles_changed", "devices": []}, info
        return fresh, optimize(fresh[1], self.profiles, fresh[2], **fresh[-1]), info

    async def async_update(self):
        if self.coordinator is not None:
            if self.coordinator.listeners:
                await self.coordinator.ha.async_request_refresh()
            return
        if not await self._history_allows_display():
            self._attr_native_value = None
            self._attr_extra_state_attributes = {"status": "history_authority_unavailable"}
            return
        capture = self._capture_plan()
        now, data, activities, measurements, mode_details, diagnostics, params = capture
        result = optimize(data, self.profiles, activities, **params)
        backend = self._flux_options.get("planning_backend", "heuristic")
        if backend == "milp":
            if not DEPLOYMENT_QUALIFIED:
                info = backend_diagnostics(backend, "deployment_not_qualified")
            elif result["status"] != "scenario":
                info = backend_diagnostics(backend, "invalid_planning_data")
            elif data.get("precision_fallback") or (
                data.get("precision") is not None and not data["precision"].approval_eligible
            ):
                info = backend_diagnostics(backend, "precision_budget_unverified")
            else:
                capture, result, info = await self._experimental_plan(capture, result)
                now, data, activities, measurements, mode_details, diagnostics, params = capture
        else:
            info = backend_diagnostics("heuristic")
        self._render_plan(capture, result, info)

    def _profile_attributes(self):
        """Project profile metadata without accepting stored calculation results."""
        result_fields = {
            "activity", "device", "status", "reason", "reason_text", "estimated_score", "selection",
            "start", "end", "wait", "delay", "window", "recommendation",
            "earliest_safe", "candidate_count", "data_quality", "data_quality_text", "valid_until",
            "calculated_at", "devices", "device_measurements", "excluded_devices", "economic_estimates",
            "power_sensor_value", "status_sensor_value", "peak_utilization_pct", "grid_import_kwh",
            "pv_use_kwh", "economic_cost_eur", "tariff_revision", "tariff_price_status",
            "forecast_coverage_pct", "quarter_kw", "reserve_kw", "minimum_reserve_kw",
            "current_reserve_kw", "peak_quarter_kw", "battery", "device_activity",
            "monthly_peak_references_kw", "activity_detection", "control", "model", "device_count",
            "mode_name", "electric_ready", "mode_change_required", "heating_demand", "water_temperature_c",
        }
        computed_prefixes = (
            "start_", "end_", "window_", "wait_", "waiting_", "recommend", "planned_", "plan_",
            "planning_", "next_start", "next_end", "estimated_", "precision_", "delay_",
        )
        return {key: value for key, value in self.profile.items()
                if key not in result_fields and not key.startswith(computed_prefixes)}

    def _render_plan(self, capture, result, info, *, rendered_rows=None, captured_state=None, economic_estimates=None):
        now, data, activities, measurements, mode_details, diagnostics, params = capture
        if result["status"] != "scenario":
            info = {**info, "used": None, "quality": "insufficient"}
        language = self.hass.config.language
        selected = [row for row in result.get("devices", ()) if row.get("start_in_s") is not None]
        if self.profile is not None:
            selected = [row for row in selected if row["device"] == self.profile["id"]]

        attrs = {
            "model": "grid_limited_advisory",
            "calculated_at": now.isoformat(),
            "device_count": len(self.profiles),
            "activity_detection": "power_threshold_500w_with_appliance_status",
            "planning_policy": "all_modes_hypothetical",
            "control": "read_only",
            "window_selection": (
                "unavailable" if not selected else
                "earliest_safe" if all(row.get("earliest_safe") for row in selected) else "strategy_ranked"
            ),
            "planning_strategy": params["strategy"],
            "planning_horizon_hours": params["horizon_hours"],
            "monthly_peak_references_kw": params["month_peaks"],
            "battery": params["battery"],
            "planning_backend": info,
            "device_activity": activities,
            "excluded_devices": [
                item["name"]
                for item in self.profiles
                if activities.get(item["id"]) in ("running", "unknown")
            ],
        }
        evidence = data.get("precision")
        if evidence is not None:
            if evidence.reservations == "blocked":
                budget_code = "shared_budget_reserved"
            elif any(delta.channel == "import" for delta in evidence.quarter.open_deltas):
                budget_code = "precision_open_delta"
            elif evidence.budget.upper_kwh is None:
                budget_code = "precision_budget_unverified"
            elif result["status"] != "scenario":
                budget_code = result.get("reason") or "precision_measurement_unavailable"
            else:
                budget_code = "grid_budget_sufficient" if result["current_reserve_kw"] > 0 else "grid_budget_exceeded"
            attrs["precision_planning"] = {
                **evidence.budget.attributes(), "revision": evidence.revision,
                "meter_id": evidence.quarter.meter_id, "measurement_quality": evidence.quarter.imported.quality,
                "month_peak_quality": evidence.month_quality, "observed_until": evidence.quarter.observed_until.isoformat(),
                "approval_eligible": evidence.approval_eligible,
                "reason": budget_code, "reason_text": advice_text(budget_code, language),
            }
        elif data.get("precision_fallback"):
            attrs["precision_planning"] = {"budget_quality": "legacy_informational_fallback",
                                           "approval_eligible": False,
                                           "reason_text": advice_text("heuristic_only", language)}

        if result["status"] != "scenario":
            self._attr_native_value = result["status"]
            attrs["reason"] = result.get("reason") or result["status"]
            attrs["reason_text"] = advice_text(attrs["reason"], language)
            attrs["data_quality"] = "insufficient"
            attrs["data_quality_text"] = advice_text("insufficient", language)
            if self.profile is None:
                attrs["devices"] = [
                    {"device": item["id"], "name": item["name"], "start_in_s": None,
                     "status": "no_slot", "reason": attrs["reason"], "reason_text": attrs["reason_text"],
                     "data_quality": "insufficient", "data_quality_text": attrs["data_quality_text"]}
                    for item in self.profiles
                ]
        else:
            shared = rendered_rows.get(self.profile["id"]) if rendered_rows is not None else None
            rows = [shared] if shared is not None else []
            for planned in result.get("devices", []) if rendered_rows is None else ():
                matching = next(
                    (item for item in self.profiles if item["id"] == planned["device"]),
                    None,
                )
                if matching is None:
                    continue

                seconds = planned.get("start_in_s")
                row = {
                    **planned,
                    "reason_text": advice_text(planned["reason"], language),
                    "data_quality_text": advice_text(planned["data_quality"], language),
                    "name": matching["name"],
                    "activity": activities.get(matching["id"], "unverified"),
                    "start_at": (
                        now + timedelta(seconds=seconds)
                    ).isoformat() if seconds is not None else None,
                }
                if seconds is not None:
                    row["planning_strategy"] = planned["selection"]
                    row["selection"] = "earliest_safe" if planned["earliest_safe"] else "strategy_ranked"
                    if planned["earliest_safe"]:
                        row["estimated_score"] = None
                if matching["id"] in mode_details:
                    details = mode_details[matching["id"]]
                    row.update(
                        {
                            "mode_name": details["mode_name"],
                            "electric_ready": details["electric_ready"],
                            "mode_change_required": details["mode_change_required"],
                        }
                    )
                rows.append(row)

            if self.profile is None:
                estimates = [
                    {**row, "status": "estimated", "battery_policy": "no_future_battery_discharge_assumed"}
                    for row in rows if row["start_in_s"] is not None
                ]
                attrs["planning_economic_estimates"] = {
                    "status": "estimated" if estimates else "unavailable",
                    "strategy": params["strategy"], "devices": estimates, "control": "read_only",
                }
                live = params["live"]
                attrs["economic_estimates"] = {"status": "unavailable", "reason": "forecast_or_live_measurement_missing"}
                if economic_estimates is not None:
                    attrs["economic_estimates"] = economic_estimates
                elif params["forecast_points"] and live is not None and all(isfinite(value) for value in live):
                    attrs["economic_estimates"] = compare_windows(
                        params["now"], self.profiles, result["devices"], params["forecast_points"],
                        params["settings"], *live, params["battery"], params["strategy"],
                    )
                self._attr_native_value = (
                    result.get("status", "scenario") if self.profiles else "no_devices"
                )
                attrs.update(
                    {
                        "devices": rows,
                        "quarter_kw": result.get("quarter_kw", []),
                        "reserve_kw": result.get("reserve_kw", []),
                        "current_reserve_kw": result.get("current_reserve_kw"),
                        "minimum_reserve_kw": result.get("minimum_reserve_kw"),
                        "peak_quarter_kw": result.get("peak_quarter_kw"),
                        "peak_utilization_pct": result.get("peak_utilization_pct"),
                    }
                )
            else:
                device_id = self.profile["id"]
                activity = activities.get(device_id, "unverified")
                row = next(
                    (planned for planned in rows if planned["device"] == device_id),
                    None,
                )
                attrs = {**self._profile_attributes(), **attrs}
                if self._is_boiler(self.profile):
                    temp_entity = self.profile.get("temperature_sensor")
                    temp_state = captured_state[0] if captured_state is not None else (
                        self.hass.states.get(temp_entity) if temp_entity else None
                    )
                    target = self.profile.get("target_temperature")
                    attrs["water_target_c"] = target
                    attrs["heating_demand"] = "unconfigured"
                    if temp_entity and target is not None:
                        temp, attrs["heating_demand"] = self._plan_temperature(self.profile, temp_state)
                        if temp is not None:
                            attrs["water_temperature_c"] = temp
                attrs["activity"] = activity
                if row:
                    attrs.update(row)

                if activity == "running":
                    self._attr_native_value = "already_running"
                elif activity == "unknown":
                    self._attr_native_value = "unknown_activity"
                elif row:
                    self._attr_native_value = row["status"]
                else:
                    self._attr_native_value = "invalid_device"
                    attrs["reason"] = "device_missing_from_plan"

                power_entity = self.profile.get("power_sensor")
                if power_entity:
                    attrs["power_sensor_value"] = measurements.get(
                        device_id, "unavailable"
                    )
                status_entity = self.profile.get("status_sensor")
                if status_entity:
                    if device_id in diagnostics:
                        status = diagnostics[device_id]["channels"].get("status", {})
                        attrs["status_sensor_value"] = status.get("value") or "unavailable"
                    else:
                        status = captured_state[1] if captured_state is not None else self._legacy_measurement(status_entity, now)
                        attrs["status_sensor_value"] = status or "unavailable"

        if self.profile is not None:
            device_id = self.profile["id"]
            if device_id in diagnostics:
                attrs["device_measurements"] = diagnostics[device_id]
            if device_id in mode_details:
                attrs.update(mode_details[device_id])
            if result["status"] != "scenario":
                attrs = {**self._profile_attributes(), **attrs}
                attrs["activity"] = activities.get(device_id, "unverified")
                if self.profile.get("power_sensor"):
                    attrs["power_sensor_value"] = measurements.get(
                        device_id, "unavailable"
                    )

        elif diagnostics:
            attrs["device_measurements"] = diagnostics
        self._attr_extra_state_attributes = attrs


EVENT_PROGRAM_FINISHED = "flux_energy_manager_program_finished"
CYCLE_DEVICE_TYPES = ("washer", "dryer", "dishwasher")
CYCLE_ICONS = {"washer": "mdi:washing-machine", "dryer": "mdi:tumble-dryer", "dishwasher": "mdi:dishwasher"}


class FluxWasherCycle(SensorEntity):
    """Read-only cycle state for one appliance profile, evaluated every 15 seconds."""

    _attr_name = "Flux Waschmaschine Programmstatus"
    _attr_icon = "mdi:washing-machine"

    def __init__(self, entry, *, hass=None, profile=None, legacy=True):
        self.entry = entry
        self.profile = profile
        self.legacy = legacy
        if legacy:
            self._attr_unique_id = entry.entry_id + "_washer_cycle"
            self.power_entity, self._connection = self._select_source(entry, hass)
        else:
            self._attr_unique_id = entry.entry_id + "_cycle_" + profile["id"]
            self._attr_name = "Flux " + str(profile.get("name", "Gerät")) + " Programmstatus"
            self._attr_icon = CYCLE_ICONS.get(profile.get("device_type"), "mdi:power-cycle")
            self.power_entity, self._connection = self._select_profile_source(profile, hass)
        self._attr_native_value = "Aus" if self.power_entity else "unconfigured"
        self._cycle = WasherCycle()
        self._attr_extra_state_attributes = {
            "power_sensor": self.power_entity,
            "control": "read_only",
        }

    @staticmethod
    def _select_profile_source(profile, hass):
        connection = profile.get("connection")
        active = connection if isinstance(connection, dict) else profile
        entity = active.get("power_sensor")
        source = active.get("source", "ha_entity")
        if not isinstance(entity, str) or not entity.startswith("sensor."):
            return None, None
        if hass is not None:
            registry = entity_registry.async_get(hass)
            registered = registry.async_get(entity)
            if not source_matches(registered, source):
                return None, None
            state = hass.states.get(entity)
            if state is not None and not power_metadata_valid(state):
                return None, None
        return entity, connection

    @staticmethod
    def _select_source(entry, hass):
        if hass is not None:
            registry = entity_registry.async_get(hass)

        def suitable(entity_id, source):
            if not isinstance(entity_id, str) or not entity_id.startswith("sensor."):
                return False
            if hass is None:
                return True
            registered = registry.async_get(entity_id)
            if not source_matches(registered, source):
                return False
            state = hass.states.get(entity_id)
            if state is not None and power_metadata_valid(state):
                return True
            return (
                (state is None or state.state in ("unknown", "unavailable", ""))
                and registered is not None and getattr(registered, "original_device_class", None) == "power"
            )

        explicit = entry.options.get("washer_power_entity")
        if suitable(explicit, "ha_entity"):
            return explicit, None
        candidates = []
        washers = [p for p in entry.options.get("devices", []) if p.get("device_type") == "washer"]
        assigned = confirmed_profiles(entry.entry_id, entry.options)
        for profile in washers:
            connection = profile.get("connection")
            active = connection if isinstance(connection, dict) else profile
            entity = active.get("power_sensor")
            if suitable(entity, active.get("source", "ha_entity")):
                candidates.append((assigned.get(profile["id"]), entity, connection))
        if len(washers) == 1 and len(candidates) == 1:
            return candidates[0][1:]
        if candidates and len(candidates) == len(washers):
            identity, entity, connection = candidates[0]
            if identity is not None and all(row == (identity, entity, connection) for row in candidates):
                return entity, connection
        return None, None

    async def async_update(self):
        state = self.hass.states.get(self.power_entity) if self.power_entity else None
        now = dt_util.utcnow()
        registry = entity_registry.async_get(self.hass)
        if self._connection:
            snapshot = device_snapshot(self._connection, self.hass.states.get, registry.async_get, now)
            power = snapshot["channels"].get("power", {}).get("value") if snapshot["quality"] == "valid" else None
        else:
            power = legacy_state(state, now, registry.async_get(self.power_entity), power=True) if self.power_entity else None
        now_s = now.timestamp()
        if not self.power_entity:
            self._attr_native_value = "unconfigured"
            self._attr_extra_state_attributes = {"control": "read_only", "power_sensor": None}
            return
        previous_value = self._attr_native_value
        self._cycle = update_cycle(self._cycle, power, now_s)
        self._attr_native_value = {
            "off": "Aus", "running": "Läuft", "finished": "Fertig"
        }[self._cycle.status]
        if (previous_value == "Läuft" and self._attr_native_value == "Fertig"
                and self.profile is not None and getattr(self, "hass", None) is not None):
            self.hass.bus.async_fire(EVENT_PROGRAM_FINISHED, {
                "entry_id": self.entry.entry_id,
                "profile_id": self.profile.get("id"),
                "name": self.profile.get("name"),
                "device_type": self.profile.get("device_type"),
                "started_at": self._cycle.started_s,
                "finished_at": now_s,
                "power_sensor": self.power_entity,
            })
        self._attr_extra_state_attributes = {
            "power_sensor": self.power_entity,
            "power_w": power if power is not None else "unavailable",
            "start_threshold_w": 10,
            "start_confirm_seconds": 120,
            "finish_below_w": 4,
            "finish_confirm_seconds": 300,
            "minimum_runtime_seconds": 2700,
            "control": "read_only",
        }



class FluxEnergyForecast(SensorEntity):
    """Optional PV and battery diagnostics and shared forecast cache."""

    _attr_name = "Flux Energieprognose"
    _attr_icon = "mdi:solar-power-variant"

    def __init__(self, entry):
        self.entry = entry
        self._attr_unique_id = entry.entry_id + "_energy_forecast"
        self._attr_native_value = "initializing"
        self._attr_extra_state_attributes = {"control": "read_only"}
        self._flux_options = entry.options
        self._cache_key = "flux_energy_forecast_" + entry.entry_id

    def _measurement(self, entity_id, expected_unit, now):
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        if state is None:
            return None
        if state.attributes.get("unit_of_measurement") != expected_unit:
            return None
        value = legacy_state(
            state, now, entity_registry.async_get(self.hass).async_get(entity_id),
            power=expected_unit == "W",
        )
        if value is None:
            return None
        try:
            value = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return value if isfinite(value) else None

    async def _forecast(self, config_id):
        cache = self.hass.data.setdefault(self._cache_key, {
            "lock": Lock(), "last_attempt": None,
            "last_success": None, "data": None,
            "error": None, "config_id": None,
        })
        async with cache["lock"]:
            if cache["config_id"] != config_id:
                cache.update({
                    "last_attempt": None, "last_success": None,
                    "data": None, "error": None,
                    "config_id": config_id,
                })
                publish_planning_evidence(self.hass, entry_ids=(self.entry.entry_id,))
            current = monotonic()
            last_attempt = cache["last_attempt"]
            interval = (
                FORECAST_REFRESH_SECONDS if cache["data"] is not None
                else FORECAST_RETRY_SECONDS
            )
            if last_attempt is None or current - last_attempt >= interval:
                cache["last_attempt"] = current
                try:
                    response = await self.hass.services.async_call(
                        "forecast_solar", "get_forecast",
                        {"config_entry": config_id},
                        blocking=True, return_response=True,
                    )
                    if not isinstance(response, dict):
                        raise ValueError("forecast_response_not_dict")
                    parsed = pv_forecast_snapshot(response.get("watts"))
                    if parsed["status"] != "valid":
                        raise ValueError(parsed.get("reason", "invalid_forecast"))
                    cache["data"] = parsed
                    cache["last_success"] = current
                    cache["updated_at"] = dt_util.utcnow().isoformat()
                    cache["error"] = None
                    publish_planning_evidence(self.hass, entry_ids=(self.entry.entry_id,))
                except Exception as exc:
                    cache["error"] = f"{type(exc).__name__}: {exc}"
            age = (
                current - cache["last_success"]
                if cache["last_success"] is not None else None
            )
            valid = age is not None and age <= FORECAST_MAX_AGE_SECONDS
            return cache, age, valid

    async def async_update(self):
        opts = self._flux_options
        now = dt_util.utcnow()
        pv_enabled = opts.get("pv_enabled", False)
        battery_enabled = opts.get("battery_enabled", False)
        forecast_enabled = pv_enabled and opts.get("forecast_enabled", False)
        pv_entity = opts.get("pv_power_entity") if pv_enabled else None
        house_entity = opts.get("house_power_entity") if pv_enabled else None
        pv_w = self._measurement(pv_entity, "W", now)
        house_w = self._measurement(house_entity, "W", now)

        battery = {"status": "disabled"}
        soc_entity = opts.get("battery_soc_entity") if battery_enabled else None
        power_entity = opts.get("battery_power_entity") if battery_enabled else None
        if battery_enabled:
            soc = self._measurement(soc_entity, "%", now)
            signed_power = self._measurement(power_entity, "W", now)
            if soc is None or signed_power is None:
                battery = {
                    "status": "invalid_data",
                    "reason": "battery_sensor_unavailable",
                }
            else:
                if not opts.get("battery_positive_is_charging", True):
                    signed_power = -signed_power
                battery = battery_budget(
                    soc, opts.get("battery_reserve_pct", 50),
                    opts.get("battery_capacity_kwh", 10), signed_power
                )

        forecast_status = "disabled"
        forecast_age = None
        forecast_error = None
        forecast_updated_at = None
        forecast_data = None
        if forecast_enabled:
            config_id = opts.get("forecast_config_entry")
            if not config_id:
                forecast_status = "unconfigured"
            else:
                cache, forecast_age, valid = await self._forecast(config_id)
                forecast_status = "valid" if valid else "unavailable_or_stale"
                forecast_error = cache.get("error")
                forecast_updated_at = cache.get("updated_at")
                forecast_data = cache["data"] if valid else None

        problems = (
            (pv_enabled and (pv_w is None or house_w is None))
            or (battery_enabled and battery["status"] != "valid")
            or (forecast_enabled and forecast_status != "valid")
        )
        self._attr_native_value = "incomplete_data" if problems else "ready"
        attrs = {
            "control": "read_only",
            "planning_integration": "diagnostics_only",
            "pv_enabled": pv_enabled,
            "pv_power_entity": pv_entity,
            "pv_power_w": pv_w,
            "house_power_entity": house_entity,
            "house_power_w": house_w,
            "battery_enabled": battery_enabled,
            "battery_soc_entity": soc_entity,
            "battery_power_entity": power_entity,
            "battery": battery,
            "forecast_enabled": forecast_enabled,
            "forecast_action": "forecast_solar.get_forecast" if forecast_enabled else None,
            "forecast_status": forecast_status,
            "forecast_age_seconds": round(forecast_age) if forecast_age is not None else None,
            "forecast_updated_at": forecast_updated_at,
            "forecast_error": forecast_error,
        }
        if forecast_data is not None:
            attrs.update({
                "forecast_point_count": forecast_data["point_count"],
                "forecast_first_timestamp": forecast_data["first_timestamp"],
                "forecast_last_timestamp": forecast_data["last_timestamp"],
                "forecast_preview": [
                    {"time": when.isoformat(), "watts": watts}
                    for when, watts in forecast_data["points"][:48]
                ],
            })
        self._attr_extra_state_attributes = attrs


class FluxTariff(SensorEntity):
    """Live configured tariff, no input helpers."""

    _attr_name = "Flux Stromtarif"
    _attr_icon = "mdi:currency-eur"

    def __init__(self, entry):
        self.entry = entry
        self._attr_unique_id = entry.entry_id + "_tariff"
        self._attr_native_value = "initializing"
        self._attr_extra_state_attributes = {}

    async def async_update(self):
        try:
            settings = tariff_settings(self.entry.options)
            local_now = dt_util.as_local(dt_util.utcnow())
            rate = tariff_rate(local_now, settings)
            self._attr_native_value = round(rate["total_ct_kwh"], 4)
            self._attr_native_unit_of_measurement = "ct/kWh"
            self._attr_extra_state_attributes = {
                **rate,
                "monthly_fixed_eur": fixed_monthly(settings, local_now),
                "control": "read_only",
                "network_tariff_type": "level_7_unmetered",
                "export_price_mode": "manual_monthly_update",
                "source": "flux_tariff_options",
            }
            if self.entry.options.get(GRID_TARIFF_ENABLED):
                self._attr_extra_state_attributes["grid_tariff_preview"] = current_attributes(
                    self.entry.options, local_now,
                )
        except (TypeError, ValueError, OverflowError) as exc:
            self._attr_native_value = None
            self._attr_extra_state_attributes = {"reason": str(exc)}


class FluxEnergyCosts(SensorEntity):
    """Estimated energy costs including fixed charges and persistent history."""

    _attr_name = "Flux Stromkosten"
    _attr_icon = "mdi:cash-clock"

    def __init__(self, entry, cost_existed=False, recovery_entities=None):
        self.entry = entry
        self._attr_unique_id = entry.entry_id + "_energy_costs"
        self._attr_native_unit_of_measurement = "EUR"
        self._attr_native_value = None
        self._ledger = new_ledger()
        self._store = None
        self._loaded = False
        self._storage_error = None
        self._cost_existed = cost_existed
        self._recovery_entities = recovery_entities
        self._recovery_pending = None
        self._save_lock = Lock()
        self._managed_update_lock = Lock()
        self._cancel_checkpoint = None
        self._cancel_final_write = None
        self._revision = self._saved_revision = 0
        self._persistence_status = "idle"
        self._closing = False
        self._attr_extra_state_attributes = {"status": "initializing"}

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        runtime = self.hass.data.get(RUNTIME_KEY)
        self._store = (
            HistoryStore(runtime, self.hass, self.entry, "costs") if runtime is not None
            else Store(self.hass, 1, "flux_energy_manager_costs_" + self.entry.entry_id)
        )
        try:
            path = Path(self._store.path)
            prior_file = await self.hass.async_add_executor_job(self._has_store_evidence, path)
            saved = await self._store.async_load()
            if saved is None:
                if prior_file:
                    raise ValueError("existing_cost_ledger_unreadable")
                if self._cost_existed:
                    raise ValueError(COST_MISSING_REASON)
            if saved is not None and (
                not isinstance(saved, dict)
                or any(not isinstance(saved.get(bucket), dict)
                       for bucket in ("days", "months", "years"))
            ):
                raise ValueError("invalid_stored_ledger_structure")
            self._ledger = restore_ledger(saved)
            if saved is not None and (
                self._ledger.get("discarded_saved_records", 0) > saved.get("discarded_saved_records", 0)
                or (saved.get("last") is not None and self._ledger.get("last") is None)
            ):
                raise ValueError("invalid_stored_ledger_records")
            if saved is None:
                # Record a genuine first load before the entity can outlive its initial setup.
                await self._store.async_save(self._ledger)
                if await self._store.async_load() != self._ledger:
                    raise OSError("cost_initial_store_readback_mismatch")
        except (HomeAssistantError, ValueError, TypeError, KeyError, OSError) as exc:
            # Do not overwrite a potentially recoverable storage file.
            self._storage_error = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            self._attr_extra_state_attributes = {
                "status": "storage_load_failed",
                "reason": self._storage_error,
                "persistence": "writes_blocked_until_recovery",
            }
        self._loaded = True
        self._apply_cost_recovery_attributes()
        if self._recovery_entities is not None:
            self._recovery_entities[self.entry.entry_id] = self
            self.async_on_remove(lambda: self._recovery_entities.pop(self.entry.entry_id, None))
        self._listen_for_final_write()

    @staticmethod
    def _has_store_evidence(path):
        return path.exists() or any(path.parent.glob(path.name + ".corrupt.*"))

    @staticmethod
    def _read_legacy_cost_recovery(store):
        """Read the exact on-disk HA envelope without Store's migration or quarantine."""
        path = Path(store.path)
        try:
            try:
                corrupt = any(item.name.startswith(path.name + ".corrupt.") for item in path.parent.iterdir())
            except FileNotFoundError:
                return None
            if corrupt:
                raise HomeAssistantError("Cost storage evidence exists. Reload Flux to use a restored store.")
            try:
                mode = path.lstat().st_mode
            except FileNotFoundError:
                return None
            if not S_ISREG(mode):
                raise HomeAssistantError("Cost storage is not a regular file.")
            with path.open(encoding="utf-8") as file:
                envelope = load_json(file)
        except (OSError, ValueError, RecursionError):
            raise HomeAssistantError("Cost storage could not be verified.") from None
        if (
            not isinstance(envelope, dict)
            or envelope.get("key") != store.key
            or type(envelope.get("version")) is not int
            or envelope["version"] != store.version
            or type(envelope.get("minor_version", 1)) is not int
            or envelope.get("minor_version", 1) != store.minor_version
            or not isinstance(envelope.get("data"), dict)
        ):
            raise HomeAssistantError("Cost storage has an unexpected format. Reload Flux to check the store.")
        return envelope["data"]

    def _require_legacy_cost_target(self, store):
        if self._closing or self.hass.is_stopping or self.hass.state is CoreState.stopping:
            raise HomeAssistantError("Flux is unloading or shutting down. Retry after reload.")
        if (
            not self._loaded or not isinstance(store, Store) or self._store is not store
            or self._storage_error != COST_MISSING_REASON
            or self.hass.config_entries.async_get_entry(self.entry.entry_id) is not self.entry
            or self._recovery_entities is None
            or self._recovery_entities.get(self.entry.entry_id) is not self
        ):
            raise HomeAssistantError("Cost recovery is only available for the loaded legacy sensor with a missing ledger.")

    async def async_confirm_cost_baseline(self, user_id, confirm_admin):
        """Create a durable, explicitly post-loss baseline for a missing store."""
        caller = current_task()

        async def recover():
            async with self._save_lock:
                store = self._store
                self._require_legacy_cost_target(store)
                saved = await self.hass.async_add_executor_job(self._read_legacy_cost_recovery, store)
                if saved is not None:
                    if self._recovery_pending is None or saved != self._recovery_pending:
                        raise HomeAssistantError("Cost storage exists. Reload Flux to use a restored store.")
                    payload = saved
                else:
                    now = dt_util.utcnow()
                    import_id = import_meter_entity(self.entry)
                    export_id = self.entry.options.get("export_energy_entity", self.entry.data.get("export_energy"))
                    reports, _ = self._counter_reports(now, import_id, export_id)
                    if not all(reports):
                        raise HomeAssistantError("Cost recovery requires fresh import and export kWh readings.")
                    payload = new_ledger()
                    ensure_meter_identity(payload, import_id, export_id)
                    local = dt_util.as_local(now)
                    observe_sources(payload, [(local, report[1]) for report in reports],
                                    tariff_settings(self.entry.options))
                    payload["recovery"] = {"started_at": now.isoformat(), "confirmed_by": user_id,
                                           "earlier_costs": "unknown"}

                await confirm_admin()
                if caller is not None and caller.cancelling():
                    raise CancelledError
                self._require_legacy_cost_target(store)
                if saved is None:
                    self._recovery_pending = payload
                    await store.async_save(payload)
                    actual = await self.hass.async_add_executor_job(self._read_legacy_cost_recovery, store)
                    if actual != payload:
                        raise HomeAssistantError("The new cost baseline could not be verified.")
                    self._require_legacy_cost_target(store)
                self._ledger = payload
                self._storage_error = None
                self._recovery_pending = None
                self._persistence_status = "checkpoint_verified"

        # Caller cancellation must not release the lock while an admitted write settles.
        job = self.hass.async_create_task(recover(), "Flux legacy cost recovery")
        try:
            await shield(job)
        except CancelledError:
            completion = gather(job, return_exceptions=True)
            while not completion.done():
                try:
                    await shield(completion)
                except CancelledError:
                    continue
            raise
        await self.async_update()
        if not self._closing:
            self.async_write_ha_state()

    async def async_confirm_managed_baseline(self, confirm_admin=None):
        """Accept fresh anchors after an interruption, preserving booked periods."""
        async with self._managed_update_lock, self._save_lock:
            if (
                not isinstance(self._store, HistoryStore) or self._closing
                or self.hass.is_stopping or self._storage_error or not self._loaded
            ):
                raise HomeAssistantError("Managed cost baseline unavailable.")
            if not self._ledger.get("baseline_interrupted"):
                raise HomeAssistantError("No outstanding cost baseline interruption.")
            import_id = import_meter_entity(self.entry)
            export_id = self.entry.options.get("export_energy_entity", self.entry.data.get("export_energy"))
            stamp = dt_util.utcnow()
            reports, _ = self._counter_reports(stamp, import_id, export_id)
            if not all(reports):
                raise HomeAssistantError("Fresh import and export readings are required.")
            try:
                await self._store.async_verify_binding()
                payload = deepcopy(self._ledger)
                payload.pop("baseline_interrupted")
                payload["last"] = None
                payload.pop("meter_progress", None)
                observe_sources(payload, reports, tariff_settings(self.entry.options))
                if confirm_admin is not None:
                    await confirm_admin()
                await self._store.async_save(payload)
            except (CatalogError, OSError, ValueError) as exc:
                raise HomeAssistantError("Baseline update could not be published.") from exc
            self._ledger = payload
            self._revision += 1
            self._saved_revision = self._revision
            self._persistence_status = "checkpoint_verified"
            self._attr_extra_state_attributes = {"status": "baseline_confirmed"}
        await self.async_update()
        self.async_write_ha_state()

    def _counter_reports(self, now, import_id, export_id):
        reports = []
        diagnostics = {}
        missing = object()

        def is_aware(value):
            try:
                return isinstance(value, datetime) and value.utcoffset() is not None
            except (TypeError, ValueError, OverflowError):
                return False

        for channel, entity_id in zip(("import", "export"), (import_id, export_id), strict=True):
            if not entity_id:
                reports.append(None)
                diagnostics[channel] = "not_configured"
                continue

            reading = self.hass.states.get(entity_id) if entity_id else None
            report = None
            diagnostic = "missing"
            if reading is not None:
                state = getattr(reading, "state", None)
                if state in (None, "unknown", "unavailable"):
                    diagnostic = "unavailable"
                elif getattr(reading, "attributes", {}).get("unit_of_measurement") != "kWh":
                    diagnostic = "wrong_unit"
                else:
                    try:
                        value = float(state)
                    except (TypeError, ValueError, OverflowError):
                        value = float("nan")
                    if not isfinite(value) or value < 0:
                        diagnostic = "invalid_value"
                    else:
                        reported_at = getattr(reading, "last_reported", missing)
                        if reported_at is missing:
                            reported_at = getattr(reading, "last_updated", None)
                        changed_at = getattr(reading, "last_changed", None)
                        if (not is_aware(now) or not is_aware(reported_at)
                                or not is_aware(changed_at)):
                            diagnostic = "invalid_timestamp"
                        else:
                            try:
                                age_s = (now - reported_at).total_seconds()
                                if age_s < 0:
                                    diagnostic = "future_timestamp"
                                elif age_s > 120:
                                    diagnostic = "stale"
                                elif changed_at > reported_at:
                                    diagnostic = "invalid_timestamp"
                                else:
                                    report = (dt_util.as_local(changed_at), value)
                                    diagnostic = "fresh"
                            except (TypeError, ValueError, OverflowError):
                                diagnostic = "invalid_timestamp"
            reports.append(report)
            diagnostics[channel] = diagnostic
        return reports, diagnostics

    def _apply_cost_recovery_attributes(self):
        if not self._storage_error and (recovery := self._ledger.get("recovery")):
            self._attr_extra_state_attributes["cost_recovery"] = {
                "started_at": recovery["started_at"], "earlier_costs": "unknown",
            }

    def _schedule_checkpoint(self):
        if self._cancel_checkpoint is None and not self._closing:
            self._cancel_checkpoint = async_call_later(self.hass, 60, self._async_check_due)

    def _listen_for_final_write(self):
        if self._cancel_final_write is None:
            self._cancel_final_write = self.hass.bus.async_listen_once(
                EVENT_HOMEASSISTANT_FINAL_WRITE, self._async_final_write,
            )

    async def _async_final_write(self, _):
        self._cancel_final_write = None
        await self._async_finish()

    async def _async_check_due(self, _):
        self._cancel_checkpoint = None
        await self._async_checkpoint()
        if self._revision != self._saved_revision and self.hass.state is not CoreState.stopping:
            self._schedule_checkpoint()

    async def _async_checkpoint(self):
        async with self._save_lock:
            if self._storage_error or self._revision == self._saved_revision:
                return
            if self.hass.state is CoreState.stopping:
                # HA Store serves deferred writes from memory in STOPPING.
                # Keep our final-write listener even if HA unloads the entity.
                self._listen_for_final_write()
                self._set_checkpoint_status("checkpoint_pending")
                return
            revision = self._revision
            payload = deepcopy(self._ledger)
            self._set_checkpoint_status("checkpoint_writing")
            try:
                await self._store.async_save(payload)
                # HA Store may log write failures without raising them.
                reader = (
                    self._store if isinstance(self._store, HistoryStore)
                    else Store(self.hass, 1, self._store.key)
                )
                if await reader.async_load() != payload:
                    raise OSError("cost_checkpoint_readback_mismatch")
            except CancelledError:
                self._set_checkpoint_status("checkpoint_pending")
                raise
            except (HomeAssistantError, OSError, ValueError, TypeError) as exc:
                self._set_checkpoint_status("checkpoint_failed")
                _LOGGER.warning("Flux cost checkpoint could not be confirmed: %s", exc)
            else:
                self._saved_revision = revision
                self._set_checkpoint_status(
                    "checkpoint_verified" if self._revision == revision else "save_scheduled",
                )

    def _set_checkpoint_status(self, status):
        self._persistence_status = status
        self._attr_extra_state_attributes = {
            **self._attr_extra_state_attributes, "persistence_status": status,
        }
        if not self._closing:
            self.async_write_ha_state()

    async def _async_finish(self, _=None):
        self._closing = True
        if self._cancel_checkpoint is not None:
            self._cancel_checkpoint()
            self._cancel_checkpoint = None
        await self._async_checkpoint()

    async def async_will_remove_from_hass(self):
        await self._async_finish()
        if self.hass.state is not CoreState.stopping and self._cancel_final_write is not None:
            self._cancel_final_write()
            self._cancel_final_write = None
        await super().async_will_remove_from_hass()

    async def async_update(self):
        if isinstance(self._store, HistoryStore):
            async with self._managed_update_lock:
                await self._async_update_legacy()
        else:
            await self._async_update_legacy()
        self._apply_cost_recovery_attributes()
        if self.entry.options.get("precision_display"):
            self._attr_extra_state_attributes = {
                **self._attr_extra_state_attributes,
                "precision_preview": await async_cost_preview(self.hass, self.entry),
            }

    async def _async_update_legacy(self):
        if self._storage_error:
            self._attr_native_value = None
            self._attr_extra_state_attributes = {
                "status": "storage_load_failed",
                "reason": self._storage_error,
                "persistence": "writes_blocked_until_recovery",
            }
            return
        if not self._loaded or self._closing:
            self._attr_extra_state_attributes = {"status": "loading_storage"}
            return
        managed = isinstance(self._store, HistoryStore)
        persistence = "uuid_bound_history" if managed else "home_assistant_store"
        import_id = import_meter_entity(self.entry)
        export_id = self.entry.options.get(
            "export_energy_entity", self.entry.data.get("export_energy")
        )
        if not export_id:
            _, diagnostics = self._counter_reports(dt_util.utcnow(), import_id, export_id)
            self._attr_native_value = None
            self._attr_extra_state_attributes = {
                "status": "export_counter_not_configured",
                "requires": "import_and_export_cumulative_kwh_counters",
                "persistence": persistence,
                "counter_report_diagnostics": diagnostics,
            }
            return
        diagnostics = {"import": "invalid_timestamp", "export": "invalid_timestamp"}
        try:
            if managed:
                await self._store.async_verify_binding()
                if self._ledger.get("baseline_interrupted"):
                    self._attr_native_value = None
                    self._attr_extra_state_attributes = {"status": "baseline_confirmation_required"}
                    await self._async_checkpoint()
                    return
            utc_now = dt_util.utcnow()
            reports, diagnostics = self._counter_reports(utc_now, import_id, export_id)
            if not any(reports):
                raise ValueError("counter_unavailable_or_wrong_unit")
            settings = tariff_settings(self.entry.options)
            now = dt_util.as_local(utc_now)
            before = (
                self._ledger.get("last"), dict(self._ledger.get("meter_progress", {})),
                self._ledger.get("meter_ids"),
            )
            if managed:
                if managed_baseline_interrupted(self._ledger, reports):
                    self._ledger["baseline_interrupted"] = True
                    self._revision += 1
                    self._attr_native_value = None
                    self._attr_extra_state_attributes = {"status": "baseline_confirmation_required"}
                    await self._async_checkpoint()
                    return
                meter_ids = {"import": str(import_id), "export": str(export_id)}
                meter_changed = self._ledger.get("meter_ids") != meter_ids
                self._ledger["meter_ids"] = meter_ids
            else:
                meter_changed = ensure_meter_identity(self._ledger, import_id, export_id)
            outcome = observe_sources(self._ledger, reports, settings)
            if before != (self._ledger.get("last"), self._ledger.get("meter_progress"), self._ledger.get("meter_ids")):
                self._revision += 1
                if self._persistence_status not in ("checkpoint_failed", "checkpoint_pending", "checkpoint_writing"):
                    self._persistence_status = "save_scheduled"
                self._schedule_checkpoint()
                if meter_changed:
                    await self._async_checkpoint()
            day = billing_estimate(self._ledger, now, settings, "day")
            month = billing_estimate(self._ledger, now, settings, "month")
            year = billing_estimate(self._ledger, now, settings, "year")
            self._attr_native_value = month["net_estimated_cost_eur"]
            self._attr_extra_state_attributes = {
                "status": outcome["status"],
                "today": day, "month": month, "year": year,
                "skipped_intervals": self._ledger["skipped_intervals"],
                "discarded_saved_records": self._ledger.get("discarded_saved_records", 0),
                "history_integrity": ("incomplete_saved_records" if self._ledger.get("discarded_saved_records", 0) else "no_discarded_saved_records"),
                "persistence": persistence,
                "persistence_status": self._persistence_status,
                "unallocated_kwh": dict(self._ledger.get("unallocated_kwh", {})),
                "counter_report_quality": {
                    channel: "fresh" if report is not None else "unverified"
                    for channel, report in zip(("import", "export"), reports, strict=True)
                },
                "counter_report_diagnostics": diagnostics,
                "coverage": "since_first_valid_counter_observation",
                "billing_quality": "estimated_not_invoice",
                "fixed_charges_included": True,
                "control": "read_only",
            }
        except (CatalogError, ValueError, TypeError, OverflowError) as exc:
            self._attr_native_value = None
            self._attr_extra_state_attributes = {
                "status": "invalid_data", "reason": str(exc),
                "persistence": persistence,
                "counter_report_diagnostics": diagnostics,
            }
