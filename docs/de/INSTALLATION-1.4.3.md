# Flux Energy Manager 1.4.3-rc.2 installieren

[English](../en/INSTALLATION-1.4.3.md) · [Bedienung](USAGE-1.4.3.md)

Der lokale Release Candidate ist für eine isolierte Home-Assistant-Testinstallation vorgesehen. Der geprüfte Core-Bereich umfasst 2026.2.3, 2026.10.4 und 2026.11.3. Verwende zuerst synthetische Sensoren oder eine freigegebene Testkopie. Die native Integration liest Entitäten und erstellt Empfehlungen. Das Freigabepanel simuliert Bestätigungen. Geräteaktionen, mobiler Versand und MILP bleiben gesperrt.

## Neuinstallation

1. Erstelle ein Backup der Testinstanz. Entpacke `flux_energy_manager-v1.4.3-rc.2.zip` zunächst in einen leeren Ordner. Das Archiv enthält `custom_components/flux_energy_manager/` mit Manifest, Python-Modulen, Panel und Übersetzungen.
2. Übertrage diesen Integrationsordner in das `custom_components/`-Verzeichnis der Test-Konfiguration. Prüfe, dass die Datei unter `<HA-Konfiguration>/custom_components/flux_energy_manager/manifest.json` liegt. Starte HA neu.
3. Öffne **Einstellungen → Geräte & Dienste → Integration hinzufügen → Flux Energy Manager**. Wähle für die erste Einrichtung **Einfache Einrichtung**. Folge der [Bedienungsanleitung](USAGE-1.4.3.md) für Einheiten, Vorzeichen und Diagnose.
4. Kontrolliere nach dem Start die Integrationsversion und die Datenqualität. Vergleiche Netzleistung und Zähler mit den ausgewählten Quellentitäten. Die Diagnose zeigt fehlende oder inkonsistente Daten.

Das HACS-Repository nutzt den Quellbaum unter `custom_components/flux_energy_manager/`. `hacs.json` aktiviert keinen ZIP-Download. Prüfe für den manuellen Test die aktuelle SHA-256 gegen den Abnahmeabschnitt im Phase-6e-Bericht. Katalog, Release-Download und Marketplace sind gesonderte Abnahmen. [Phase-6e-Bericht](../release/v1.4.3-phase-6e-release-hardening.md#abschließende-rc2-abnahme) · [HACS-Anforderungen](https://hacs.dev/docs/publish/integration/) · [Home-Assistant-Repositoryformat](https://contributors.home-assistant.io/marketplace/reference/repository-structure/)

## Upgrade von der nativen v1.4.2

Der geprüfte v1.4.2-Ausgangsstand ist `8fd24e3`. Notiere vor dem Upgrade auch deinen tatsächlichen alten Stand, damit die Sicherung der richtigen Version zugeordnet bleibt.

Erstelle bei gestoppter Testinstanz ein konsistentes Backup der gesamten Konfiguration einschließlich Integrationscode, `.storage`, Entity- und Device-Registry, Recorder und Flux-Datenbanken. Sichere eine externe Recorder-Datenbank mit ihrem eigenen Backupverfahren. Dokumentiere Quellentitäten, individuelle Preise, Netzgrenzen, Mindest-SOC, Entitätsnamen und eine Stichprobe historischer Werte. Ersetze den alten Integrationsordner bei gestopptem HA durch den Ordner aus dem ZIP und starte dieselbe Testkonfiguration erneut. Ein bestehender Config Entry wird weiterverwendet. Vergleiche vor Änderungen Preise, IDs, Historie und Datenqualität mit der Stichprobe. Precision und Tarifvorschau sind bewusst separat zu aktivieren.

Das [ältere YAML-Paket 1.2.1](INSTALLATION.md) hat einen eigenen Installationspfad. Nutze beim Wechsel eine gesonderte Testkonfiguration und richte die native Integration dort über die UI ein.

## Wiederherstellung und Entfernen

### Prüfpunkte für den Hardening-Stand

Suche in Dashboards, Templates und Automatisierungen nach `constant_load_scenario`, `economic`, `earliest_safe` und `economic_estimates`. Für Anzeige und Filter sind `control == 'read_only'`, der Sensorstatus und die dokumentierten Attributpfade stabilere Kriterien. `model` bleibt `grid_limited_advisory`. `window_selection == 'earliest_safe'` bedeutet, dass die ausgegebenen Empfehlungen im geprüften Plan tatsächlich die früheste sichere Zeit wählen. Andere Ergebnisse können `strategy_ranked` oder `unavailable` melden. Die Planungsstrategie steht in `planning_strategy`. Prognosebasierte Alt-Kostenvergleiche stehen in `economic_estimates`, aktuelle Planer-Schätzungen in `planning_economic_estimates`.

Prüfe im HA-Template-Editor beispielsweise `{{ state_attr('sensor.flux_schedule', 'window_selection') == 'earliest_safe' }}`. Ersetze die Beispiel-ID durch deine vorhandene Sensor-ID und prüfe die Automation auch mit einem leeren oder nicht verfügbaren Attribut.

Die vollständige Sensorübersicht enthält auch die Device-Class-Ergänzungen und alte und neue Boiler- und Kostentemplates. [Kompatibilitätsmatrix](../release/v1.4.3-sensor-compatibility.md)

Prüfe vor dem Upgrade die dokumentierte Schrittweite des Bezugszählers in kWh und die tatsächliche Meldefrequenz. Bestätige nach dem Neustart ein vollständiges Viertel. Ein Abschluss aus dem Legacy-Pfad bleibt geschätzt. Fehlende oder nicht ausreichend belegte Viertelstunden dürfen Lücken hinterlassen. Bei einem Kostenzählersprung können `unallocated_kwh.import` und `unallocated_kwh.export` steigen. Diese Energiemengen wurden keinem Abrechnungstag oder Preis zugeordnet.

Beende den Praxistest bei anhaltend unbekannter Messqualität, fehlender Historie, geänderten IDs, unerwarteten Kostensprüngen, wiederholten `checkpoint_failed`-Meldungen oder `storage_load_failed`. Der Kostenspeicher bündelt Änderungen mit einem festen Schreibtermin von 60 Sekunden. Die Bestätigung erfolgt per Rücklesen. Speicherfehler, ausgelastete Laufzeit oder Stromausfall können einen Checkpoint verzögern oder verhindern.

Bei beschädigtem oder unerwartet fehlendem Kostenspeicher HA geordnet stoppen. Sichere den Fehlstand und vorhandene `.corrupt.*`-Dateien getrennt. Stelle anschließend den zum Config Entry passenden gültigen Kostenstore aus der Vorabkopie wieder her. Bei weiteren Abweichungen die vollständige Konfigurations- und Recorder-Sicherung wiederherstellen. Den Eintrag erst nach erfolgreichem Vergleich der Kosten- und Historienstichproben weiterverwenden.

### Fehlender Kostenstore ohne gültige Sicherung

1. Prüfe zuerst vorhandene Sicherungen. Bei `storage_load_failed` mit Grund `existing_cost_ledger_missing` kann ein Administrator einen neuen Startpunkt für genau diesen Config Entry bestätigen. Der gleiche Fehler tritt bei einem älteren Eintrag auf, für den noch nie ein Ledger gespeichert wurde. Bei beschädigten Beständen bleibt die Sicherungswiederherstellung der vorgesehene Weg.
2. Ermittle die Entry-ID im Template-Editor mit `{{ config_entry_id('sensor.flux_stromkosten') }}`. Verwende die tatsächliche Kosten-Entity-ID. Stelle sicher, dass beide konfigurierten kumulativen Zähler frische, gültige kWh-Werte melden.
3. Führe unter **Entwicklerwerkzeuge → Aktionen** als angemeldeter Administrator einmal aus.

```yaml
action: flux_energy_manager.confirm_cost_baseline
data:
  entry_id: "<Config-Entry-ID>"
  confirmation: start_without_cost_history
```

4. Prüfe am Kostensensor `cost_recovery.earlier_costs: unknown`, den Startzeitpunkt und bei der nächsten Änderung die neuen Buchungen. Der Store dokumentiert Zeitpunkt und bestätigendes Konto. Alte Recorder-Einträge bleiben unter der bisherigen Entity-ID erhalten. Nach der Bestätigung beginnen variable Kosten am neuen Startpunkt und die Fixkostenschätzung am zugehörigen lokalen Kalendertag. Keine Speicherdateien löschen und keinen Sensor neu anlegen. Bleibt ein Fehler bestehen, die Prüfung unterbrechen und den gesicherten Zustand untersuchen.

Für die Rückkehr zu v1.4.2 die vollständige Vorabkopie in eine separate Testinstanz wiederherstellen und den neueren Datenstand einschließlich Journal getrennt sichern. Ungeklärte Journalvorgänge oder Reservierungen vor einer betrieblichen Rückkehr fachlich klären. Der Altcode berücksichtigt das neue Journal nicht. [Geprüfter Wiederherstellungsweg](../release/v1.4.3-phase-6c-security-migration.md)

Für eine Deinstallation zuerst die Testdaten sichern. Entferne den Flux-Eintrag über **Geräte & Dienste**, stoppe HA, entferne den Flux-Integrationsordner und starte HA erneut. Bewahre die gesicherten Storages und das Journal auf, wenn Historie oder Nachweise benötigt werden.

## Lokale Branding-Vorschau

Das separat benannte B2-Vorschau-ZIP enthält `brand/icon.png` und `brand/icon@2x.png` im Integrationsordner. Home Assistant liefert diese Dateien ab 2026.3 lokal aus. Unter 2026.2.3 kann die Integration mit der bisherigen Fallback-Darstellung getestet werden. Die Vorschau nur in einer isolierten Testinstanz verwenden und das bestehende Rollback-Verfahren beibehalten. [Branding B2 und Verteilungsstatus](../development/v1.4.4-branding-b2.md)
