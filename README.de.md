# Flux Energy Manager

[English](README.md) · [Deutsch](README.de.md)

<img src="custom_components/flux_energy_manager/brand/icon.png" alt="Flux Energy Manager" width="120">

**Flux Energy Manager – Intelligent. Universal. Local.**

Smart Energy Management for Home Assistant

![Version 1.0.1](https://img.shields.io/badge/version-1.0.0-blue)
![Status: Community Edition](https://img.shields.io/badge/status-Community%20Edition-green)
![Home-Assistant-Custom-Integration](https://img.shields.io/badge/Home%20Assistant-custom%20integration-03A9F4?logo=homeassistant&logoColor=white)
![Sprachen: Englisch und Deutsch](https://img.shields.io/badge/languages-EN%20%7C%20DE-teal)
[![hacs_badge](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://github.com/hacs/integration)

Flux Energy Manager ist eine Home-Assistant-Custom-Integration von **PG Flux Solution**. Sie überwacht die Netzleistung im Viertelstundenraster, schätzt Stromkosten und schlägt anhand verfügbarer Messdaten geeignete Betriebszeiten vor.

## Funktionen und Kompatibilität

- **In 1.0.0:** Netzüberwachung, Diagnose der Messqualität, Empfehlungen mit Solar- und Batteriekontext sowie Kostenvorschauen.
- **Experimentell zuschaltbar:** Precision-Messung und -Planung sowie die versionierte Netztarifvorschau. Das Freigabepanel simuliert Bestätigungen. Gerätesteuerung, mobile Zustellung und MILP sind deaktiviert.
- **Edition:** Community-Edition mit bis zu zehn verwalteten logischen Verbrauchern, kostenlos für private und kommerzielle Nutzung, ohne Online-Lizenzprüfung, Registrierung oder Pflichttelemetrie.
- **Quellen:** Vorhandene Home-Assistant-Entitäten für Netzleistung und kumulativen Import verwenden. Solar und Batterie sind optional. Der bestehende Kostensensor benötigt auch einen Exportzähler. Vor der Zuordnung Einheiten, Vorzeichen und Verfügbarkeit prüfen. [Konfiguration und Bedienung](docs/de/USAGE-1.4.3.md)

## Installation

**Über HACS (Custom Repository):** HACS → Integrationen → drei Punkte → *Custom repositories* →
URL `https://github.com/PG-Flux-Solution/flux-energy-manager-community` → Kategorie *Integration* →
nach „Flux Energy Manager“ suchen und installieren.

**Manuelles ZIP:** Das Release-ZIP in einer isolierten Home-Assistant-Instanz installieren. Die Integration setzt mindestens **2026.2.3** voraus. Ab **2026.3** kann ein Paket mit den neuen lokalen Icons diese anzeigen. [Installation, Upgrade und Restore](docs/de/INSTALLATION-1.4.3.md)

Das [optionale Dashboard-Beispiel](dashboards/branding-example.yaml) verwendet native Karten und eine lokale Logodatei. Vor dem Import beide Beispiel-Entity-IDs ersetzen. [Dashboard einrichten](docs/de/USAGE-1.4.3.md#optionales-flux-dashboard)

## Lokale Verarbeitung und Datenschutz

Messwerte und Empfehlungen werden in Home Assistant verarbeitet. Optionale externe Quellen wie Forecast.Solar können Netzzugriff benötigen. GitHub- und Katalogdownloads sind von der lokalen Messwertverarbeitung getrennt. Vor dem Teilen von Diagnosedaten private Angaben entfernen.

## Projekt und Mitarbeit

**Entwicklerteam:** Hans-Peter Plank & Kevin Guttmann – PG Flux Solution.

Veröffentlicht unter der [MIT-Lizenz](LICENSE). Markenname und Logo von PG Solution sind nicht Teil der Code-Lizenz.

[Fehler melden](https://github.com/PG-Flux-Solution/flux-energy-manager-community/issues)

## Dokumentation

- **Release 1.0.0** · [Installation und Restore](docs/de/INSTALLATION-1.4.3.md) · [Konfiguration und Bedienung](docs/de/USAGE-1.4.3.md) · [Release Notes](docs/release/v1.0.0-release-notes.md)
- **Änderungen** · [CHANGELOG.md](CHANGELOG.md)
