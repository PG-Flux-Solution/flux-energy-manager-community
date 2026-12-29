# Use Flux Energy Manager 1.4.3-rc.2

[Deutsch](../de/USAGE-1.4.3.md) · [Installation](INSTALLATION-1.4.3.md)

## Setup and diagnostics

- **Grid power** uses watts, positive for import and negative for export. Compare both operating states before confirming the assignment.
- **Meters** use cumulative kilowatt-hours. Use separate import and export meters. An export meter is optional for setup, while the existing cost sensor needs both meters.
- **Solar PV and battery** are optional. For PV, select generation power and household consumption power if available. For the battery, check state of charge as a percentage, power in watts, capacity in kWh, minimum reserve and charging sign.
- **Simple** guides you through grid, PV and battery setup. **Expert** also shows device profiles, meter options, the planning strategy, grid limit, tariffs and Precision. **Switch configuration mode** in the integration options preserves saved settings.
- **Measurement diagnostics** shows data quality and the reason for a warning. For missing readings, check source entity availability, units, power sign and freshness first. A missing or blocked recommendation can also indicate insufficient grid reserve or unverified device state.

## Recommendations, Precision and costs

Device profiles read HA entities, including measurements or states provided by existing MQTT or Modbus integrations. Set an appropriate grid limit and reserve under **Optimization strategy**. The heuristic suggests time windows using the available data. Recommendations are estimates and are carried out manually. The optional approval simulation panel is limited to admins. Open a new recommendation after expiry. Unresolved journal locks require verified independent state evidence.

Precision is off by default. In Expert mode, go to **Precision measurement** to enable its display and, if needed, Precision planning separately. Compare reported measurement quality and open meter deltas with the source. Missing measurements can create gaps. The cost preview requires a suitable UTC quarter-hour start and verified consumption data.

Use **Electricity tariffs** to set individual prices for the existing cost calculation. The **Grid tariff preview** can be enabled separately with a versioned profile. Use verified prices and contract details, especially for Austrian transition periods. Draft prices are for simulation. Use estimates and previews for comparison and refer to your network invoice for billing.

Mobile recommendations are disabled in this candidate. Saved recipient options do not send notifications. MILP stays disabled and heuristic planning remains available. [Qualification limits](../release/v1.4.3-phase-6d-release-preparation.md)

## Optional Flux dashboard

**Flux Energy Manager – Intelligent. Universal. Local.**

For a separate test dashboard, copy the supplied icon to the HA configuration at `www/flux-energy-manager/icon.png`. HA serves it at `/local/flux-energy-manager/icon.png`. Use this location only for non-sensitive images. Replace the two example sensor IDs in the [dashboard YAML](../../dashboards/branding-example.yaml) with your existing grid power and import meter entities. Paste the example into the raw configuration editor of a new dashboard or copy the picture and Markdown cards into a test view. Native cards follow your active HA theme. The cards do not run device actions.
