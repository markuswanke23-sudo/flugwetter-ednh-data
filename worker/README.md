# Zweite Ausloesung: Cloudflare Worker

GitHub-Cron (`schedule`) ist nicht garantiert: Laeufe starten verspaetet oder fallen ganz aus (hohe Last, besonders
um :00/:20/:50; neue Repos; Abschaltung nach 60 Tagen ohne Aktivitaet). Der Worker startet den Workflow
`update.yml` deshalb zusaetzlich alle 30 min per `workflow_dispatch`.

Ablauf:
1. Cloudflare-Cron `22,52 * * * *` (UTC) ruft `scheduled()` auf.
2. Der Worker liest `generated_at` aus `icond2.json`. Ist es juenger als `MIN_AGE_MIN` (10 min), passiert nichts
   (GitHub-Cron hat geliefert). Sonst `POST /repos/<repo>/actions/workflows/update.yml/dispatches` mit `{"ref":"main"}`.
   Grund fuer 10 statt 20 min: Nach einem langen Lauf (neuer Modelllauf, bis 15 min) waere `generated_at` beim naechsten
   Worker-Slot noch juenger als 20 min, der Slot wuerde uebersprungen und die Luecke wuerde ~60 min.
3. Doppelte Starts sind unkritisch: der Workflow hat `concurrency: update` (laeuft nacheinander, nichts ueberschreibt sich).

## Token (fine-grained PAT, nur dieses Repo)
GitHub -> Settings -> Developer settings -> Personal access tokens -> Fine-grained tokens -> Generate new token
- Repository access: **Only select repositories** -> `flugwetter-ednh-data`
- Repository permissions: **Actions: Read and write** (Metadata: Read-only wird automatisch gesetzt), sonst nichts
- Ablauf: z. B. 1 Jahr (Erinnerung im Kalender setzen; ein abgelaufenes Token zeigt der Worker als Fehler im Log)

## Einrichtung
Kurzform: `worker\setup.ps1` ausfuehren (Login, Token verdeckt abfragen, Secret setzen, deployen). Einzeln:
```powershell
cd worker
npx wrangler login
npx wrangler secret put GITHUB_TOKEN      # Token einfuegen, landet nur bei Cloudflare
npx wrangler deploy
```
Test: Cloudflare-Dashboard -> Workers -> flugwetter-ednh-trigger -> Settings -> Triggers -> Cron, oder lokal
`npx wrangler dev --test-scheduled` und `curl "http://localhost:8787/__scheduled?cron=22+*+*+*+*"`.
Zum Erzwingen eines Starts `MIN_AGE_MIN` voruebergehend auf `0` setzen.
Logs: `npx wrangler tail`.

## Kontrolle
```powershell
gh run list --workflow update.yml --limit 20          # Spalte "event": schedule = GitHub-Cron, workflow_dispatch = Worker/manuell
```
Das Token steht nie im Repo, nur als Worker-Secret.
