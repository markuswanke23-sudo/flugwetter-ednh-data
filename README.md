# flugwetter-ednh-data
ICON-D2-Punktwerte (DWD Open Data) für den Flugplatz Bad Wörishofen (EDNH), alle 30 Minuten per GitHub Actions
aktualisiert: Wolkenuntergrenze (CEILING), Bewölkung tief/mittel/hoch/gesamt, Wettercode.
Datei: `icond2.json`. Quelle: Deutscher Wetterdienst, opendata.dwd.de.

## Aktualisierung und Überwachung
- `generated_at` (UTC, Sekunden) in `icond2.json` = Zeitpunkt des letzten erfolgreichen Schreibens. Karte (Webapp und
  Home Assistant) zeigt "Stand: Datum, Uhrzeit, Alter": ab 90 min gelb, ab 180 min rot ("Daten veraltet, nicht verwenden",
  kein grünes Flugfenster mehr).
- Auslöser 1: GitHub-Cron `7,37 * * * *` (`.github/workflows/update.yml`).
- Auslöser 2 (unabhängig): Cloudflare Worker alle 30 min, siehe [worker/README.md](worker/README.md).
- `concurrency: update`: gleichzeitige Starts laufen nacheinander. `timeout-minutes: 45` (ein neuer Modelllauf braucht je nach DWD-Server 5-25 min).
- `dwd_icond2.py` endet bei Fehlern (Modellabruf, ICON-EU, unbehandelte Ausnahme) mit Exit-Code 1; die JSON-Dateien
  werden trotzdem committet, der Lauf erscheint danach als fehlgeschlagen.

- Home-Assistant-Überwachung: [ha/flugwetter_alter.yaml](ha/flugwetter_alter.yaml) (Paket, Einbindung siehe Kopfzeilen der Datei):
  Info ab 95 min, kritisch ab 180 min (oder Datei nicht lesbar), Quellenstatus `bewertung.heartbeat.status`; mit Wiederholung und Entwarnung
  (`alert:`). Schwellen aus `flugwetter_config.json` (`betrieb`).
- Externer Heartbeat: am Ende von `update.yml` Ping an `HC_PING_URL` (Repo-Secret, z. B. healthchecks.io), bei Fehler an `…/fail`.
  Ohne Secret passiert nichts.
