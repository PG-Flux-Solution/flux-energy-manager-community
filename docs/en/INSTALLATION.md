# Installation Guide

## Flux Energy Manager v1.2.1

Developed by PG Flux Solution

**Smart Energy. Smarter Home.**

## Development Status

Version 1.2.1 is currently undergoing real-world testing.

This version is designed for our development environment
and is not yet a universal plug-and-play solution.

## Requirements

- Home Assistant
- YAML package support
- Huawei Solar integration
- Compatible grid power and energy sensors
- Netzentgelt integration
- Shelly integration
- Home Connect integration
- Modbus integration for boiler control
- Home Assistant Companion App
- Bubble Card
- Card Mod

## Installation

### 1. Backup

Create a complete Home Assistant backup before installation.

### 2. Package Support

Enable packages in configuration.yaml:

```yaml
homeassistant:
  packages: !include_dir_named packages
```

If a homeassistant section already exists, merge the
configuration instead of creating a duplicate section.

### 3. Energy Manager Package

Copy packages/flux_energy_manager.yaml into the
Home Assistant config/packages directory.

Review all entity IDs, notification services and
boiler control settings before activating the package.

Do not install multiple versions of the package.

### 4. Dashboard

Import dashboards/dashboard.yaml into Home Assistant.

Install the required custom dashboard cards first.

### 5. Settings

Import dashboards/settings.yaml as a dashboard view.

### 6. Configuration Check

Validate the Home Assistant configuration before restarting.

### 7. Initial Startup

Keep the Energy Manager disabled and test mode enabled
until all entities and dependencies have been verified.

Keep the existing seasonal boiler control active.

## Safety

Washing machines, dishwashers and dryers are never
started automatically by Flux Energy Manager.

The Smart Advisor provides recommendations only.

Automatic boiler control requires explicit configuration
and successful safety testing.

## ⚠️ Do Not Enable the Package Unmodified

The package is configured for the reference installation
(Hans-Peter Plank, Bosch BW270, hub `Bosch_BW270`, unit 1).

**Before installing in a different environment, you must verify:**

1. Boiler Modbus commands (register, values, hub, unit ID) —
   [Boiler Modbus Checklist](../BOILER_MODBUS.md)
2. All external entities — [Entity Registry](../ENTITIES.md)
3. Legacy automations and mobile-app services —
   [Test Environments](../test-environments/README.md)

## Known Limitations

- Installation-specific entity IDs
- Fixed device configuration
- Individual notification recipients
- Hardware-specific boiler control
- Manual YAML configuration

## Next Version

Version 1.3 is planned after successful testing of v1.2.1.

## Developers

- Hans-Peter Plank
- Kevin Guttmann

PG Flux Solution
