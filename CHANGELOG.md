# Changelog / Änderungen

## v1.2.0 · Community Edition

- Mehrempfänger für „Programm fertig“: zusätzliche Companion-Geräte (z. B. das Handy von Claudia) wählbar – auch für nicht-administrative Benutzer; standardmäßig nur das oben gewählte Gerät. / Multiple finished-notification recipients incl. non-admin users.
- Benachrichtigung „Programm fertig“: Flux erkennt jetzt bei Waschmaschine, Trockner und Geschirrspüler das Programmende (Leistungs-Zyklus wie bisher bei der Waschmaschine) und schickt eine Push-Nachricht über die mobile-App. Neue Sensoren `Flux <Gerät> Programmstatus`; Option `finished` in den mobilen Empfehlungen (Standard: an). / Programme-finished notification for washer, dryer and dishwasher via the existing mobile-app delivery; new per-device `Flux <device> Programmstatus` sensors.
- `sensor.flux_energieprognose`: `forecast_preview` enthält nicht mehr nur die ersten 8, sondern bis zu 48 Prognosepunkte (Forecast.Solar liefert ~22 Punkte bis morgen). Diagramme auf Basis des Vorschau-Attributs zeigen damit die vollständige Kurve statt nach 8 Punkten flach auszulaufen. / `forecast_preview` now carries up to 48 forecast points instead of the first 8, so dashboard charts render the full curve instead of flattening after the 8th point.

## v1.1.0 · Community Edition

- Viertelstundenmessung an reale Quell-Kadenz angepasst: Leistungssensor bis 90 s alt, Importzähler-Bericht bis 300 s toleriert (vorher 60/120 s). / Quarter-hour measurement now tolerates the real source cadence (90 s power age, 300 s counter report grace).
- Transiente Quell-Aussetzer (stale, unavailable, nicht-numerisch) sperren die Viertelstunde nicht mehr: der betroffene Sample meldet kurz `invalid_data`, danach wieder `valid`; Lücken werden mit der Oberhüllen-Schätzung überbrückt und über das Attribut `quarter_degraded` gekennzeichnet. Harte Fehler (Zähler-Reset, out-of-order, Grenzfehler) invalidieren weiterhin. / Transient source hiccups no longer lock the rest of the quarter; the quarter recovers and is flagged with `quarter_degraded`. Hard faults still invalidate.

## v1.0.0 · Erste öffentliche Community-Version / First public Community release

- Einzelne Community-Edition mit bis zu zehn verwalteten logischen Verbrauchern; Pro und Business werden nicht mehr angeboten. / Single Community edition with up to ten managed logical consumers; Pro and Business are retired.
- Kostenlos für private und kommerzielle Nutzung, keine Online-Lizenzprüfung, keine Registrierung, keine Pflichttelemetrie. / Free for private and commercial use; no online license validation, registration or mandatory telemetry.
- PV-Prognosesensor speichert den Konfigurationseintrag und veröffentlicht Planungsnachweise beim ersten Prognose-Refresh. / PV forecast sensor keeps its config entry and publishes planning evidence on the first forecast refresh.
- Versionskennzeichnung: `VERSION` und Manifest 1.0.0; der Workflow prüft die Gleichheit beider Werte. / Version marker: `VERSION` and manifest at 1.0.0; the workflow checks that both match.
- [Release Notes DE/EN](docs/release/v1.0.0-release-notes.md)

## v1.4.3-rc.2 · Lokaler Testkandidat / Local test candidate

- Legacy-Viertelstunden mit unbekannter Zählerauflösung und verspätete Kostenzählerwerte werden anhand der verfügbaren Messdaten behandelt. / Legacy quarters with unknown meter resolution and late cost counter updates now use the available measurement evidence.
- Gemeinsame Monatsprognose, regelmäßige Kosten-Checkpoints und Schutz bei beschädigtem Kostenspeicher. / Shared monthly forecasts, regular cost checkpoints and protection against damaged cost storage.
- [Release Notes DE/EN](docs/release/v1.4.3-rc.2-release-notes.md) · [Phase 6e](docs/release/v1.4.3-phase-6e-release-hardening.md)

## v1.4.3-rc.1 · Lokaler Testkandidat / Local test candidate

- Native HA-Integration mit Simple-/Expert-Einrichtung, lesenden Geräteprofilen, Diagnose und Heuristik. / Native HA integration with Simple and Expert setup, read-only device profiles, diagnostics and heuristic planning.
- Experimentelle Precision-Viertelstunden und versionierte Netzentgeltvorschau per Opt-in. / Opt-in experimental Precision quarters and versioned grid tariff preview.
- Freigabeportal im Simulationsmodus, abgesicherte Migration und Wiederherstellung. / Simulation-only approval panel with guarded migration and recovery.
- Reale Geräteaktionen, mobile Zustellung und MILP sind gesperrt. / Device dispatch, mobile delivery and MILP are disabled.
- [Release Notes DE/EN](docs/release/v1.4.3-rc.1-release-notes.md) · [Deutsch](docs/de/INSTALLATION-1.4.3.md) · [English](docs/en/INSTALLATION-1.4.3.md) · [Release checks](docs/release/v1.4.3-phase-6d-release-preparation.md)

## Unreleased

- v1.3-Dev: Peak-Vorherkalkulation als Zusatz-Package
  (`packages/flux_energy_manager_v1.3.yaml`, Entwurf, Präfix `em_pf_`) —
  proaktive Startzeit-Empfehlung über Zwei-Fenster-Modell (laufendes
  Viertel `15_min_leistung` vs. Prognose des nächsten): Wartezeit-Sensor
  (0/N/-1/-2), Startzeit HH:MM, Fenster-Offen-Binary, EM13a
  („Beste Startzeit jetzt“) + EM13b (Vorwarnung „Fenster öffnet sich in
  N min“), Rate-Limit pro Vorwarn-Fenster, Meldungen via
  `em_pf_notify_boiler` schaltbar. Schaltet nichts; Boiler-Auto-Start bleibt
  bei v1.2.1 (`em_dispatch_v1`). Doku: `docs/design/v1.3-peak-forecast.md`.
  / v1.3-dev: Peak pre-calculation as add-on package (draft, prefix
  `em_pf_`) — proactive start-time recommendation via two-window model
  (current quarter vs. next-quarter forecast): wait-time sensor (0/N/-1/-2),
  start time HH:MM, window-open binary, EM13a (\"best start time: now\") +
  EM13b (pre-alarm \"window opens in N min\"), rate limit per pre-alarm
  window, notifications toggleable via `em_pf_notify_boiler`. Switches
  nothing; boiler auto-start stays in v1.2.1 (`em_dispatch_v1`). Docs:
  `docs/design/v1.3-peak-forecast.md`.
- Doku: Konkurrenz-Analyse Viertelstunden-Wächter
  (`docs/competitors/viertelstunden-waechter.md`) — reaktiver Drossel-/
  Pause-Guard (Wallbox, Prioritätspausen, evcc/Plugwhen), Feature-Matrix
  + Positionierung: Flux EM = der planende (Vorausrechnung), Wettbewerber
  = der reaktive. / Doc: Competitor analysis Viertelstunden-Wächter —
  reactive throttle/pause guard, feature matrix + positioning.
- Testumgebung Kevin: HA-API-Abgleich (2026.11.1, 3593 Entitäten) —
  Geräte-Inventar + 40-Entitäten-Mapping in `docs/test-environments/kevin.md`
  erfasst. Ergebnis: **PV-Wechselrichter, Batteriespeicher und Stromzähler in
  HA nicht vorhanden** (3 von 4 Pflicht-Komponenten fehlen); Boiler-Modbus-Pfad
  nicht anwendbar (kein Modbus-Boiler, stattdessen elektrischer
  Wasserspeicher via Aioshelly-BLE-Relay). Netzentgelt-Integration vorhanden
  (eigene, ohne `pv_anlage_`-Prefix, 13 Entitäten, Namens-Mapping nötig).
  / Test env Kevin: HA API audit (2026.11.1, 3593 entities) — device inventory
  + 40-entity mapping captured. Result: PV inverter, battery and grid meter
  NOT present in HA (3 of 4 mandatory components missing); boiler Modbus path
  not applicable (no Modbus boiler, instead electric water tank via
  Aioshelly-BLE relay). Net-fee integration present (own, without
  `pv_anlage_` prefix, 13 entities, name mapping needed).
- CI: Validierungs-Workflow (`.github/workflows/validation.yml`) — prüft bei
  jedem Push/PR die YAML-Syntax (Package + Dashboards) und alle relativen
  Markdown-Links. / CI: Validation workflow — checks YAML syntax and all
  relative markdown links on every push/PR.
- Doku: v1.3-Konzeptpapier (`docs/design/v1.3-dynamic-devices.md`) —
  Mapping-Schicht + Render-Skript als Ansatz für dynamische
  Gerätekonfiguration, mit Meilensteinen und offenen Fragen.
  / Doc: v1.3 concept paper — mapping layer + render script as the approach
  for dynamic device configuration, with milestones and open questions.
- Doku: Architektur (`docs/ARCHITECTURE.md`) — Entwickler-Dokumentation:
  Boiler-Pfad (dispatch, Startklar-Bedingungen, Rückfall, Rückgabe,
  Übernahme), Smart-Advisor-Logik, Messpfad (Zyklen, Energie, Watchdogs),
  Benachrichtigungszentrum, Sicherheits-Invarianten, Entitäten-Konventionen,
  Entwicklungsregeln. / Doc: Architecture — developer documentation for the
  boiler path, Smart Advisor, measurement path, notification center, safety
  invariants, entity conventions and development rules.
- Doku: Entitäten-Register (`docs/ENTITIES.md`) — alle 40 externen
  Abhängigkeits-Entitäten und 130 packageeigene Entitäten inventarisiert,
  mit Stromfresser-Übersicht und Mapping-Blatt für neue Installationen.
  Zusätzlich: Dashboard-Abhängigkeits-Audit — 9 Bestands-Entitäten
  (Saisonautomatik, Peak-Shaving) nur von den Dashboards referenziert,
  als Abschnitt B.12 dokumentiert.
  / Doc: Entity registry — all 40 external dependency entities and 130
  package-created entities inventoried, with appliance overview and a
  mapping sheet for new installations. Plus a dashboard dependency audit:
  9 legacy entities (seasonal control, peak shaving) referenced only by
  the dashboards, documented in section B.12.
- Doku: Testumgebungen (`docs/test-environments/`) — `hans-peter.md`
  (Referenzinstallation) und `kevin.md` (zweite Testumgebung, mit
  Geräte-Inventar und Entitäten-Mapping). Testergebnisse werden damit
  eindeutig den Installationen zugeordnet.
  / Doc: Test environments — `hans-peter.md` (reference installation)
  and `kevin.md` (second test environment, with device inventory and
  entity mapping). Test results are now clearly attributed to
  installations.
- Doku: Boiler-Modbus-Checkliste (`docs/BOILER_MODBUS.md`) — alle drei
  hardcodierten `modbus.write_register`-Befehle (Hub `Bosch_BW270`,
  Unit 1, Register 12, Werte 2/4) dokumentiert, mit Prüfschritten und
  Freigabe-Pflicht vor Inbetriebnahme in einer anderen Umgebung.
  / Doc: Boiler Modbus checklist — all three hard-coded
  `modbus.write_register` calls documented, with verification steps and
  a mandatory sign-off before use in another environment.
- Doku: Installation (DE+EN) mit Warnhinweis „Package nicht unverändert
  aktivieren". / Doc: Installation guide (DE+EN) with a
  "do not enable unmodified" warning.

## 1.2.1 — Internal testing / Interner Alltagstest

- YAML-based baseline; field validation ongoing. / YAML-basierter Stand; Alltagstest läuft.
- No stable release yet. / Noch keine stabile Veröffentlichung.
