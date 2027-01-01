
"""Read-only Flux integration."""

from homeassistant.const import Platform
from homeassistant.util import dt as dt_util

from .device_measurements import MQTT_RECOVERY_KEY, initialize_mqtt_evidence
from .device_quota import migrate_options, retire_entry
from .history_lifecycle import PROSPECTIVE, RUNTIME_KEY, async_entry_proof, async_history_runtime
from .identity_models import CatalogError


CAPTURE_KEY = "flux_precision_isolated_capture"


async def async_migrate_entry(hass, entry):
    """Persist a type once for each profile saved by the original config flow."""
    return await migrate_options(hass, entry)


async def async_setup_entry(hass, entry):
    initialize_mqtt_evidence(hass, dt_util.utcnow())
    fresh = entry.data.get(PROSPECTIVE) is True
    try:
        history = await async_history_runtime(hass, fresh=fresh)
    except (CatalogError, OSError):
        return False
    if fresh and history is None:
        return False
    if hass.http is not None:
        from .approval_portal import _authorized, async_prepare_panel

        await async_prepare_panel(hass)
        if history is not None and "websocket_api" in hass.config.components:
            from .history_admin import async_prepare_history_panel, register_history_command

            register_history_command(hass, history, _authorized)
            await async_prepare_history_panel(hass)
    if history is not None:
        try:
            await history.reconcile_missing(lambda alias: hass.config_entries.async_get_entry(alias) is not None)
            await history.attach(entry.entry_id, await async_entry_proof(hass, entry))
        except CatalogError:
            return False
    await hass.config_entries.async_forward_entry_setups(
        entry, [Platform.SENSOR]
    )
    entry.async_on_unload(entry.add_update_listener(_reload))
    if entry.options.get("approval_simulation"):
        from .approval_portal import async_attach

        await async_attach(hass, entry)
    from .program_finished import async_setup_program_finished

    async_setup_program_finished(hass)
    if entry.options.get("precision_display"):
        from .precision_display import async_enable_display

        await async_enable_display(hass, entry)
    elif (capture := hass.data.get(CAPTURE_KEY)) is not None:
        await capture.attach(entry.entry_id)
    return True


async def async_unload_entry(hass, entry):
    if "flux_approval_owner" in hass.data:
        from .approval_portal import async_detach

        await async_detach(hass, entry)
    coordinator = hass.data.pop("flux_milp_" + entry.entry_id, None)
    if coordinator is not None:
        await coordinator.close()
    plans = hass.data.get("flux_planning_coordinators", {})
    display = plans.get(entry.entry_id)
    if display is not None:
        await display.pause()
    unloaded = False
    try:
        unloaded = await hass.config_entries.async_unload_platforms(entry, [Platform.SENSOR])
    finally:
        if display is not None:
            if unloaded:
                await display.close()
                plans.pop(entry.entry_id)
            else:
                display.resume()
    if unloaded and (capture := hass.data.get(CAPTURE_KEY)) is not None:
        await capture.detach(entry.entry_id)
    if unloaded and (history := hass.data.get(RUNTIME_KEY)) is not None:
        await history.unregister(entry.entry_id)
        hass.data.pop("flux_month_history_" + entry.entry_id, None)
    if unloaded and not [e for e in hass.config_entries.async_entries("flux_energy_manager")
                         if e.entry_id != entry.entry_id]:
        from .program_finished import async_teardown_program_finished

        async_teardown_program_finished(hass)
    return unloaded


async def async_remove_entry(hass, entry):
    # HA normally unloads first. Also drain explicitly when removal follows a failed setup.
    if "flux_approval_owner" in hass.data:
        from .approval_portal import async_detach

        await async_detach(hass, entry)
    if (capture := hass.data.get(CAPTURE_KEY)) is not None:
        await capture.detach(entry.entry_id)
    if (history := await async_history_runtime(hass)) is not None:
        await history.detach(entry.entry_id)
    hass.data.get(MQTT_RECOVERY_KEY, {}).pop(entry.entry_id, None)
    await retire_entry(hass, entry)


async def _reload(hass, entry):
    await hass.config_entries.async_reload(entry.entry_id)
