# Ganztagstermine in Termina

## Ursache und Beispiel

Das Formular zeigt den letzten belegten Tag inklusive an und addiert beim Speichern einen Kalendertag. Die Ansichten behandeln das gespeicherte Ende bereits exklusiv. Der 14. Dezember als Endgrenze für den 11. bis einschließlich 13. Dezember 2026 war daher richtig.

Der ICS-Export und der CalDAV-Schreibpfad wandelten beide Grenzen in UTC-Mitternacht um. Diese Umwandlung war im alten Code als Kompatibilitätsmaßnahme für OxiCloud dokumentiert. Die Kalender dieser Installation verwaltet Baïkal. Kalender wie KashCal lesen diese Werte als Zeitpunkte. In Berlin entspricht UTC-Mitternacht im Dezember 01 Uhr und im Sommer 02 Uhr. Der Termin berührte deshalb einen vierten Kalendertag. Terminas Synchronisation deutete UTC-Mitternacht und lokale Mitternachtsintervalle pauschal als ganztägig und verbarg den Fehler.

Nach [RFC 5545 Abschnitt 3.6.1](https://www.rfc-editor.org/rfc/rfc5545#section-3.6.1) ergibt sich für diese drei Tage folgender Ausschnitt.

```ics
DTSTART;VALUE=DATE:20261211
DTEND;VALUE=DATE:20261214
```

## Verarbeitung

- Das bestehende Datenbankschema bleibt erhalten. Bei gesetztem `all_day` enthalten die DateTime-Spalten das Kalenderdatum mit naiver Mitternacht als Speicherformat. Die API liefert Beginn und Ende als `YYYY-MM-DD`. Die Zeitfelder der lokalen Serien-IDs bleiben für bestehende Clients kompatibel.
- ICS-Export und CalDAV verwenden für Ganztage Python-Datumswerte. Ein gültiges exklusives Ende bleibt unverändert. Fehlt bei DATE auch DURATION, gilt ein Tag. Für normale Zeitangaben bleibt die Umrechnung zwischen Berliner Ortszeit und UTC bestehen.
- Bei Import, CalDAV, Abonnements und Feeds entscheidet der Typ des Beginns. DATE-TIME bleibt auch um Mitternacht zeitgebunden. Die Vorschau zeigt Datumstexte lokal an. Für Konflikte mit Zeitangaben gelten die Tagesgrenzen in Europe/Berlin.
- Ganztagsserien verwenden DATE für RECURRENCE-ID, EXDATE und das inklusive UNTIL. Beim Teilen endet die alte Serie spätestens am Vortag der Trennstelle. Beim Verschieben der ganzen Serie wandern auch Ausnahmen mit.
- Die Dateigruppierung beim Import erhält Serien und ihre Ausnahmen unter einer gemeinsamen neuen UID. Das erneute Importieren eines Exports erzeugt daher Kopien.

## Altbestand

Die identischen UTC-Werte können sowohl von einem alten Ganztagstermin als auch von einem echten Zeitintervall stammen. Auch das lokale Flag kann aus der früheren Heuristik stammen. Eine automatische Massenkorrektur wäre unsicher. Es gibt keine Datenmigration und keinen automatischen Schreibzugriff auf bestehende Serverobjekte. Bei unverändertem ETag kann der alte Cache erhalten bleiben. Ausnahme sind die eindeutig erkennbaren DATE-Termine mit TZID (siehe unten). Beim erneuten Einlesen eines DATE-TIME-Objekts gilt der übermittelte Typ.

Für einen bestätigten Alttermin die ursprünglichen Kalendertage prüfen, in Termina „Ganztägig“ wählen, den **letzten belegten Tag** eintragen und speichern. Im Beispiel ist das der 13.12.2026. Bei einer Serie vorab auch die Ausnahmen prüfen und die gesamte Serie bearbeiten. Ein Export allein ändert den Servereintrag nicht.

## Prüfung

Die Regressionstests verwenden SQLite im Speicher, echte iCalendar-Serialisierung und einen simulierten CalDAV-Zugriff. Sie prüfen Winter und Sommer, den 29. März und 25. Oktober 2026, ein- und mehrtägige Intervalle, implizites Ende, DURATION, Import und erneuten Export, Serienausnahmen, Verschieben, Verlängern, Teilen, explizite Altdatenkorrektur sowie zeitgebundene Termine ab Mitternacht.

Vor einem produktiven Rollout in einem separaten Testkalender prüfen, ob Baïkal DATE annimmt und unverändert zurückgibt. Anschließend den Beispieltermin in KashCal anzeigen und dort bearbeiten, zurücksynchronisieren und Datum sowie exklusives Ende kontrollieren. Diese Live-Prüfung steht aus.

### Lokale Ergebnisse am 13.12.2026

| Prüfung | Ergebnis |
| --- | --- |
| Backend mit `.venv/bin/python -m pytest -q` | 199 bestanden, 721 Warnungen |
| Backend mit `TZ=America/Los_Angeles .venv/bin/python -m pytest -q tests/test_sync_regressions.py` | 32 bestanden |
| Frontend mit `npm test` und `TZ=America/Los_Angeles npm test` | jeweils 103 bestanden |
| Frontend mit `node_modules/.bin/tsc -b` | fehlerfrei |

Es wurden weder Produktivdaten geändert noch ein Deployment ausgeführt.

### Integration mit Baïkal 0.13.1 am 13.12.2026

Ein separater lokaler Baïkal-Server mit SQLite und PHP 8.3.37 lief nur auf der Loopback-Adresse. Termina erkannte den Kalender, schrieb die Termine und synchronisierte sie per PROPFIND und REPORT zurück in eine leere lokale Datenbank.

- Beim direkten HTTP-Abruf lieferte Baïkal für den 11. bis einschließlich 13. Dezember genau die beiden oben gezeigten DATE-Zeilen. Auch ein Sommertag sowie mehrtägige Termine über beide Zeitumstellungen blieben korrekt. Für alle vier Fälle bestanden Export, erneuter Import in Baïkal und Rücksynchronisation.
- Ein separater HTTP-Client änderte das exklusive Dezember-Ende per PUT mit If-Match auf den 15. Dezember. Termina übernahm die Änderung und behielt den Ganztagsstatus.
- Eine tägliche Serie mit UNTIL bis 1. April und ausgeschlossener Instanz am 29. März synchronisierte korrekt. Ein zeitgebundener Kontrolltermin mit UTC-Mitternacht an beiden Grenzen blieb in Berlin von 01 Uhr bis 01 Uhr zeitgebunden.

Der Testserver wurde beendet. Die konkrete Baïkal-Installation und KashCal auf Android waren für diesen Lauf nicht angebunden.

## Externe Kalender mit TZID an DATE-Werten (25.12.2026)

### Ursache

Der Abfuhrkalender der Stadtreinigung Hamburg liefert Ganztagstermine in dieser Form:

```ics
DTSTART;TZID=Europe/Berlin;VALUE=DATE:20270112
DTEND;TZID=Europe/Berlin;VALUE=DATE:20270113
```

[RFC 5545 Abschnitt 3.2.19](https://www.rfc-editor.org/rfc/rfc5545#section-3.2.19) verbietet TZID an DATE-Werten. Die Bibliothek `icalendar` macht daraus Mitternacht mit Zeitzone, also einen Zeitpunkt. Bis zum 13.12.2026 verdeckte die Mitternachtsheuristik diesen Fall. Seit ihrer Entfernung erschienen die Termine von 00:00 bis 00:00 Uhr.

### Verarbeitung

- `parse_calendar` in `calendar_dates.py` ist der gemeinsame Einstieg für alle iCalendar-Daten. Ist `VALUE=DATE` angegeben, gilt das Datum, und TZID entfällt. Das betrifft DTSTART, DTEND, RECURRENCE-ID, EXDATE und RDATE. DATE-TIME bleibt auch von Mitternacht bis Mitternacht zeitgebunden.
- ICS-Feeds und CalDAV-Abonnements teilen sich `_store_feed_events`. Beide übernehmen jetzt EXDATE und RECURRENCE-ID, die vorher ignoriert wurden. Abonnements übernehmen außerdem Erinnerungen.
- Ein DATE-Termin mit DTEND gleich DTSTART belegt einen Tag.
- Erinnerungen externer Kalender beziehen sich auf Mitternacht in Berlin. 360 Minuten vor dem 12.01. bedeutet 18 Uhr am 11.01. Absolute Zeitpunkte und `RELATED=END` werden in Minuten vor Beginn umgerechnet, absolute nur bei Einzelterminen. Erinnerungen nach Beginn kann das Datenmodell nicht darstellen, sie entfallen in der Anzeige. Termina zeigt Erinnerungen nur an und versendet selbst keine Benachrichtigungen.

### Bestehende Daten

Eine Schemamigration ist nicht nötig. Der gespeicherte Änderungsstand externer Kalender enthält nun `_FEED_REVISION`. Dadurch liest der erste Sync nach dem Update auch unveränderte Quellen einmal neu ein und korrigiert die Termine unter ihrer bisherigen UID. Bei CalDAV-Terminen setzt der Start nur dann ETag und CTag zurück, wenn die gespeicherten Originaldaten einen DATE-Beginn enthalten, der Termin aber als zeitgebunden gespeichert ist. Termina schreibt dabei nicht auf den Server.

### Schnittstellen

Der API-Vertrag ist unverändert: `all_day: true` mit Beginn und exklusivem Ende als `YYYY-MM-DD`. Die Familien-App verwendet diese API nicht. Sie liest CalDAV und den Abfuhrkalender direkt.
