# flugwetter-ednh-data
Wetterdaten und Bewertung für den Flugplatz Bad Wörishofen (EDNH), alle 30 Minuten per GitHub Actions.
Datei: `icond2.json` (Wolkenbasis, Sicht, Wind, Niederschlag, Status je Stunde), weitere Plätze unter `plaetze/`.
Wolkenbasis = unterste ICON-D2/EU-Modellschicht mit mindestens 50 % Bedeckung (ft über Grund, Umgebungspunkte).
Quellen: Deutscher Wetterdienst (opendata.dwd.de), Open-Meteo, ECMWF-Ensemble über Open-Meteo (CC BY 4.0),
aviationweather.gov (METAR/TAF), Bright Sky. Planungshilfe – kein Ersatz für das amtliche Briefing.

## Aktualisierung und Überwachung
- `generated_at` (UTC, Sekunden) in `icond2.json` = Zeitpunkt des letzten erfolgreichen Schreibens. Karte (Webapp und
  Home Assistant) zeigt "Stand: Datum, Uhrzeit, Alter": ab 60 min Hinweis, ab 90 min gelb, ab 180 min rot ("Daten veraltet, nicht verwenden",
  kein grünes Flugfenster mehr).
- Auslöser 1: GitHub-Cron `7,37 * * * *` (`.github/workflows/update.yml`).
- Auslöser 2 (unabhängig): Cloudflare Worker alle 30 min, siehe [worker/README.md](worker/README.md).
- `concurrency: update`: gleichzeitige Starts laufen nacheinander. `timeout-minutes: 45` (ein neuer Modelllauf braucht je nach DWD-Server 5-25 min).
- Exit-Code von `dwd_icond2.py`: 1, wenn ICON-D2 nicht verfügbar ist (oder unbehandelte Ausnahme); 2, wenn eine kritische
  Quelle (Modell, METAR, Open-Meteo) zweimal in Folge ausfällt. Die JSON-Dateien werden trotzdem committet, der Lauf
  erscheint als fehlgeschlagen. Fällt nur eine Nebenquelle aus (z. B. ECMWF), ist der Status `degradiert`.

- Home-Assistant-Überwachung: [ha/flugwetter_alter.yaml](ha/flugwetter_alter.yaml) (Paket, Einbindung siehe Kopfzeilen der Datei):
  Info ab 95 min, kritisch ab 180 min (oder Datei nicht lesbar), Quellenstatus `bewertung.heartbeat.status`; mit Wiederholung und Entwarnung
  (`alert:`). Schwellen aus `flugwetter_config.json` (`betrieb`).
- Externer Heartbeat: am Ende von `update.yml` Ping an `HC_PING_URL` (Repo-Secret, z. B. healthchecks.io), bei Fehler an `…/fail`.
  Ohne Secret passiert nichts.
