# Flux Energy Manager 1.4.3-rc.2 bedienen

[English](../en/USAGE-1.4.3.md) · [Installation](INSTALLATION-1.4.3.md)

## Einrichtung und Diagnose

- **Netzleistung** benötigt Watt, mit positivem Vorzeichen beim Bezug und negativem bei Einspeisung. Vergleiche beide Betriebszustände, bevor du die Zuordnung bestätigst.
- **Zähler** benötigen kumulative Kilowattstunden. Verwende getrennte Bezugs- und Einspeisezähler. Der Einspeisezähler ist für die Einrichtung optional, der bestehende Kostensensor benötigt beide Zähler.
- **PV und Batterie** sind optional. Wähle bei PV die Erzeugungsleistung und, falls vorhanden, die Hausverbrauchsleistung. Prüfe bei der Batterie den Ladezustand in Prozent, die Leistung in Watt, die Kapazität in kWh, die Mindestreserve und das Ladevorzeichen.
- **Simple** führt durch Netz, PV und Batterie. **Expert** zeigt zusätzlich Geräteprofile, Zähleroptionen, Planungsstrategie, Netzgrenze, Tarife und Precision an. **Optionen → Konfigurationsmodus wechseln** erhält gespeicherte Einstellungen.
- **Messdiagnose** zeigt Datenqualität und Ursache. Bei fehlenden Werten zuerst Verfügbarkeit, Einheit, Messvorzeichen und Alter der Quellentitäten prüfen. Ein leerer oder gesperrter Vorschlag kann auch auf zu wenig Netzreserve oder unklare Geräteevidenz hinweisen.

## Empfehlungen, Precision und Kosten

Geräteprofile lesen HA-Entitäten, darunter Zustands- oder Messentitäten aus vorhandenen MQTT- oder Modbus-Integrationen. Setze unter **Optimierungsstrategie** eine sachgerechte Netzgrenze und Reserve. Die Heuristik empfiehlt Zeitfenster anhand der verfügbaren Daten. Empfehlungen sind Schätzungen und werden manuell umgesetzt. Bei optionaler Freigabesimulation ist das Panel Admins vorbehalten. Öffne nach Ablauf eine neue Empfehlung. Ungeklärte Journalsperren erfordern bestätigte, unabhängige Zustandsevidenz.

Precision ist standardmäßig aus. Aktiviere die Anzeige und bei Bedarf die Precision-Planung getrennt unter **Präzisionsmessung** im Expert-Modus. Vergleiche Messqualität und offene Zählerdifferenzen mit der Datenquelle. Fehlende Messwerte können zu Lücken führen. Eine Kosten-Vorschau braucht einen passenden UTC-Viertelstundenbeginn und belegte Nutzungsdaten.

Unter **Stromtarife** bearbeitest du die individuellen Preise des bestehenden Kostenpfads. **Netztarif-Vorschau** kann separat mit einem versionierten Profil aktiviert werden. Verwende verifizierte Preise und Vertragsdaten, besonders bei österreichischen Übergangszeiträumen. Entwurfswerte dienen der Simulation. Schätzungen und Vorschau eignen sich zum Vergleich, die Abrechnung erfolgt anhand der Netzrechnung.

Mobile Empfehlungen sind in diesem Kandidaten gesperrt. Gespeicherte Empfängeroptionen lösen keinen Versand aus. MILP bleibt gesperrt und die Heuristik bleibt verfügbar. [Qualifikationsgrenzen](../release/v1.4.3-phase-6d-release-preparation.md)

## Optionales Flux-Dashboard

**Flux Energy Manager – Intelligent. Universal. Local.**

Für ein separates Test-Dashboard das mitgelieferte Icon in der HA-Konfiguration unter `www/flux-energy-manager/icon.png` ablegen. HA liefert es über `/local/flux-energy-manager/icon.png` aus. Dort nur nicht vertrauliche Bilder ablegen. Die zwei Beispiel-Sensor-IDs in der [Dashboard-YAML](../../dashboards/branding-example.yaml) durch die vorhandenen Entitäten für Netzleistung und Importzähler ersetzen. Das Beispiel in den Rohkonfigurationseditor eines neuen Dashboards einfügen oder Bild- und Markdown-Karte in eine Testansicht übernehmen. Die nativen Karten folgen dem aktiven HA-Theme. Die Karten lösen keine Geräteaktionen aus.
