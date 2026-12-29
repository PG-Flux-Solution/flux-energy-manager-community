"""Shared, transactional guided forms for config and options flows."""
from math import isfinite

from .flow_schema import schema as vol
from homeassistant.helpers import selector

from .setup_sensors import sensor_value_ok, suggest_sensors


GRID = ("grid", "energy", "export_energy")
PV = ("pv_power_entity", "house_power_entity")
BATTERY = ("battery_soc_entity", "battery_power_entity")


class GuidedSetup:
    async def async_step_guided_grid(self, user_input=None):
        existing = self._guided_values()
        errors = {}
        if user_input is not None:
            errors = self._validate_sensors(user_input, existing, GRID, required=GRID[:2])
            if not user_input.get("confirm_grid"):
                errors["confirm_grid"] = "confirm_grid_sign"
            if user_input.get("energy") == user_input.get("export_energy"):
                errors["export_energy"] = "same_energy_meter"
            grid = user_input.get("grid")
            if grid and self._grid_in_use(grid):
                errors["grid"] = "grid_in_use"
            if not errors:
                self._guided_grid = {key: user_input.get(key) for key in GRID}
                return await self.async_step_guided_pv()
        schema = self._sensor_fields(GRID, existing, user_input, required=GRID[:2])
        schema[vol.Required("confirm_grid", default=False)] = bool
        return self._guided_form("guided_grid", schema, errors)

    async def async_step_guided_pv(self, user_input=None):
        existing = self._guided_values()
        values = existing if user_input is None else user_input
        errors = {}
        if user_input is not None:
            enabled = user_input["pv_enabled"]
            if enabled:
                errors = self._validate_sensors(user_input, existing, PV, required=PV[:1])
                errors.update(self._role_conflicts(user_input, PV, self._guided_grid))
                if any(user_input.get(key) != existing.get(key) for key in PV) and not user_input.get("confirm_pv"):
                    errors["confirm_pv"] = "confirm_pv_roles"
            if not errors:
                self._guided_pv = {"pv_enabled": enabled}
                if enabled:
                    self._guided_pv.update({key: user_input.get(key) for key in PV})
                return await self.async_step_guided_battery()
        schema = {vol.Required("pv_enabled", default=values.get("pv_enabled", False)): bool}
        schema.update(self._sensor_fields(PV, existing, user_input))
        schema[vol.Required("confirm_pv", default=False)] = bool
        return self._guided_form("guided_pv", schema, errors)

    async def async_step_guided_battery(self, user_input=None):
        existing = self._guided_values()
        values = existing if user_input is None else user_input
        errors = {}
        if user_input is not None:
            enabled = user_input["battery_enabled"]
            updates = {**self._guided_pv, "battery_enabled": enabled}
            if enabled:
                errors = self._validate_sensors(user_input, existing, BATTERY, required=BATTERY)
                pv = self._guided_pv if self._guided_pv["pv_enabled"] else {}
                errors.update(self._role_conflicts(user_input, BATTERY, {**self._guided_grid, **pv}))
                if not user_input.get("confirm_battery"):
                    errors["confirm_battery"] = "confirm_battery_sign"
                capacity = user_input.get("battery_capacity_kwh")
                if capacity is None or not isfinite(capacity) or not 0.1 <= capacity <= 500:
                    errors["battery_capacity_kwh"] = "invalid_capacity"
                updates.update({key: user_input.get(key) for key in (
                    *BATTERY, "battery_capacity_kwh", "battery_positive_is_charging",
                )})
            if not errors:
                return await self._finish_guided(self._guided_grid, updates)
        schema = {vol.Required("battery_enabled", default=values.get("battery_enabled", False)): bool}
        schema.update(self._sensor_fields(BATTERY, existing, user_input))
        capacity = values.get("battery_capacity_kwh")
        capacity_field = (
            vol.Optional("battery_capacity_kwh", description={"suggested_value": capacity})
            if capacity is not None else vol.Optional("battery_capacity_kwh")
        )
        schema[capacity_field] = vol.Coerce(float)
        schema[vol.Required("battery_positive_is_charging", default=values.get("battery_positive_is_charging", True))] = bool
        schema[vol.Required("confirm_battery", default=False)] = bool
        return self._guided_form("guided_battery", schema, errors)

    def _sensor_fields(self, roles, existing, submitted, *, required=()):
        if submitted is None:
            suggestions = suggest_sensors(self.hass.states.async_all("sensor"), roles)
            values = {key: existing.get(key) if key in existing else suggestions.get(key) for key in roles}
        else:
            values = submitted
        sensor = selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor"))
        schema = {}
        for key in roles:
            marker = vol.Required if key in required else vol.Optional
            entity = values.get(key)
            field = marker(key, description={"suggested_value": entity}) if entity else marker(key)
            schema[field] = sensor
        return schema

    def _validate_sensors(self, submitted, existing, roles, *, required):
        errors = {}
        for key in roles:
            entity = submitted.get(key)
            if not entity:
                if key in required:
                    errors[key] = "sensor_required"
            elif entity != existing.get(key) and not sensor_value_ok(self.hass.states.get(entity), key):
                errors[key] = "invalid_sensor"
        return errors

    @staticmethod
    def _role_conflicts(submitted, roles, earlier):
        selected = {key: submitted.get(key) for key in roles if submitted.get(key)}
        return {
            key: "sensor_role_conflict" for key, entity in selected.items()
            if entity in earlier.values() or list(selected.values()).count(entity) > 1
        }

    def _guided_form(self, step, schema, errors):
        return self.async_show_form(step_id=step, data_schema=vol.Schema(schema), errors=errors)
