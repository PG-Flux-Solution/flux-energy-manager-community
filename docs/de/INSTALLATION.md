# Installationsanleitung

## Flux Energy Manager v1.2.1

Entwickelt von PG Flux Solution

**Smart Energy. Smarter Home.**

## Entwicklungsstatus

Version 1.2.1 befindet sich derzeit im Alltagstest.

Diese Version wurde für unsere Entwicklungsumgebung
erstellt und ist noch keine universelle Plug-and-Play-Lösung.

## Voraussetzungen

- Home Assistant
- YAML-Package-Unterstützung
- Huawei Solar Integration
- Kompatible Netzleistungs- und Energiesensoren
- Netzentgelt-Integration
- Shelly Integration
- Home Connect Integration
- Modbus Integration für die Boilersteuerung
- Home Assistant Companion App
- Bubble Card
- Card Mod

## Installation

### 1. Datensicherung

Erstelle vor der Installation ein vollständiges
Home-Assistant-Backup.

### 2. Package-Unterstützung

Aktiviere Packages in der configuration.yaml:

```yaml
homeassistant:
  packages: !include_dir_named packages
```

Falls bereits ein homeassistant-Abschnitt vorhanden ist,
muss die Konfiguration dort ergänzt werden.

### 3. Energy Manager Package

Kopiere packages/flux_energy_manager.yaml in den
Home-Assistant-Ordner config/packages.

Überprüfe alle Entitäten, Benachrichtigungsdienste
und Einstellungen der Boilersteuerung.

Installiere niemals mehrere Versionen des Packages
gleichzeitig.

### 4. Dashboard

Importiere dashboards/dashboard.yaml in Home Assistant.

Installiere zuvor die benötigten benutzerdefinierten
Dashboard-Karten.

### 5. Einstellungen

Importiere dashboards/settings.yaml als Dashboard-Ansicht.

### 6. Konfigurationsprüfung

Überprüfe die Home-Assistant-Konfiguration vor
einem Neustart auf Fehler.

### 7. Erste Inbetriebnahme

Lasse den Energy Manager deaktiviert und den
Testmodus aktiviert, bis alle Entitäten und
Abhängigkeiten überprüft wurden.

Die bestehende Saisonsteuerung des Boilers
bleibt weiterhin aktiv.

## Sicherheit

Waschmaschinen, Geschirrspüler und Trockner werden
durch Flux Energy Manager niemals automatisch gestartet.

Der Smart Advisor gibt ausschließlich Empfehlungen.

Die automatische Boilersteuerung erfordert eine
ausdrückliche Konfiguration und erfolgreiche Sicherheitstests.

## ⚠️ Package nicht unverändert aktivieren

Das Package ist für die Referenzinstallation konfiguriert
(Hans-Peter Plank, Bosch BW270, Hub `Bosch_BW270`, Unit 1).

**Vor der Installation in einer anderen Umgebung sind zwingend
zu prüfen:**

1. Boiler-Modbus-Befehle (Register, Werte, Hub, Unit-ID) —
   [Boiler-Modbus-Checkliste](../BOILER_MODBUS.md)
2. Alle externen Entitäten — [Entitäten-Register](../ENTITIES.md)
3. Bestands-Automatisierungen und Mobile-App-Dienste —
   [Testumgebungen](../test-environments/README.md)

## Bekannte Einschränkungen

- Installationsabhängige Entitäten
- Fest definierte Geräte
- Individuelle Benachrichtigungsempfänger
- Hardwarespezifische Boilersteuerung
- Manuelle YAML-Konfiguration

## Nächste Version

Version 1.3 ist nach erfolgreichem Abschluss
der Tests von Version 1.2.1 geplant.

## Entwickler

- Hans-Peter Plank
- Kevin Guttmann

PG Flux Solution
