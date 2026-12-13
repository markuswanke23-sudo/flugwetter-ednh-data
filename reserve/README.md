# NAS-Reserve

Rechnet dieselbe Pipeline wie GitHub Actions und veroeffentlicht **nur**, wenn die Daten bei Cloudflare aelter als
60 Minuten sind oder sich dort nicht abrufen lassen. Laeuft als Container `flugwetter-reserve` (Container Manager,
Projekt `flugwetter-reserve`, Ordner `docker/flugwetter-reserve`) um :05 und :35.

| Auf der NAS (`\\DiskStation\docker\flugwetter-reserve`) | Inhalt |
|---|---|
| `docker-compose.yml`, `app/reserve.py` | aus diesem Ordner, verteilt mit `tools\deploy_reserve.ps1` |
| `secret/token` | Schreib-Token fuer Cloudflare (nur root im Container lesbar) |
| `secret/hc_url` | Ping-Adresse der Healthchecks-Pruefung "Reserve" (optional, selbst anlegen) |
| `protokoll.log` | je Lauf eine Zeile: Zeit, "übersprungen" oder "veröffentlicht", Datenalter vorher |
| Datei `jetzt` anlegen | loest sofort einen Lauf aus |

Code und Regelversion kommen bei jedem faelligen Lauf aus dem Daten-Repo (nur lesend). Nach einer Aenderung an
`reserve.py` selbst: `tools\deploy_reserve.ps1`, dann das Projekt im Container Manager neu starten.

Grenzen: NOTAM fehlen (Zugang liegt nur bei GitHub). Fallen Strom oder Internet zuhause aus, faellt auch die Reserve aus.

## Healthchecks-Adresse hinterlegen
Die Reserve uebernimmt die Datei `hc_url` aus der Freigabe beim naechsten Lauf nach `secret/` (Befehl fragt verdeckt ab):
```powershell
$s = Read-Host "Ping-Adresse der Reserve-Pruefung" -AsSecureString; [IO.File]::WriteAllText("\\DiskStation\docker\flugwetter-reserve\hc_url", [Runtime.InteropServices.Marshal]::PtrToStringAuto([Runtime.InteropServices.Marshal]::SecureStringToBSTR($s)))
```
