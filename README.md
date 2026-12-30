# Flux Energy Manager

[English](README.md) · [Deutsch](README.de.md)

<img src="custom_components/flux_energy_manager/brand/icon.png" alt="Flux Energy Manager" width="120">

**Flux Energy Manager – Intelligent. Universal. Local.**

Smart Energy Management for Home Assistant

![Version 1.1.0](https://img.shields.io/badge/version-1.0.0-blue)
![Status: Community Edition](https://img.shields.io/badge/status-Community%20Edition-green)
![Home Assistant custom integration](https://img.shields.io/badge/Home%20Assistant-custom%20integration-03A9F4?logo=homeassistant&logoColor=white)
![Languages: English and German](https://img.shields.io/badge/languages-EN%20%7C%20DE-teal)
[![hacs_badge](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://github.com/hacs/integration)

Flux Energy Manager is a custom Home Assistant integration by **PG Flux Solution**. It monitors quarter-hour grid demand, estimates electricity costs and suggests operating windows using the available measurements.

## Features and compatibility

- **In 1.0.0:** grid monitoring, data-quality diagnostics, solar- and battery-aware recommendations and cost previews.
- **Experimental opt-ins:** Precision measurement and planning, and the versioned grid tariff preview. The approval panel simulates confirmations. Device dispatch, mobile delivery and MILP are disabled.
- **Edition:** Community edition with up to ten managed logical consumers, free for private and commercial use, without online license validation, registration or mandatory telemetry.
- **Sources:** use existing Home Assistant entities for grid power and cumulative import. Solar and battery are optional. Export metering is needed for the existing cost sensor. Check units, direction and availability before confirming sources. [Configuration and user guide](docs/en/USAGE-1.4.3.md)

## Installation

**Via HACS (custom repository):** HACS → Integrations → three dots → *Custom repositories* →
URL `https://github.com/PG-Flux-Solution/flux-energy-manager-community` → category *Integration* →
search for "Flux Energy Manager" and install.

**Manual ZIP:** Install the release ZIP in an isolated Home Assistant instance. The integration minimum is **2026.2.3**. A package that includes the new local icons can display them from **2026.3**. [Install, update and restore](docs/en/INSTALLATION-1.4.3.md)

[Optional dashboard example](dashboards/branding-example.yaml) uses built-in cards and a local copy of the logo. Replace the two sample entity IDs before importing it. [Dashboard setup](docs/en/USAGE-1.4.3.md#optional-flux-dashboard)

## Local processing and privacy

Measurements and recommendations are processed in Home Assistant. Optional external sources such as Forecast.Solar may require network access. GitHub and catalog downloads are separate from local measurement processing. Remove private data from diagnostics before sharing.

## Project and contributions

**Development team:** Hans-Peter Plank & Kevin Guttmann – PG Flux Solution.

Released under the [MIT License](LICENSE). The PG Solution brand name and logo are not covered by the code license.

[Report an issue](https://github.com/PG-Flux-Solution/flux-energy-manager-community/issues)

## Documentation

- **Release 1.0.0** · [Installation and restore](docs/en/INSTALLATION-1.4.3.md) · [Configuration and use](docs/en/USAGE-1.4.3.md) · [Release notes](docs/release/v1.0.0-release-notes.md)
- **Changelog** · [CHANGELOG.md](CHANGELOG.md)

## Edition model

Flux Energy Manager is offered as a single Community
edition.

| Edition | Managed logical consumers |
|---------|---------------------------|
| Community | 10 |

The installation-wide number of managed logical
consumers is limited to ten.

Community is intended to be free for private and
commercial use. Mandatory online license validation,
product registration and product telemetry are
not required.

Technical safety, authorization and qualification
requirements remain unchanged.

This product decision does not constitute technical
deployment approval, a public license grant or
release authorization.

See the [binding edition decision](docs/licensing/v1.0.0-community-edition-decision.md).
