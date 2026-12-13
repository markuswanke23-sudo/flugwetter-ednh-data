# NAS-Reserve

Rechnet dieselbe Pipeline wie GitHub Actions und veroeffentlicht **nur**, wenn die Daten bei Cloudflare aelter als
60 Minuten sind oder sich dort nicht abrufen lassen. Laeuft als Container `flugwetter-reserve` (Container Manager,
Projekt `flugwetter-reserve`, Ordner `docker/flugwetter-reserve`) um :05 und :35.

| Auf der NAS (`\\DiskStation\docker\flugwetter-reserve`) | Inhalt |
|---|---|
| `docker-compose.yml`, `app/reserve.py` | aus diesem Ordner, verteilt mit `tools\deploy_reserve.ps1` |
| `secret/token` | Schreib-Token fuer Cloudflare, nur zur Uebergabe: der Container verschiebt die Datei in sein Volume `zustand` (nur root) und entfernt sie aus der Freigabe. Neues Token: Datei wieder hier ablegen. |
| `protokoll.log` | je Lauf eine Zeile: Zeit, "übersprungen" oder "veröffentlicht", Datenalter vorher, Eingriffe der letzten 24 h |
| Datei `jetzt` anlegen | loest sofort einen Lauf aus |

Code und Regelversion kommen bei jedem faelligen Lauf aus dem Daten-Repo (nur lesend). Nach einer Aenderung an
`reserve.py` selbst: `tools\deploy_reserve.ps1`, dann das Projekt im Container Manager neu starten.

Grenzen: NOTAM fehlen (Zugang liegt nur bei GitHub). Fallen Strom oder Internet zuhause aus, faellt auch die Reserve aus.

Die Reserve pingt Healthchecks nicht: der Alarm haengt an der Hauptpipeline (Daten-Worker).
