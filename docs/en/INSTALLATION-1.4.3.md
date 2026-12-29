# Install Flux Energy Manager 1.4.3-rc.2

[Deutsch](../de/INSTALLATION-1.4.3.md) · [User guide](USAGE-1.4.3.md)

Use the local release candidate in an isolated Home Assistant test installation. The tested Core versions are 2026.2.3, 2026.10.4 and 2026.11.3. Start with synthetic sensors or an approved test copy. The native integration reads entities and produces recommendations. The approval panel simulates confirmations. Device dispatch, mobile delivery and MILP are disabled.

## New installation

1. Back up the test instance. Extract `flux_energy_manager-v1.4.3-rc.2.zip` to an empty directory. The archive contains `custom_components/flux_energy_manager/` with the manifest, Python modules, panel and translations.
2. Copy that integration folder into the test configuration's `custom_components/` directory. Check that the manifest is at `<HA configuration>/custom_components/flux_energy_manager/manifest.json`. Restart HA.
3. Open **Settings → Devices & services → Add integration → Flux Energy Manager**. Choose **Simple setup** for your first run. Follow the [user guide](USAGE-1.4.3.md) for units, sign conventions and diagnostics.
4. Check the integration version and data quality after startup. Compare grid power and meter readings with the selected source entities. Diagnostics identify missing or inconsistent data.

HACS uses the source tree under `custom_components/flux_energy_manager/`. The `hacs.json` metadata enables source-tree mode. Before manual testing, verify the ZIP SHA-256 against the acceptance section of the Phase 6e report. HACS listing, release downloads and Marketplace installation require separate qualification. [Phase 6e report](../release/v1.4.3-phase-6e-release-hardening.md#abschließende-rc2-abnahme) · [HACS requirements](https://hacs.dev/docs/publish/integration/) · [Home Assistant repository structure](https://contributors.home-assistant.io/marketplace/reference/repository-structure/)

## Upgrade from native v1.4.2

The tested v1.4.2 baseline is `8fd24e3`. Record the version actually running before upgrading so the backup can be matched to the right code.

Stop the test instance and take a consistent backup of the full configuration, including the integration code, `.storage`, entity and device registries, Recorder and Flux databases. Use the database's own backup procedure for an external Recorder. Record the selected entities, individual prices, grid limits, minimum state of charge, custom entity names and a sample of historical values. With HA stopped, replace the integration directory with the one from the ZIP and restart the same test configuration. The existing config entry is retained. Compare prices, IDs, history and data quality before changing options. Enable Precision and the tariff preview separately when needed.

The [older 1.2.1 YAML package](INSTALLATION.md) has its own installation path. When transitioning, use a separate test configuration and set up the native integration through the UI there.

## Restore or remove

### Checks for the hardened build

Search dashboards, templates and automations for `constant_load_scenario`, `economic`, `earliest_safe` and `economic_estimates`. For display and filtering, prefer `control == 'read_only'`, the sensor status and documented attribute paths. `model` remains `grid_limited_advisory`. `window_selection == 'earliest_safe'` means the reported recommendations use the earliest safe times in the evaluated plan. Other results can report `strategy_ranked` or `unavailable`. Use `planning_strategy` for the selected strategy. Forecast-based legacy comparisons are exposed as `economic_estimates`. Current planner estimates use `planning_economic_estimates`.

Try `{{ state_attr('sensor.flux_schedule', 'window_selection') == 'earliest_safe' }}` in the HA template editor. Substitute your existing entity ID and check the automation with an empty or unavailable attribute as well.

The sensor comparison includes device-class additions and before-and-after YAML templates for the boiler and costs. [Compatibility matrix](../release/v1.4.3-sensor-compatibility.md)

Before upgrading, verify the documented import counter step in kWh and the actual reporting cadence. Verify a complete quarter after restart. Legacy quarter closes remain estimates. Missing evidence can leave gaps. A late counter jump can add energy to `unallocated_kwh.import` or `unallocated_kwh.export`. These amounts have no assigned billing day or price.

Stop the test if measurement quality remains unknown, history disappears, entity IDs change, costs jump unexpectedly, or you see repeated `checkpoint_failed` or any `storage_load_failed` status. Changed costs are batched with a fixed 60-second checkpoint deadline. The integration verifies the result by reading it back. Storage errors, a busy runtime and power loss can delay or prevent the checkpoint.

If the cost store is corrupt or unexpectedly missing, shut down HA cleanly and keep the failed state and any `.corrupt.*` files separately. Restore the valid store for the same config entry from the pre-upgrade copy. Use the full configuration and Recorder backup if further discrepancies remain. Compare cost and history samples before resuming normal use.

### Missing cost store with no valid backup

1. Check your backups first. If the sensor reports `storage_load_failed` with reason `existing_cost_ledger_missing`, an administrator can confirm a new starting point for that config entry. This also covers older entries that never wrote a ledger. Use a valid backup for damaged stores.
2. In the template editor, get the ID with `{{ config_entry_id('sensor.flux_stromkosten') }}`, using your actual cost entity ID. Verify fresh, valid kWh readings from both configured cumulative counters.
3. As a signed-in administrator, run the action once in **Developer Tools → Actions**.

```yaml
action: flux_energy_manager.confirm_cost_baseline
data:
  entry_id: "<config entry ID>"
  confirmation: start_without_cost_history
```

4. Check `cost_recovery.earlier_costs: unknown` and the start timestamp on the cost sensor. Verify the next counter update. The store records the confirmation time and administrator account. Existing Recorder history keeps its entity ID. Variable costs start at the new baseline. Fixed-charge estimates start on that local calendar day. Keep storage files and the existing entity in place. If errors persist, stop testing and inspect the saved failure state.

To return to v1.4.2, restore the complete pre-upgrade copy into a separate test instance and retain the newer data and journal separately. Investigate unresolved journal entries or reservations before putting the restored instance into operation. The old code does not evaluate the new journal. [Tested recovery procedure](../release/v1.4.3-phase-6c-security-migration.md)

To uninstall, back up the test data first. Remove the Flux entry from **Devices & services**, stop HA, remove the Flux integration directory and restart HA. Retain backed-up stores and the journal if you need the history or audit records.

## Local branding preview

The separately named B2 preview ZIP includes `brand/icon.png` and `brand/icon@2x.png` within the integration folder. Home Assistant serves these files locally from 2026.3. On 2026.2.3 the integration can still be tested, with the original fallback branding. Use the preview only in an isolated test instance and retain the existing rollback procedure. [Branding B2 and distribution status](../development/v1.4.4-branding-b2.md)
