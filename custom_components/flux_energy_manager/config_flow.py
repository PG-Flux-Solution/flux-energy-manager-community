from collections import Counter
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
import json
from math import isfinite
import re
from uuid import uuid4

from .flow_schema import schema as vol
from homeassistant import config_entries
from homeassistant.helpers import entity_registry, selector

from .device_quota import (
    OptionsConflict, current_assignment, establish_inventory, inventory_setup_preview, live_quota,
    write_options, write_profile,
)
from .device_measurements import power_metadata_valid, source_matches, switch_binding
from .devices import (
    DEVICE_CATEGORIES, DEVICE_CHANNEL_DOMAINS, DEVICE_MAX_AGE_S, DEVICE_PROFILE_VERSION,
    DEVICE_SOURCES, DEVICE_TYPES, DEVICE_VALUE_FIELDS, profile,
)
from .guided_setup import GuidedSetup
from .grid_tariff_integration import CONNECTIONS, ENABLED, HISTORY, PRICE_UNITS, append, build_record
from .optimization import DEFAULT_HORIZON_HOURS, MAX_HORIZON_HOURS
from .mobile_notification_policy import DEVICE_TYPES as MOBILE_TYPES, OPTION as MOBILE_OPTION, Policy
from .quarter import grid_power_entity, import_meter_entity
from .history_lifecycle import PROSPECTIVE


class FluxConfigFlow(GuidedSetup, config_entries.ConfigFlow, domain="flux_energy_manager"):
    VERSION = 2

    async def async_step_user(self, user_input=None):
        return self.async_show_menu(step_id="user", menu_options=["guided_grid", "expert_setup"])

    def _guided_values(self):
        return {}

    def _grid_in_use(self, grid):
        return _grid_in_use(self._async_current_entries(), grid)

    async def _finish_guided(self, grid, options):
        if self._grid_in_use(grid["grid"]):
            return self.async_abort(reason="already_configured")
        await self.async_set_unique_id(grid["grid"])
        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title="Flux Energy Manager", data={**grid, PROSPECTIVE: True}, options={**options, "interface_mode": "simple"}
        )

    async def async_step_expert_setup(self, user_input=None):
        errors = {}
        if user_input is not None:
            if user_input["energy"] == user_input.get("export_energy"):
                errors["export_energy"] = "same_energy_meter"
            elif self._grid_in_use(user_input["grid"]):
                errors["grid"] = "grid_in_use"
            else:
                await self.async_set_unique_id(user_input['grid'])
                self._abort_if_unique_id_configured()
                return self.async_create_entry(title="Flux Energy Manager", data={**user_input, PROSPECTIVE: True})
        def entity(domain):
            return selector.EntitySelector(selector.EntitySelectorConfig(domain=domain))
        return self.async_show_form(step_id="expert_setup", data_schema=vol.Schema({
            vol.Required('grid'): entity('sensor'),
            vol.Required('energy'): entity('sensor'),
            vol.Optional('export_energy'): entity('sensor'),
            vol.Optional('forecast'): entity('sensor'),
        }), errors=errors)

    @staticmethod
    def async_get_options_flow(config_entry):
        return FluxOptionsFlow()


def _grid_in_use(entries, grid, *, exclude=None):
    return any(
        entry.entry_id != exclude and grid in {entry.data.get("grid"), grid_power_entity(entry)}
        for entry in entries
    )


class FluxOptionsFlow(GuidedSetup, config_entries.OptionsFlow):
    def _expert(self):
        return self.config_entry.options.get("interface_mode", "expert") == "expert"

    async def async_step_init(self, user_input=None):
        self._options_section = None
        return self.async_show_menu(step_id="init", menu_options=[
            "device_management", "energy_system", "planning_options", "tariff_options",
            "measurement_diagnostics", "mobile_notifications", "general_settings",
        ])

    def _section_menu(self, step, leaves, back="back_to_main"):
        self._options_section = step
        return self.async_show_menu(step_id=step, menu_options=[*leaves, back])

    async def _return_to_section(self):
        section = getattr(self, "_options_section", None)
        return await getattr(self, "async_step_" + (section or "init"))()

    async def async_step_back_to_main(self, user_input=None):
        return await self.async_step_init()

    async def async_step_back_to_diagnostics(self, user_input=None):
        return await self.async_step_measurement_diagnostics()

    async def async_step_device_management(self, user_input=None):
        leaves = ["add"]
        if self.config_entry.options.get("devices"):
            leaves.extend(("edit", "remove"))
        leaves.append("license_usage")
        return self._section_menu("device_management", leaves)

    async def async_step_energy_system(self, user_input=None):
        leaves = ["pv", "pv_forecast", "battery"] if self._expert() else []
        return self._section_menu("energy_system", [*leaves, "pv_forecast_status", "battery_diagnostics_status"])

    async def async_step_planning_options(self, user_input=None):
        leaves = ["optimization"] if self._expert() else []
        return self._section_menu("planning_options", [*leaves, "monthly_forecast_quality", "energy_forecast_status"])

    async def async_step_tariff_options(self, user_input=None):
        leaves = ["tariffs", "grid_tariff"] if self._expert() else ["grid_tariff"]
        return self._section_menu("tariff_options", leaves)

    async def async_step_measurement_diagnostics(self, user_input=None):
        leaves = ["diagnosis", "current_measurement_quality", "history_and_coverage"]
        if self._expert():
            leaves.extend(("meters", "precision"))
        return self._section_menu("measurement_diagnostics", leaves)

    async def async_step_current_measurement_quality(self, user_input=None):
        return self._section_menu("current_measurement_quality", [
            "precision_quality", "precision_observation", "precision_budget_quality",
        ], "back_to_diagnostics")

    async def async_step_history_and_coverage(self, user_input=None):
        return self._section_menu("history_and_coverage", [
            "precision_coverage", "precision_historical_quality", "precision_monthly_coverage",
            "precision_previous_monthly_coverage", "precision_monthly_peak_quality",
        ], "back_to_diagnostics")

    async def async_step_general_settings(self, user_input=None):
        return self._section_menu("general_settings", ["guided_grid", "interface_mode"])

    async def async_step_license_usage(self, user_input=None):
        if user_input is not None:
            return await self._return_to_section()
        view = await live_quota(self.hass)
        if view.free is None and (preview := await inventory_setup_preview(self.hass)) is not None:
            self._inventory_preview = preview[0]
            return self._inventory_setup_form(preview)
        suffix = "unresolved" if view.free is None else "full" if view.free == 0 else "available"
        return self.async_show_form(
            step_id="license_usage_" + suffix, data_schema=vol.Schema({}),
            description_placeholders={"used": str(len(view.confirmed)), "limit": str(view.limit),
                                      "free": str(view.free), "over": str(view.over_limit)},
        )

    def _inventory_setup_form(self, preview, *, errors=None):
        return self.async_show_form(
            step_id="license_inventory_setup",
            data_schema=vol.Schema({vol.Required("confirm_inventory", default=False): bool}),
            description_placeholders={"entries": str(preview[1]), "profiles": str(preview[2])},
            errors=errors,
        )

    async def async_step_license_inventory_setup(self, user_input=None):
        if user_input is None:
            return await self.async_step_license_usage()
        expected = getattr(self, "_inventory_preview", None)
        self._inventory_preview = None
        if user_input.get("confirm_inventory") is not True:
            return await self._return_to_section()
        try:
            await establish_inventory(self.hass, expected)
        except OptionsConflict as exc:
            return self.async_abort(reason=str(exc))
        return await self.async_step_license_usage()

    async_step_license_usage_unresolved = async_step_license_usage
    async_step_license_usage_full = async_step_license_usage
    async_step_license_usage_available = async_step_license_usage

    async def async_step_interface_mode(self, user_input=None):
        self._remember_options("interface_mode", user_input)
        if user_input is not None:
            return await self._energy_save({"interface_mode": user_input["interface_mode"]})
        return self.async_show_form(step_id="interface_mode", data_schema=vol.Schema({
            vol.Required(
                "interface_mode", default=self.config_entry.options.get("interface_mode", "expert")
            ): selector.SelectSelector(selector.SelectSelectorConfig(
                options=["simple", "expert"], translation_key="interface_mode",
                mode=selector.SelectSelectorMode.DROPDOWN,
            )),
        }))

    async def async_step_guided_grid(self, user_input=None):
        self._remember_options("guided_grid", user_input)
        return await super().async_step_guided_grid(user_input)

    def _guided_values(self):
        entry = self.config_entry
        values = {**entry.options, "grid": grid_power_entity(entry), "energy": import_meter_entity(entry)}
        if "export_energy_entity" in entry.options or "export_energy" in entry.data:
            values["export_energy"] = entry.options.get("export_energy_entity", entry.data.get("export_energy"))
        return values

    def _grid_in_use(self, grid):
        return _grid_in_use(
            self.hass.config_entries.async_entries("flux_energy_manager"), grid,
            exclude=self.config_entry.entry_id,
        )

    async def _finish_guided(self, grid, options):
        def update(current):
            if self._grid_in_use(grid["grid"]):
                raise OptionsConflict("grid_in_use")
            updates = {
                **options, "grid_power_entity": grid["grid"], "import_energy_entity": grid["energy"],
                "export_energy_entity": grid["export_energy"],
            }
            if grid["energy"] != (current.get("import_energy_entity") or self.config_entry.data.get("energy")):
                updates["import_energy_resolution_kwh"] = None
            return updates

        return await self._energy_save(update)

    async def async_step_diagnosis(self, user_input=None):
        if user_input is not None:
            return await self._return_to_section()
        registry = entity_registry.async_get(self.hass)
        entity_id = registry.async_get_entity_id(
            "sensor", "flux_energy_manager", self.config_entry.entry_id + "_data_quality"
        )
        state = self.hass.states.get(entity_id) if entity_id else None
        status = state.state if state is not None else "unavailable"
        step = "diagnosis_unknown"
        if status == "initializing":
            step = "diagnosis_initializing"
        elif status == "valid":
            step = "diagnosis_valid"
        elif status == "unavailable":
            step = "diagnosis_unavailable"
        elif status == "invalid_data":
            reason = state.attributes.get("reason")
            step = "diagnosis_invalid"
            if type(reason) is str:
                step = {
                    "stale_grid_power": "diagnosis_stale",
                    "waiting_for_next_full_quarter": "diagnosis_waiting",
                    "import_counter_reset": "diagnosis_counter_decrease",
                    "quarter_measurement_gap_or_counter_reset": "diagnosis_interrupted",
                }.get(reason, step)
        return self.async_show_form(step_id=step, data_schema=vol.Schema({}))

    # HA resumes the flow at the displayed result step on confirmation.
    async_step_diagnosis_initializing = async_step_diagnosis
    async_step_diagnosis_valid = async_step_diagnosis
    async_step_diagnosis_invalid = async_step_diagnosis
    async_step_diagnosis_unavailable = async_step_diagnosis
    async_step_diagnosis_unknown = async_step_diagnosis
    async_step_diagnosis_stale = async_step_diagnosis
    async_step_diagnosis_waiting = async_step_diagnosis
    async_step_diagnosis_counter_decrease = async_step_diagnosis
    async_step_diagnosis_interrupted = async_step_diagnosis

    async def async_step_precision_quality(self, user_input=None):
        if user_input is not None:
            return await self._return_to_section()
        return self.async_show_form(
            step_id=self._precision_quality_step(), data_schema=vol.Schema({})
        )

    def _precision_quality_step(self):
        fallback = "precision_quality_unavailable"
        if not self.config_entry.options.get("precision_display"):
            return fallback

        registry = entity_registry.async_get(self.hass)
        unique_id = self.config_entry.entry_id + "_data_quality"
        entity_id = registry.async_get_entity_id("sensor", "flux_energy_manager", unique_id)
        registered = registry.async_get(entity_id) if entity_id else None
        if registered is None or registered.config_entry_id != self.config_entry.entry_id:
            return fallback

        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unknown", "unavailable"):
            return fallback
        precision = state.attributes.get("precision")
        if not isinstance(precision, Mapping):
            return fallback
        quality = precision.get("measurement_quality")
        if type(quality) is not str:
            return fallback
        return {
            "counter_complete": "precision_quality_counter_complete",
            "power_estimated": "precision_quality_power_estimated",
            "partial": "precision_quality_partial",
            "unallocated": "precision_quality_unallocated",
            "unknown": "precision_quality_unknown",
            "invalid": "precision_quality_invalid",
        }.get(quality, fallback)

    async_step_precision_quality_counter_complete = async_step_precision_quality
    async_step_precision_quality_power_estimated = async_step_precision_quality
    async_step_precision_quality_partial = async_step_precision_quality
    async_step_precision_quality_unallocated = async_step_precision_quality
    async_step_precision_quality_unknown = async_step_precision_quality
    async_step_precision_quality_invalid = async_step_precision_quality
    async_step_precision_quality_unavailable = async_step_precision_quality

    async def async_step_precision_coverage(self, user_input=None):
        if user_input is not None:
            return await self._return_to_section()
        durations = self._precision_coverage_durations()
        if durations is None:
            return self.async_show_form(
                step_id="precision_coverage_unavailable", data_schema=vol.Schema({})
            )
        observed, covered = durations
        return self.async_show_form(
            step_id="precision_coverage_available",
            data_schema=vol.Schema({}),
            description_placeholders={"covered": str(covered), "observed": str(observed)},
        )

    def _precision_coverage_durations(self):
        if not self.config_entry.options.get("precision_display"):
            return None

        registry = entity_registry.async_get(self.hass)
        unique_id = self.config_entry.entry_id + "_data_quality"
        entity_id = registry.async_get_entity_id("sensor", "flux_energy_manager", unique_id)
        registered = registry.async_get(entity_id) if entity_id else None
        if registered is None or registered.config_entry_id != self.config_entry.entry_id:
            return None

        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unknown", "unavailable"):
            return None
        precision = state.attributes.get("precision")
        if not isinstance(precision, Mapping):
            return None

        observed = precision.get("elapsed_seconds")
        covered = precision.get("counter_covered_seconds")
        # Bounds reject NaN, infinity and oversized integers before conversion.
        if (type(observed) not in (int, float) or not 0 < observed <= 900
                or type(covered) not in (int, float) or not 0 <= covered <= observed):
            return None
        whole_observed = int(observed)
        if whole_observed == 0:
            return None
        return whole_observed, int(covered)

    async_step_precision_coverage_available = async_step_precision_coverage
    async_step_precision_coverage_unavailable = async_step_precision_coverage

    async def async_step_precision_observation(self, user_input=None):
        if user_input is not None:
            return await self._return_to_section()
        observed = self._precision_observation_cutoff()
        if observed is None:
            return self.async_show_form(
                step_id="precision_observation_unavailable", data_schema=vol.Schema({})
            )
        return self.async_show_form(
            step_id="precision_observation_available",
            data_schema=vol.Schema({}),
            description_placeholders={"observed_until": observed},
        )

    def _precision_observation_cutoff(self):
        if not self.config_entry.options.get("precision_display"):
            return None

        registry = entity_registry.async_get(self.hass)
        unique_id = self.config_entry.entry_id + "_data_quality"
        entity_id = registry.async_get_entity_id("sensor", "flux_energy_manager", unique_id)
        registered = registry.async_get(entity_id) if entity_id else None
        if registered is None or registered.config_entry_id != self.config_entry.entry_id:
            return None

        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unknown", "unavailable"):
            return None
        precision = state.attributes.get("precision")
        if not isinstance(precision, Mapping):
            return None

        reported = getattr(state, "last_reported", None)
        if not isinstance(reported, datetime):
            return None
        try:
            if reported.utcoffset() is None:
                return None
            reported = reported.astimezone(timezone.utc)
            start, end, observed = (
                self._precision_observation_time(precision.get(key))
                for key in ("quarter_start", "quarter_end", "observed_until")
            )
        except (ValueError, TypeError, OverflowError):
            return None
        if any(stamp.minute % 15 or stamp.second or stamp.microsecond for stamp in (start, end)):
            return None
        if end - start != timedelta(minutes=15) or not start < observed <= end or observed > reported:
            return None
        return observed.replace(tzinfo=None).isoformat(sep=" ", timespec="seconds")

    @staticmethod
    def _precision_observation_time(value):
        if type(value) is not str or re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
            r"(?:[.][0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])",
            value,
        ) is None:
            raise ValueError("Invalid Precision timestamp")
        return datetime.fromisoformat(value).astimezone(timezone.utc)

    async_step_precision_observation_available = async_step_precision_observation
    async_step_precision_observation_unavailable = async_step_precision_observation

    async def async_step_precision_historical_quality(self, user_input=None):
        if user_input is not None:
            return await self._return_to_section()
        result, start = self._precision_historical_quality_result()
        step_id = "precision_historical_quality_" + result
        if start is None:
            return self.async_show_form(step_id=step_id, data_schema=vol.Schema({}))
        return self.async_show_form(
            step_id=step_id, data_schema=vol.Schema({}),
            description_placeholders={"start": start},
        )

    def _precision_historical_quality_result(self):
        unavailable = ("unavailable", None)
        if not self.config_entry.options.get("precision_display"):
            return unavailable

        registry = entity_registry.async_get(self.hass)
        unique_id = self.config_entry.entry_id + "_data_quality"
        entity_id = registry.async_get_entity_id("sensor", "flux_energy_manager", unique_id)
        registered = registry.async_get(entity_id) if entity_id else None
        if registered is None or registered.config_entry_id != self.config_entry.entry_id:
            return unavailable

        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unknown", "unavailable"):
            return unavailable
        precision = state.attributes.get("precision")
        if not isinstance(precision, Mapping):
            return unavailable

        try:
            start = self._precision_observation_time(precision.get("last_completed_start"))
        except (ValueError, TypeError, OverflowError):
            return "period_unavailable", None
        if start.minute % 15 or start.second or start.microsecond:
            return "period_unavailable", None

        quality = precision.get("last_completed_quality")
        if type(quality) is not str or "last_completed" not in precision:
            return unavailable
        energy = precision["last_completed"]
        if quality in ("counter_complete", "power_estimated"):
            # Integers are finite without converting them to float.
            if (type(energy) not in (int, float) or energy < 0
                    or (type(energy) is float and not isfinite(energy))):
                return unavailable
        elif quality not in ("partial", "unallocated", "unknown") or energy is not None:
            return unavailable
        return quality, start.replace(tzinfo=None).isoformat(sep=" ", timespec="seconds")

    async_step_precision_historical_quality_counter_complete = async_step_precision_historical_quality
    async_step_precision_historical_quality_power_estimated = async_step_precision_historical_quality
    async_step_precision_historical_quality_partial = async_step_precision_historical_quality
    async_step_precision_historical_quality_unallocated = async_step_precision_historical_quality
    async_step_precision_historical_quality_unknown = async_step_precision_historical_quality
    async_step_precision_historical_quality_period_unavailable = async_step_precision_historical_quality
    async_step_precision_historical_quality_unavailable = async_step_precision_historical_quality

    async def async_step_precision_monthly_coverage(self, user_input=None):
        if user_input is not None:
            return await self._return_to_section()
        counts = self._precision_monthly_coverage_counts("_monthly_peak")
        if counts is None:
            return self.async_show_form(
                step_id="precision_monthly_coverage_unavailable", data_schema=vol.Schema({})
            )
        measured, elapsed, _ = counts
        if elapsed == 0:
            return self.async_show_form(
                step_id="precision_monthly_coverage_no_completed_quarters", data_schema=vol.Schema({})
            )
        return self.async_show_form(
            step_id="precision_monthly_coverage_available", data_schema=vol.Schema({}),
            description_placeholders={"measured": str(measured), "elapsed": str(elapsed)},
        )

    def _published_precision_monthly_attributes(self, unique_id_suffix):
        if not self.config_entry.options.get("precision_display"):
            return None

        registry = entity_registry.async_get(self.hass)
        unique_id = self.config_entry.entry_id + unique_id_suffix
        entity_id = registry.async_get_entity_id("sensor", "flux_energy_manager", unique_id)
        registered = registry.async_get(entity_id) if entity_id else None
        if registered is None or registered.config_entry_id != self.config_entry.entry_id:
            return None

        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unknown", "unavailable"):
            return None
        attributes = state.attributes
        source = attributes.get("source")
        if type(source) is not str or source != "flux_precision":
            return None
        return attributes

    def _precision_monthly_coverage_counts(self, unique_id_suffix):
        attributes = self._published_precision_monthly_attributes(unique_id_suffix)
        if attributes is None:
            return None
        measured = attributes.get("measured_quarters")
        elapsed = attributes.get("elapsed_quarters")
        expected = attributes.get("expected_quarters")
        if (any(type(count) is not int for count in (measured, elapsed, expected))
                or expected <= 0 or not 0 <= measured <= elapsed <= expected):
            return None
        # Limit the two displayed strings to six digits, independent of the report contract.
        if elapsed >= 1_000_000:
            return None
        return measured, elapsed, expected

    async_step_precision_monthly_coverage_available = async_step_precision_monthly_coverage
    async_step_precision_monthly_coverage_no_completed_quarters = async_step_precision_monthly_coverage
    async_step_precision_monthly_coverage_unavailable = async_step_precision_monthly_coverage

    async def async_step_precision_previous_monthly_coverage(self, user_input=None):
        if user_input is not None:
            return await self._return_to_section()
        counts = self._precision_monthly_coverage_counts("_monthly_previous")
        if counts is not None:
            measured, elapsed, expected = counts
            if elapsed == expected:
                return self.async_show_form(
                    step_id="precision_previous_monthly_coverage_available", data_schema=vol.Schema({}),
                    description_placeholders={"measured": str(measured), "expected": str(expected)},
                )
        return self.async_show_form(
            step_id="precision_previous_monthly_coverage_unavailable", data_schema=vol.Schema({})
        )

    async_step_precision_previous_monthly_coverage_available = async_step_precision_previous_monthly_coverage
    async_step_precision_previous_monthly_coverage_unavailable = async_step_precision_previous_monthly_coverage

    async def async_step_precision_monthly_peak_quality(self, user_input=None):
        if user_input is not None:
            return await self._return_to_section()
        return self.async_show_form(
            step_id=self._precision_monthly_peak_quality_step(), data_schema=vol.Schema({})
        )

    def _precision_monthly_peak_quality_step(self):
        unavailable = "precision_monthly_peak_quality_unavailable"
        attributes = self._published_precision_monthly_attributes("_monthly_previous")
        if attributes is None:
            return unavailable

        peak = attributes.get("peak_kw")
        if type(peak) is float:
            if not isfinite(peak) or peak < 0:
                return unavailable
        elif type(peak) is not int or peak < 0:
            return unavailable

        quality = attributes.get("measurement_quality")
        complete = attributes.get("month_maximum_complete")
        authoritative = attributes.get("billing_authoritative")
        if type(quality) is not str or type(complete) is not bool or type(authoritative) is not bool:
            return unavailable

        # Measured peaks outrank estimates, and full authority covers every measured quarter.
        suffix = {
            ("authoritative", False, False): "authoritative_incomplete",
            ("authoritative", True, False): "authoritative_complete",
            ("authoritative", True, True): "authoritative_full_evidence",
            ("counter_complete", False, False): "counter_complete_incomplete",
            ("counter_complete", True, False): "counter_complete_complete",
            ("power_estimated", False, False): "power_estimated_incomplete",
            ("legacy_estimate", False, False): "legacy_estimate_incomplete",
        }.get((quality, complete, authoritative))
        return f"precision_monthly_peak_quality_{suffix}" if suffix else unavailable

    async_step_precision_monthly_peak_quality_authoritative_incomplete = async_step_precision_monthly_peak_quality
    async_step_precision_monthly_peak_quality_authoritative_complete = async_step_precision_monthly_peak_quality
    async_step_precision_monthly_peak_quality_authoritative_full_evidence = async_step_precision_monthly_peak_quality
    async_step_precision_monthly_peak_quality_counter_complete_incomplete = async_step_precision_monthly_peak_quality
    async_step_precision_monthly_peak_quality_counter_complete_complete = async_step_precision_monthly_peak_quality
    async_step_precision_monthly_peak_quality_power_estimated_incomplete = async_step_precision_monthly_peak_quality
    async_step_precision_monthly_peak_quality_legacy_estimate_incomplete = async_step_precision_monthly_peak_quality
    async_step_precision_monthly_peak_quality_unavailable = async_step_precision_monthly_peak_quality

    async def async_step_precision_budget_quality(self, user_input=None):
        if user_input is not None:
            return await self._return_to_section()
        return self.async_show_form(
            step_id=self._precision_budget_quality_step(), data_schema=vol.Schema({})
        )

    def _precision_budget_quality_step(self):
        unavailable = "precision_budget_quality_unavailable"
        options = self.config_entry.options
        if options.get("precision_display") is not True or options.get("precision_planning") is not True:
            return unavailable
        registry = entity_registry.async_get(self.hass)
        unique_id = self.config_entry.entry_id + "_data_quality"
        entity_id = registry.async_get_entity_id("sensor", "flux_energy_manager", unique_id)
        registered = registry.async_get(entity_id) if entity_id else None
        if registered is None or registered.config_entry_id != self.config_entry.entry_id:
            return unavailable
        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unknown", "unavailable"):
            return unavailable
        precision = state.attributes.get("precision")
        if not isinstance(precision, Mapping):
            return unavailable
        source = precision.get("source")
        quality = precision.get("budget_quality")
        reservation = precision.get("reservation_status")
        if any(type(value) is not str for value in (source, quality, reservation)):
            return unavailable
        if source != "flux_precision":
            return unavailable
        suffix = {
            ("proven_as_of", "clear"): "proven_as_of_clear",
            ("heuristic", "clear"): "heuristic_clear",
            ("heuristic", "unknown"): "heuristic_unknown",
            ("blocked", "blocked"): "blocked_blocked",
            ("unknown", "clear"): "unknown_clear",
            ("unknown", "blocked"): "unknown_blocked",
            ("unknown", "unknown"): "unknown_unknown",
        }.get((quality, reservation))
        return f"precision_budget_quality_{suffix}" if suffix else unavailable

    async_step_precision_budget_quality_proven_as_of_clear = async_step_precision_budget_quality
    async_step_precision_budget_quality_heuristic_clear = async_step_precision_budget_quality
    async_step_precision_budget_quality_heuristic_unknown = async_step_precision_budget_quality
    async_step_precision_budget_quality_blocked_blocked = async_step_precision_budget_quality
    async_step_precision_budget_quality_unknown_clear = async_step_precision_budget_quality
    async_step_precision_budget_quality_unknown_blocked = async_step_precision_budget_quality
    async_step_precision_budget_quality_unknown_unknown = async_step_precision_budget_quality
    async_step_precision_budget_quality_unavailable = async_step_precision_budget_quality

    async def async_step_monthly_forecast_quality(self, user_input=None):
        if user_input is not None:
            return await self._return_to_section()
        return self.async_show_form(
            step_id=self._monthly_forecast_quality_step(), data_schema=vol.Schema({})
        )

    def _monthly_forecast_quality_step(self):
        unavailable = "monthly_forecast_quality_unavailable"
        registry = entity_registry.async_get(self.hass)
        unique_id = self.config_entry.entry_id + "_monthly_next"
        entity_id = registry.async_get_entity_id("sensor", "flux_energy_manager", unique_id)
        registered = registry.async_get(entity_id) if entity_id else None
        if registered is None or registered.config_entry_id != self.config_entry.entry_id:
            return unavailable
        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unknown", "unavailable"):
            return unavailable
        attributes = state.attributes
        if not isinstance(attributes, Mapping):
            return unavailable
        source, status = attributes.get("source"), attributes.get("status")
        if type(source) is not str or type(status) is not str:
            return unavailable
        if source == "flux_precision" and self.config_entry.options.get("precision_display") is not True:
            return unavailable
        suffix = {
            ("flux_internal", "provisional"): "internal_provisional",
            ("flux_internal", "estimated"): "internal_estimated",
            ("flux_precision", "provisional"): "precision_provisional",
            ("flux_precision", "estimated"): "precision_estimated",
        }.get((source, status))
        return f"monthly_forecast_quality_{suffix}" if suffix else unavailable

    async_step_monthly_forecast_quality_internal_provisional = async_step_monthly_forecast_quality
    async_step_monthly_forecast_quality_internal_estimated = async_step_monthly_forecast_quality
    async_step_monthly_forecast_quality_precision_provisional = async_step_monthly_forecast_quality
    async_step_monthly_forecast_quality_precision_estimated = async_step_monthly_forecast_quality
    async_step_monthly_forecast_quality_unavailable = async_step_monthly_forecast_quality

    def _published_energy_forecast_state(self):
        registry = entity_registry.async_get(self.hass)
        entry_id = self.config_entry.entry_id
        entity_id = registry.async_get_entity_id("sensor", "flux_energy_manager", entry_id + "_energy_forecast")
        registered = registry.async_get(entity_id) if entity_id else None
        owner = registered.config_entry_id if registered is not None else None
        if type(owner) is not str or owner != entry_id:
            return None
        state = self.hass.states.get(entity_id)
        if state is None:
            return None
        status = state.state
        if type(status) is not str or status not in ("initializing", "ready", "incomplete_data"):
            return None
        return state

    async def async_step_energy_forecast_status(self, user_input=None):
        if user_input is not None:
            return await self._return_to_section()
        state = self._published_energy_forecast_state()
        suffix = state.state if state is not None else "unavailable"
        return self.async_show_form(step_id=f"energy_forecast_status_{suffix}", data_schema=vol.Schema({}))

    async_step_energy_forecast_status_initializing = async_step_energy_forecast_status
    async_step_energy_forecast_status_ready = async_step_energy_forecast_status
    async_step_energy_forecast_status_incomplete_data = async_step_energy_forecast_status
    async_step_energy_forecast_status_unavailable = async_step_energy_forecast_status

    async def async_step_pv_forecast_status(self, user_input=None):
        if user_input is not None:
            return await self._return_to_section()
        state = self._published_energy_forecast_state()
        attributes = state.attributes if state is not None else None
        status = attributes.get("forecast_status") if isinstance(attributes, Mapping) else None
        if type(status) is not str or status not in ("disabled", "unconfigured", "valid", "unavailable_or_stale"):
            status = "unavailable"
        return self.async_show_form(step_id=f"pv_forecast_status_{status}", data_schema=vol.Schema({}))

    async_step_pv_forecast_status_disabled = async_step_pv_forecast_status
    async_step_pv_forecast_status_unconfigured = async_step_pv_forecast_status
    async_step_pv_forecast_status_valid = async_step_pv_forecast_status
    async_step_pv_forecast_status_unavailable_or_stale = async_step_pv_forecast_status
    async_step_pv_forecast_status_unavailable = async_step_pv_forecast_status

    async def async_step_battery_diagnostics_status(self, user_input=None):
        if user_input is not None:
            return await self._return_to_section()
        state = self._published_energy_forecast_state()
        attributes = state.attributes if state is not None else None
        battery = attributes.get("battery") if isinstance(attributes, Mapping) else None
        status = battery.get("status") if isinstance(battery, Mapping) else None
        if type(status) is not str or status not in ("disabled", "valid", "invalid_data"):
            status = "unavailable"
        return self.async_show_form(
            step_id=f"battery_diagnostics_status_{status}", data_schema=vol.Schema({})
        )

    async_step_battery_diagnostics_status_disabled = async_step_battery_diagnostics_status
    async_step_battery_diagnostics_status_valid = async_step_battery_diagnostics_status
    async_step_battery_diagnostics_status_invalid_data = async_step_battery_diagnostics_status
    async_step_battery_diagnostics_status_unavailable = async_step_battery_diagnostics_status

    async def async_step_meters(self, user_input=None):
        self._remember_options("meters", user_input)
        """Configure separate cumulative counters for import and export."""
        errors = {}
        resolution = self.config_entry.options.get("import_energy_resolution_kwh")
        if user_input is not None:
            resolution = user_input.get("import_energy_resolution_kwh")
            if user_input["import_energy_entity"] == user_input.get("export_energy_entity"):
                errors["export_energy_entity"] = "same_energy_meter"
            if resolution is not None and (not isfinite(resolution) or resolution <= 0):
                errors["import_energy_resolution_kwh"] = "invalid_import_resolution"
            if not errors:
                return await self._energy_save({
                    "import_energy_entity": user_input["import_energy_entity"],
                    "export_energy_entity": user_input.get("export_energy_entity"),
                    "import_energy_resolution_kwh": resolution,
                })
        import_id = import_meter_entity(self.config_entry)
        export_id = self.config_entry.options.get(
            "export_energy_entity",
            self.config_entry.data.get("export_energy"),
        )
        if user_input is not None:
            import_id = user_input["import_energy_entity"]
            export_id = user_input.get("export_energy_entity")
        sensor = selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor"))
        resolution_field = self._entity_field(
            {"import_energy_resolution_kwh": resolution}, "import_energy_resolution_kwh"
        )
        return self.async_show_form(
            step_id="meters",
            errors=errors,
            data_schema=vol.Schema({
                vol.Required("import_energy_entity", description={"suggested_value": import_id}): sensor,
                self._entity_field({"export_energy_entity": export_id}, "export_energy_entity"): sensor,
                resolution_field: vol.Coerce(float),
            }),
        )

    def _profiles(self):
        return [dict(p) for p in self.config_entry.options.get('devices', [])]

    def _schema(self, p, show_boiler_fields):
        connection = p.get("connection")
        connection = connection if isinstance(connection, dict) else {}
        p = {**p, **connection}
        for key in DEVICE_VALUE_FIELDS:
            if isinstance(p.get(key), list):
                p[key] = ", ".join(p[key])

        def field(k, default):
            return vol.Required(k, default=p.get(k, default))

        def number(lo, hi):
            return selector.NumberSelector(selector.NumberSelectorConfig(
                min=lo, max=hi, step=1, mode=selector.NumberSelectorMode.BOX
            ))

        def optional(k):
            return (
                vol.Optional(k, description={"suggested_value": p[k]})
                if p.get(k) is not None else vol.Optional(k)
            )

        sensor = selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor"))
        schema = {
            field("name", ""): str,
            field("device_type", "generic"): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=list(DEVICE_TYPES),
                    translation_key="device_type",
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            ),
            field("category", "other"): selector.SelectSelector(selector.SelectSelectorConfig(
                options=[*DEVICE_CATEGORIES, *([p["category"]] if p.get("category") and p["category"] not in DEVICE_CATEGORIES else [])],
                translation_key="device_category", mode=selector.SelectSelectorMode.DROPDOWN,
            )),
            field("watts", 2000): number(1, 100000),
            field("minutes", 30): number(1, 360),
            field("priority", 10): number(1, 100),
            field("source", "ha_entity"): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=list(DEVICE_SOURCES), translation_key="device_source",
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            ),
            field("max_age_s", DEVICE_MAX_AGE_S): number(10, 3600),
        }
        for key, domains in DEVICE_CHANNEL_DOMAINS.items():
            schema[optional(key)] = selector.EntitySelector(
                selector.EntitySelectorConfig(domain=sorted(domains))
            )
        for key in DEVICE_VALUE_FIELDS:
            schema[optional(key)] = str
        if show_boiler_fields:
            schema.update({
                optional("temperature_sensor"): sensor,
                optional("target_temperature"): number(30, 75),
                optional("summer_watts"): number(1, 100000),
                optional("summer_minutes"): number(1, 360),
                optional("winter_watts"): number(1, 100000),
                optional("winter_minutes"): number(1, 360),
            })
        return vol.Schema(schema)

    def _connection_errors(self, connection, previous):
        registry = entity_registry.async_get(self.hass)
        errors = {}
        for key in DEVICE_CHANNEL_DOMAINS:
            entity = connection.get(key)
            if not entity:
                continue
            if connection["source"] == previous.get("source") and entity == previous.get(key):
                continue
            registered = registry.async_get(entity)
            state = self.hass.states.get(entity)
            if not source_matches(registered, connection["source"]) or (registered is None and state is None):
                errors[key] = "invalid_device_entity"
            elif key == "power_sensor" and not power_metadata_valid(state):
                errors[key] = "invalid_device_power"
        if (
            connection.get("control_entity")
            and any(connection.get(key) != previous.get(key) for key in ("source", "control_entity", "feedback_sensor"))
            and not switch_binding(connection, registry.async_get)
        ):
            errors["control_entity"] = "invalid_device_feedback"
        return errors

    def _start_device_draft(self, old=None):
        self._device_operation = uuid4().hex
        self._device_original = old
        self._device_uuid = old["id"] if old else uuid4().hex
        self._device_assignment = current_assignment(self.config_entry, self._device_uuid)
        self._device_values = dict(old or {})
        connection = (old or {}).get("connection")
        if isinstance(connection, dict):
            self._device_values.update(connection)
        for key in DEVICE_VALUE_FIELDS:
            if isinstance(self._device_values.get(key), list):
                self._device_values[key] = ", ".join(self._device_values[key])

    def _device_stage(self, stage, names, errors=None):
        values = self._device_values
        boiler = values.get("device_type") == "boiler" or values.get("category") == "hot_water"
        schema = self._schema(values, boiler).schema
        fields = {}
        for key, validator in schema.items():
            name = key.schema
            if name in names:
                value = values.get(name)
                if value is None and name in {"device_type", "category", "watts", "minutes", "priority", "source", "max_age_s"}:
                    value = {"device_type": "generic", "category": "other", "watts": 2000, "minutes": 30,
                             "priority": 10, "source": "ha_entity", "max_age_s": DEVICE_MAX_AGE_S}[name]
                marker = vol.Optional(name, description={"suggested_value": value}) if value is not None else vol.Optional(name)
                fields[marker] = validator
        if stage != "device_details":
            fields[vol.Optional("action", default="continue")] = selector.SelectSelector(selector.SelectSelectorConfig(
                options=["continue", "back"], translation_key="profile_draft_action", mode=selector.SelectSelectorMode.DROPDOWN,
            ))
        removable = [name for name in names if values.get(name) and name not in {
            "name", "category", "device_type", "watts", "minutes", "priority", "max_age_s", "source", "power_sensor",
        }]
        if removable and stage == "device_advanced":
            fields[vol.Optional("clear_fields")] = selector.SelectSelector(selector.SelectSelectorConfig(
                options=sorted(removable), multiple=True, mode=selector.SelectSelectorMode.DROPDOWN,
            ))
        return self.async_show_form(step_id=stage, data_schema=vol.Schema(fields), errors=errors or {})

    def _apply_device_fields(self, submitted, fields):
        self._device_values.update({name: submitted[name] for name in fields if name in submitted})
        for name in submitted.get("clear_fields", []):
            if name in fields and name not in {"priority", "source", "max_age_s", "power_sensor"}:
                self._device_values.pop(name, None)

    async def async_step_add(self, user_input=None):
        self._start_device_draft()
        return await self.async_step_device_details(user_input)

    async def async_step_device_details(self, user_input=None):
        names = ("name", "device_type", "category")
        errors = {}
        if user_input is not None:
            self._apply_device_fields(user_input, names)
            values = self._device_values
            if not isinstance(values.get("name"), str) or not 1 <= len(values["name"].strip()) <= 80:
                errors["name"] = "invalid_profile"
            values.setdefault("device_type", "generic")
            values.setdefault("category", "other")
            if values["device_type"] not in DEVICE_TYPES:
                errors["device_type"] = "invalid_profile"
            old_category = (self._device_original or {}).get("category")
            if values["category"] not in DEVICE_CATEGORIES and values["category"] != old_category:
                errors["category"] = "invalid_profile"
            if not errors:
                return await self.async_step_device_measurement()
        return self._device_stage("device_details", names, errors)

    async def async_step_device_measurement(self, user_input=None):
        names = ("power_sensor", "watts", "minutes")
        errors = {}
        if user_input is not None:
            self._apply_device_fields(user_input, names)
            if user_input.get("action") == "back":
                return await self.async_step_device_details()
            values = self._device_values
            values.setdefault("watts", 2000)
            values.setdefault("minutes", 30)
            if not values.get("power_sensor") and self._device_original is None:
                errors["power_sensor"] = "missing_device_power"
            try:
                profile({key: value for key, value in values.items() if key != "source"} | {
                    "priority": values.get("priority", 10)
                }, self._device_uuid, legacy_category=(self._device_original or {}).get("category"))
            except (TypeError, ValueError, OverflowError):
                errors["base"] = "invalid_profile"
            if not errors:
                if self._expert() or values["device_type"] == "boiler":
                    return await self.async_step_device_advanced()
                return await self._prepare_device_review("device_measurement", names)
        return self._device_stage("device_measurement", names, errors)

    async def async_step_device_advanced(self, user_input=None):
        values = self._device_values
        names = ("priority", "source", "max_age_s", "availability_sensor", "status_sensor",
                 "status_values", "idle_status_values", "mode_sensor", "mode_values", "control_entity", "feedback_sensor")
        if values.get("device_type") == "boiler" or values.get("category") == "hot_water":
            names += ("temperature_sensor", "target_temperature", "summer_watts", "summer_minutes", "winter_watts", "winter_minutes")
        if user_input is not None:
            self._apply_device_fields(user_input, names)
            if user_input.get("action") == "back":
                return await self.async_step_device_measurement()
            return await self._prepare_device_review("device_advanced", names)
        return self._device_stage("device_advanced", names)

    async def _prepare_device_review(self, step, names):
        values = dict(self._device_values)
        old = self._device_original
        previous = (old or {}).get("connection", old or {})
        try:
            if old and "connection" in old and (
                not isinstance(previous, dict) or previous.get("version") != DEVICE_PROFILE_VERSION
            ):
                raise ValueError("unsupported_device_profile")
            values.setdefault("priority", 10)
            values.setdefault("max_age_s", DEVICE_MAX_AGE_S)
            if (old is None or "connection" in old
                    or any(values.get(key) != previous.get(key) for key in DEVICE_CHANNEL_DOMAINS)
                    or any(values.get(key) for key in DEVICE_VALUE_FIELDS)
                    or values.get("source", "ha_entity") != "ha_entity"
                    or values["max_age_s"] != DEVICE_MAX_AGE_S):
                values.setdefault("source", "ha_entity")
            else:
                values.pop("source", None)
            updated = profile(values, self._device_uuid, legacy_category=(old or {}).get("category"))
            known = {"id", "name", "device_type", "category", "watts", "minutes", "priority", "connection",
                     *DEVICE_CHANNEL_DOMAINS, "temperature_sensor", "target_temperature", "summer_watts",
                     "summer_minutes", "winter_watts", "winter_minutes"}
            updated = {**{k: v for k, v in (old or {}).items() if k not in known}, **updated}
            if "connection" in updated:
                known_connection = {"version", "source", "control_mode", "max_age_s",
                                    *DEVICE_CHANNEL_DOMAINS, *DEVICE_VALUE_FIELDS}
                if old and "connection" in old:
                    updated["connection"] = {
                        **{key: value for key, value in previous.items() if key not in known_connection},
                        **updated["connection"],
                    }
                errors = self._connection_errors(updated["connection"], previous)
                if errors:
                    return self._device_stage(step, names, {
                        (name if name in names else "base"): reason for name, reason in errors.items()
                    })
        except (ValueError, KeyError, TypeError, OverflowError) as exc:
            reason = str(exc)
            known_errors = {"unsupported_device_profile", "invalid_device_source", "invalid_device_timeout",
                            "invalid_device_entity", "missing_device_power", "missing_device_feedback", "invalid_device_values"}
            return self._device_stage(step, names, {"base": reason if reason in known_errors else "invalid_profile"})
        self._review_back = step
        self._device_draft = (self._device_operation, old, updated)
        return await self.async_step_review_device()

    def _choose(self, step):
        profiles = self._profiles()
        names = Counter(p["name"].casefold() for p in profiles)
        choices = {
            p["id"]: (f'{p["name"]} ({p["id"]})'
                      if names[p["name"].casefold()] > 1 else p["name"])
            for p in profiles
        }
        return self.async_show_form(
            step_id=step, data_schema=vol.Schema({vol.Required("device"): vol.In(choices)})
        )

    async def async_step_edit(self,user_input=None):
        if user_input is None:
            return self._choose('edit')
        old = next((p for p in self._profiles() if p["id"] == user_input["device"]), None)
        if old is None:
            return self.async_abort(reason="device_missing")
        self._start_device_draft(old)
        return await self.async_step_edit_profile()

    async def async_step_edit_profile(self, user_input=None):
        return await self.async_step_device_details(user_input)

    async def async_step_remove(self,user_input=None):
        if user_input is None:
            return self._choose("remove")
        profile = next((p for p in self._profiles() if p["id"] == user_input["device"]), None)
        if profile is None:
            return self.async_abort(reason="device_missing")
        self._review_back = "remove"
        self._device_assignment = current_assignment(self.config_entry, profile["id"])
        self._device_draft = (uuid4().hex, profile, None)
        return await self.async_step_review_device()

    def _validate_profile_commit(self, candidate, old):
        if "connection" not in candidate:
            return
        previous = (old or {}).get("connection", old or {})
        errors = self._connection_errors(candidate["connection"], previous)
        if errors:
            raise OptionsConflict(next(iter(errors.values())))

    async def async_step_review_device(self, user_input=None):
        operation, old, candidate = self._device_draft
        item = candidate or old
        view = await live_quota(self.hass)
        errors = {}
        if user_input is not None:
            action = user_input["action"]
            if action == "back":
                return await getattr(self, "async_step_" + self._review_back)()
            try:
                await write_profile(
                    self.hass, self.config_entry, operation=operation, profile_id=item["id"],
                    expected=old, candidate=candidate, choice=user_input.get("identity") or None,
                    expected_assignment=self._device_assignment, registry_get=entity_registry.async_get(self.hass).async_get, validate=self._validate_profile_commit,
                )
            except OptionsConflict as exc:
                errors["base"] = str(exc)
            else:
                return await self.async_step_options_saved()
        fields = {vol.Required("action", default="save"): selector.SelectSelector(selector.SelectSelectorConfig(
            options=["save", "back"], translation_key="profile_review_action", mode=selector.SelectSelectorMode.DROPDOWN,
        ))}
        if candidate is not None:
            fields[vol.Optional("identity")] = selector.SelectSelector(selector.SelectSelectorConfig(
                options=["new", *view.confirmed], translation_key="profile_identity",
                mode=selector.SelectSelectorMode.DROPDOWN,
            ))
        return self.async_show_form(step_id="review_device", data_schema=vol.Schema(fields), errors=errors,
                                    description_placeholders={
                                        "name": item["name"], "used": str(len(view.confirmed)), "limit": str(view.limit),
                                        "free": str(view.free) if view.free is not None else "?",
                                        "power": str(item.get("power_sensor") or "-"),
                                        "watts": str(item["watts"]), "minutes": str(item["minutes"]),
                                    })

    def _remember_options(self, step, user_input):
        if user_input is None:
            self._options_draft = (step, dict(self.config_entry.options))

    async def _energy_save(self, updates, *, fresh=False):
        expected = getattr(self, "_options_draft", (None, None))[1]
        try:
            await write_options(self.hass, self.config_entry, updates, expected=None if fresh else expected)
        except OptionsConflict as exc:
            return self.async_abort(reason=str(exc))
        return await self.async_step_options_saved()

    async def async_step_options_saved(self, user_input=None):
        if user_input is not None:
            return await self._return_to_section()
        return self.async_show_form(step_id="options_saved", data_schema=vol.Schema({}))

    @staticmethod
    def _entity_field(options, key):
        selected = options.get(key)
        if selected:
            return vol.Optional(key, description={"suggested_value": selected})
        return vol.Optional(key)

    async def async_step_pv(self, user_input=None):
        self._remember_options("pv", user_input)
        options = self.config_entry.options
        if user_input is not None:
            return await self._energy_save({
                "pv_enabled": user_input["pv_enabled"],
                "pv_power_entity": user_input.get("pv_power_entity"),
                "house_power_entity": user_input.get("house_power_entity"),
            })
        ent = selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor"))
        return self.async_show_form(step_id="pv", data_schema=vol.Schema({
            vol.Required("pv_enabled", default=options.get("pv_enabled", False)): bool,
            self._entity_field(options, "pv_power_entity"): ent,
            self._entity_field(options, "house_power_entity"): ent,
        }))

    async def async_step_pv_forecast(self, user_input=None):
        self._remember_options("pv_forecast", user_input)
        options = self.config_entry.options
        if user_input is not None:
            config_id = str(user_input.get("forecast_config_entry", "")).strip()
            if user_input["forecast_enabled"] and not config_id:
                return self.async_show_form(
                    step_id="pv_forecast", data_schema=self._forecast_schema(user_input),
                    errors={"base": "missing_forecast_entry"},
                )
            return await self._energy_save({
                "forecast_enabled": user_input["forecast_enabled"],
                "forecast_provider": "forecast_solar",
                "forecast_config_entry": config_id,
            })
        return self.async_show_form(
            step_id="pv_forecast", data_schema=self._forecast_schema(options)
        )

    @staticmethod
    def _forecast_schema(values):
        return vol.Schema({
            vol.Required("forecast_enabled", default=values.get("forecast_enabled", False)): bool,
            vol.Optional("forecast_config_entry", default=values.get("forecast_config_entry", "")): str,
        })

    async def async_step_battery(self, user_input=None):
        self._remember_options("battery", user_input)
        options = self.config_entry.options
        if user_input is not None:
            if user_input["battery_enabled"] and (
                not user_input.get("battery_soc_entity")
                or not user_input.get("battery_power_entity")
            ):
                return self.async_show_form(
                    step_id="battery", data_schema=self._battery_schema(user_input),
                    errors={"base": "missing_battery_sensor"},
                )
            return await self._energy_save({
                "battery_enabled": user_input["battery_enabled"],
                "battery_soc_entity": user_input.get("battery_soc_entity"),
                "battery_power_entity": user_input.get("battery_power_entity"),
                "battery_capacity_kwh": user_input["battery_capacity_kwh"],
                "battery_reserve_pct": user_input["battery_reserve_pct"],
                "battery_positive_is_charging": user_input["battery_positive_is_charging"],
            })
        return self.async_show_form(
            step_id="battery", data_schema=self._battery_schema(options)
        )

    def _battery_schema(self, values):
        ent = selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor"))
        number = lambda low, high, step: selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=low, max=high, step=step,
                mode=selector.NumberSelectorMode.BOX,
            )
        )
        return vol.Schema({
            vol.Required("battery_enabled", default=values.get("battery_enabled", False)): bool,
            self._entity_field(values, "battery_soc_entity"): ent,
            self._entity_field(values, "battery_power_entity"): ent,
            vol.Required("battery_capacity_kwh", default=values.get("battery_capacity_kwh", 10)): number(0.1, 500, 0.1),
            vol.Required("battery_reserve_pct", default=values.get("battery_reserve_pct", 50)): number(0, 100, 1),
            vol.Required("battery_positive_is_charging", default=values.get("battery_positive_is_charging", True)): bool,
        })

    async def async_step_precision(self, user_input=None):
        self._remember_options("precision", user_input)
        from .precision_reporting import parse_cutover

        options = self.config_entry.options
        errors = {}
        if user_input is not None:
            cutover = user_input.get("precision_cost_cutover", "").strip()
            if user_input.get("precision_planning") and not user_input["precision_display"]:
                errors["precision_planning"] = "precision_requires_display"
            if cutover:
                try:
                    cutover = parse_cutover(cutover).isoformat()
                except (ValueError, TypeError):
                    errors["precision_cost_cutover"] = "invalid_precision_cutover"
            if not errors:
                return await self._energy_save({
                    "precision_display": user_input["precision_display"],
                    "precision_planning": user_input.get("precision_planning", False),
                    "precision_cost_cutover": cutover,
                    "precision_demand_eur_per_kw": user_input.get("precision_demand_eur_per_kw"),
                })
        demand = vol.Optional("precision_demand_eur_per_kw")
        if options.get("precision_demand_eur_per_kw") is not None:
            demand = vol.Optional("precision_demand_eur_per_kw", default=options["precision_demand_eur_per_kw"])
        return self.async_show_form(step_id="precision", data_schema=vol.Schema({
            vol.Required("precision_display", default=options.get("precision_display", False)): bool,
            vol.Required("precision_planning", default=options.get("precision_planning", False)): bool,
            vol.Optional("precision_cost_cutover", default=options.get("precision_cost_cutover", "")): str,
            demand: selector.NumberSelector(selector.NumberSelectorConfig(
                min=0, max=10_000, step=0.01, mode=selector.NumberSelectorMode.BOX,
            )),
        }), errors=errors)

    async def async_step_optimization(self, user_input=None):
        self._remember_options("optimization", user_input)
        options = self.config_entry.options
        horizon = options.get("planning_horizon_hours", DEFAULT_HORIZON_HOURS)
        errors = {}
        if user_input is not None and (
            not float(user_input["planning_horizon_hours"]).is_integer()
            or not 1 <= user_input["planning_horizon_hours"] <= MAX_HORIZON_HOURS
        ):
            errors["planning_horizon_hours"] = "invalid_planning_horizon"
        if user_input is not None and not errors:
            return await self._energy_save({
                "optimization_strategy": user_input["optimization_strategy"],
                "planning_backend": user_input.get("planning_backend", options.get("planning_backend", "heuristic")),
                "approval_simulation": user_input.get("approval_simulation", options.get("approval_simulation", False)),
                "optimization_reserve_w": user_input["optimization_reserve_w"],
                "grid_limit_kw": user_input["grid_limit_kw"],
                "planning_horizon_hours": int(user_input["planning_horizon_hours"]),
                "washer_power_entity": user_input.get("washer_power_entity"),
                "boiler_mode_entity": user_input.get("boiler_mode_entity"),
            })
        ent = selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor"))
        number = selector.NumberSelector(selector.NumberSelectorConfig(
            min=0, max=5000, step=50, mode=selector.NumberSelectorMode.BOX
        ))
        return self.async_show_form(step_id="optimization", data_schema=vol.Schema({
            vol.Required("approval_simulation", default=options.get("approval_simulation", False)): bool,
            vol.Required("planning_backend", default=options.get("planning_backend", "heuristic")):
                selector.SelectSelector(selector.SelectSelectorConfig(
                    options=["heuristic", "milp"], translation_key="planning_backend",
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )),
            vol.Required("optimization_strategy", default=options.get("optimization_strategy", "balanced")):
                selector.SelectSelector(selector.SelectSelectorConfig(
                    options=["balanced", "pv_priority", "peak_priority"],
                    translation_key="optimization_strategy",
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )),
            vol.Required("optimization_reserve_w", default=options.get("optimization_reserve_w", 200)): number,
            vol.Required("grid_limit_kw", default=options.get("grid_limit_kw", 5.0)):
                selector.NumberSelector(selector.NumberSelectorConfig(min=0.1, max=100, step=0.1, mode=selector.NumberSelectorMode.BOX)),
            vol.Required("planning_horizon_hours", default=horizon):
                selector.NumberSelector(selector.NumberSelectorConfig(
                    min=1, max=MAX_HORIZON_HOURS, step=1, mode=selector.NumberSelectorMode.BOX,
                )),
            self._entity_field(options, "washer_power_entity"): ent,
            self._entity_field(options, "boiler_mode_entity"): ent,
        }), errors=errors)

    async def async_step_tariffs(self, user_input=None):
        self._remember_options("tariffs", user_input)
        from .tariffs import tariff_settings
        current = tariff_settings(self.config_entry.options)
        if user_input is not None:
            try:
                from datetime import date
                date.fromisoformat(user_input["export_fee_from"])
                tariff_settings({**self.config_entry.options, **{"tariff_" + key: value for key, value in user_input.items()}})
            except (ValueError, TypeError, OverflowError):
                return self.async_show_form(step_id="tariffs", data_schema=self._tariff_schema(current), errors={"base": "invalid_tariff"})
            return await self._energy_save({"tariff_" + key: value for key, value in user_input.items()})
        return self.async_show_form(step_id="tariffs", data_schema=self._tariff_schema(current))

    async def async_step_mobile_notifications(self, user_input=None):
        self._remember_options("mobile_notifications", user_input)
        from .approval_portal import KEY
        from .mobile_notifications import recipient, recipient_any, recipients, recipients_any

        options = self.config_entry.options
        saved = options.get(MOBILE_OPTION)
        saved = saved if isinstance(saved, dict) else {}
        expert = options.get("interface_mode", "expert") == "expert"
        profiles = options.get("devices", [])
        profile_ids = {profile["id"] for profile in profiles}
        errors = {}
        if user_input is not None:
            if not user_input["enabled"]:
                return await self._energy_save({MOBILE_OPTION: None})
            endpoint = await recipient(self.hass, user_input.get("recipient"))
            if endpoint is None:
                errors["recipient"] = "mobile_recipient_unavailable"
            else:
                def update(current):
                    if current.get("interface_mode") != options.get("interface_mode"):
                        raise OptionsConflict("options_changed")
                    current_settings = current.get(MOBILE_OPTION)
                    current_settings = current_settings if isinstance(current_settings, dict) else {}
                    visible = {"recipient", "devices", "categories", "private", "language", "finished", "finished_recipients"}
                    if expert:
                        visible.update({"interval", "maximum", "period", "lifetime", "quiet_start",
                                        "quiet_end", "minimum_savings"})
                    draft = getattr(self, "_options_draft", (None, options))[1] or options
                    shown = draft.get(MOBILE_OPTION) or {}
                    if any(shown.get(key) != current_settings.get(key) for key in visible):
                        raise OptionsConflict("options_changed")
                    settings = {**current_settings, **{key: user_input[key] for key in visible if key in user_input},
                                "user": endpoint[0]}
                    try:
                        policy = Policy.parse(settings)
                        if not set(policy.devices) <= {profile["id"] for profile in current.get("devices", [])}:
                            raise ValueError("unknown_profile")
                    except (ValueError, KeyError, TypeError, OverflowError) as exc:
                        raise OptionsConflict("invalid_mobile_policy") from exc
                    return {MOBILE_OPTION: settings}

                return await self._energy_save(update, fresh=True)

        def select(values, key=None, multiple=False):
            return selector.SelectSelector(selector.SelectSelectorConfig(
                options=values, multiple=multiple,
                mode=selector.SelectSelectorMode.DROPDOWN,
                **({"translation_key": key} if key is not None else {}),
            ))

        endpoints = await recipients(self.hass)
        known = {row["value"] for row in endpoints}
        any_endpoints = await recipients_any(self.hass)
        any_known = {row["value"] for row in any_endpoints}
        recipient_key = (vol.Optional("recipient", default=saved["recipient"])
                         if saved.get("recipient") in known else vol.Optional("recipient"))
        fields = {
            vol.Required("enabled", default=bool(saved)): bool,
            recipient_key: select(endpoints),
            vol.Optional("devices", default=[key for key in saved.get("devices", []) if key in profile_ids]):
                select([{"value": profile["id"], "label": profile["name"]} for profile in profiles], multiple=True),
            vol.Optional("categories", default=saved.get("categories", [])):
                select(list(MOBILE_TYPES), "device_type", multiple=True),
            vol.Required("private", default=saved.get("private", True)): bool,
            vol.Required("language", default=saved.get("language", "de")): select(["de", "en"], "mobile_language"),
            vol.Required("finished", default=bool(saved.get("finished", True))): bool,
            vol.Optional("finished_recipients", default=[key for key in saved.get("finished_recipients", []) if key in any_known]):
                select(any_endpoints, multiple=True),
        }
        if expert:
            for key, default, low, high in (("interval", 30, 15, 1440), ("maximum", 4, 1, 12),
                                            ("period", 360, 60, 1440), ("lifetime", 120, 30, 300)):
                fields[vol.Required(key, default=saved.get(key, default))] = vol.All(
                    vol.Coerce(int), vol.Range(min=low, max=high),
                )
            fields.update({
                vol.Optional("quiet_start", default=saved.get("quiet_start", "")): str,
                vol.Optional("quiet_end", default=saved.get("quiet_end", "")): str,
                vol.Optional("minimum_savings", default=saved.get("minimum_savings", 0.)):
                    vol.All(vol.Coerce(float), vol.Range(min=0, max=100)),
            })
        owner = self.hass.data.get(KEY)
        mobile = owner.mobile if owner is not None else None
        status = mobile.status.get(self.config_entry.entry_id) if expert and mobile is not None else None
        return self.async_show_form(step_id="mobile_notifications", data_schema=vol.Schema(fields), errors=errors,
                                    description_placeholders={"status": status or "—"})

    async def async_step_grid_tariff(self, user_input=None):
        self._remember_options("grid_tariff", user_input)
        options = self.config_entry.options
        expert = options.get("interface_mode", "expert") == "expert"
        rows = options.get(HISTORY, ())
        last = rows[-1] if isinstance(rows, (list, tuple)) and rows and isinstance(rows[-1], dict) else {}
        errors = {}
        if user_input is not None:
            if not user_input["enabled"]:
                return await self._energy_save({ENABLED: False})
            def update(current):
                try:
                    if current.get("interface_mode") != options.get("interface_mode"):
                        raise OptionsConflict("options_changed")
                    history = current.get(HISTORY, ())
                    latest = history[-1] if history and isinstance(history[-1], dict) else {}
                    fields = user_input
                    if not expert:
                        fields = {
                            **latest.get("prices", {}),
                            **{key: latest[key] for key in ("level", "agreed_kw", "flexible_kw", "small_unmetered_kw",
                                                            "source", "legal_basis", "tax_included", "vat_percent",
                                                            "peak_shaving", "optimize", "comparison_peak_kw")
                               if key in latest},
                            "peak_history": json.dumps(latest.get("peak_history", {})),
                            **user_input,
                        }
                    record = build_record(fields, current, datetime.now(timezone.utc), self.hass.config.time_zone)
                    updates = {ENABLED: True, HISTORY: append(current, record),
                               "grid_tariff_simulation": record["price_source"] == "draft"}
                    if expert and "grid_limit_kw" in fields:
                        limit = float(fields["grid_limit_kw"])
                        if not isfinite(limit) or not 0.1 <= limit <= 100:
                            raise ValueError("invalid_grid_limit")
                        draft = getattr(self, "_options_draft", (None, options))[1] or options
                        if current.get("grid_limit_kw") != draft.get("grid_limit_kw"):
                            raise OptionsConflict("options_changed")
                        updates["grid_limit_kw"] = limit
                    return updates
                except OptionsConflict:
                    raise
                except (ValueError, TypeError, KeyError, AttributeError, ArithmeticError) as exc:
                    raise OptionsConflict("invalid_grid_tariff") from exc

            return await self._energy_save(update, fresh=True)

        def choice(key, values):
            return selector.SelectSelector(selector.SelectSelectorConfig(
                options=list(values), translation_key=key, mode=selector.SelectSelectorMode.DROPDOWN,
            ))

        fields = {
            vol.Required("enabled", default=options.get(ENABLED, False)): bool,
            vol.Required("rulebook", default=last.get("rulebook", "manual")):
                choice("grid_rulebook", ("manual", "austria_2027")),
            vol.Required("area", default=last.get("area", "")): str,
            vol.Required("connection", default=last.get("connection", "legacy_unmetered")):
                choice("grid_connection", CONNECTIONS),
            vol.Required("price_source", default=last.get("price_source", "legacy")):
                choice("grid_price_source", ("legacy", "manual", "draft", "published")),
            vol.Required("timed_work", default=last.get("timed_work", False)): bool,
            vol.Optional("regular_from", default=last.get("regular_from") or ""): str,
        }
        price_keys = PRICE_UNITS if expert else (
            "work", "snap", "winap", "work_transition", "snap_transition", "winap_transition",
            "demand", "demand_above_10", "demand_transition", "flat", "export",
        )
        fields.update({vol.Optional(key, default=last.get("prices", {}).get(key, "")): str for key in price_keys})
        if expert:
            fields.update({
                vol.Required("level", default=last.get("level", 7)): vol.All(vol.Coerce(int), vol.Range(min=1, max=7)),
                vol.Optional("agreed_kw", default=last.get("agreed_kw") or ""): str,
                vol.Optional("flexible_kw", default=last.get("flexible_kw") or ""): str,
                vol.Optional("small_unmetered_kw", default=last.get("small_unmetered_kw") or ""): str,
                vol.Optional("comparison_peak_kw", default=last.get("comparison_peak_kw") or ""): str,
                vol.Optional("valid_from", default=""): str,
                vol.Optional("valid_to", default=""): str,
                vol.Optional("source", default=last.get("source", "")): str,
                vol.Optional("legal_basis", default=last.get("legal_basis", "")): str,
                vol.Optional("vat_percent", default=last.get("vat_percent", "20")): str,
                vol.Required("tax_included", default=last.get("tax_included", False)): bool,
                vol.Optional("peak_history", default=json.dumps(last.get("peak_history", {}))): str,
                vol.Required("peak_shaving", default=last.get("peak_shaving", True)): bool,
                vol.Required("optimize", default=last.get("optimize", False)): bool,
                vol.Optional("grid_limit_kw", description={"suggested_value": options.get("grid_limit_kw", 5.0)}):
                    vol.All(vol.Coerce(float), vol.Range(min=0.1, max=100)),
            })
        return self.async_show_form(step_id="grid_tariff", data_schema=vol.Schema(fields), errors=errors)

    @staticmethod
    def _tariff_schema(current):
        number = selector.NumberSelector(selector.NumberSelectorConfig(
            min=0, max=10000, step=0.001,
            mode=selector.NumberSelectorMode.BOX,
        ))
        schema = {
            vol.Required(key, default=value): number
            for key, value in current.items() if key != "export_fee_from"
        }
        schema[vol.Required("export_fee_from", default=current["export_fee_from"])] = str
        return vol.Schema(schema)
