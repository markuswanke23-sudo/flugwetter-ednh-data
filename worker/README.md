# Zweite Ausloesung: Cloudflare Worker

GitHub-Cron (`schedule`) ist nicht garantiert: Laeufe starten verspaetet oder fallen ganz aus (hohe Last, besonders
um :00/:20/:50; neue Repos; Abschaltung nach 60 Tagen ohne Aktivitaet). Der Worker startet den Workflow
`update.yml` deshalb zusaetzlich alle 30 min per `workflow_dispatch`.

Ablauf:
1. Cloudflare-Cron `22,52 * * * *` (UTC) ruft `scheduled()` auf.
2. Der Worker liest `generated_at` aus `icond2.json`. Ist es juenger als `MIN_AGE_MIN` (5 min), passiert nichts.
   Sonst fragt er `GET /repos/<repo>/actions/workflows/update.yml/runs?per_page=3` ab: laeuft oder wartet schon ein Lauf
   (`queued`/`in_progress`/..., hoechstens 60 min alt), startet er **keinen** weiteren. Erst dann
   `POST /repos/<repo>/actions/workflows/update.yml/dispatches` mit `{"ref":"main"}`.
   Grund fuer 5 min und Slots :22/:52: Ein Modelllauf dauert bis ~21 min und ist beim naechsten Slot (30 min spaeter) fertig; die
   Daten sind dann aber u. U. erst ~9 min alt. Mit 10 min wuerde dieser Slot uebersprungen und die Luecke ~60 min.
3. Doppelte Starts sind unkritisch: der Workflow hat `concurrency: update` (laeuft nacheinander, nichts ueberschreibt sich).
4. Fehler (`dispatch` mit 401/403/422/5xx, Lauf-Liste nicht lesbar) werden im Worker-Log mit `DISPATCH_FEHLER` bzw. `FEHLER_RUNS`
   markiert (`npx wrangler tail`) und, wenn das Secret `ERROR_WEBHOOK_URL` gesetzt ist, als JSON `{"text": ..., "content": ...}`
   dorthin gepostet (Slack/Discord/ntfy-kompatibel). 401 = Token abgelaufen/ungueltig.

## Token (fine-grained PAT, nur dieses Repo)
GitHub -> Settings -> Developer settings -> Personal access tokens -> Fine-grained tokens -> Generate new token
- Repository access: **Only select repositories** -> `flugwetter-ednh-data`
- Repository permissions: **Actions: Read and write** (Metadata: Read-only wird automatisch gesetzt), sonst nichts
- Ablauf: das jetzige Token gilt bis **08.03.2027** (Erinnerung im Kalender setzen; ein abgelaufenes Token zeigt der Worker
  als Fehler im Log). Erneuern und Alternativen: `docs/betrieb.md`

## Einrichtung
Kurzform: `worker\setup.ps1` ausfuehren (Login, Token verdeckt abfragen, Secret setzen, deployen). Einzeln:
```powershell
cd worker
npx wrangler login
npx wrangler secret put GITHUB_TOKEN      # Token einfuegen, landet nur bei Cloudflare
npx wrangler secret put ERROR_WEBHOOK_URL # optional: Fehler-Webhook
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
Ablaufdatum, Erneuerung und Alternativen (GitHub App) stehen im Hauptprojekt unter `docs/betrieb.md`.
