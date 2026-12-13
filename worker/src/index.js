// Zweite, von GitHub-Cron unabhaengige Ausloesung des Workflows "update.yml".
// Cloudflare ruft scheduled() alle 30 min auf. Der Worker startet den Workflow per workflow_dispatch,
// aber nur wenn (a) icond2.json aelter als MIN_AGE_MIN ist und (b) nicht schon ein Lauf laeuft/wartet.
// Secret GITHUB_TOKEN: fine-grained PAT, nur dieses Repo, nur "Actions: Read and write".
// Optionales Secret ERROR_WEBHOOK_URL: bei Fehlern (z. B. 401 = Token abgelaufen) wird dorthin ein JSON {text, content} gepostet.

const UA = "flugwetter-ednh-trigger/1.1";
const ACTIVE = new Set(["queued", "in_progress", "waiting", "requested", "pending"]);
const STUCK_MIN = 60; // ein "aktiver" Lauf, der aelter ist, gilt als haengend (Workflow-Timeout 45 min) und blockiert nicht

const ghHeaders = (env) => ({
  Authorization: `Bearer ${env.GITHUB_TOKEN}`,
  Accept: "application/vnd.github+json",
  "X-GitHub-Api-Version": "2022-11-28",
  "User-Agent": UA,
});

export async function dataAgeMin(env) {
  const url = `https://raw.githubusercontent.com/${env.REPO}/${env.REF}/icond2.json?t=${Date.now()}`;
  const r = await fetch(url, { headers: { "User-Agent": UA, "Cache-Control": "no-cache" } });
  if (!r.ok) throw new Error(`icond2.json HTTP ${r.status}`);
  const j = await r.json();
  const t = Date.parse(j.generated_at || (j.stand || "").replace(/Z$/, ":00Z"));
  if (!Number.isFinite(t)) throw new Error("generated_at fehlt oder ungueltig");
  return (Date.now() - t) / 60000;
}

/** Laeuft oder wartet schon ein Lauf von update.yml? -> {active: bool, run?} ; wirft bei API-Fehlern (Aufrufer startet dann trotzdem). */
export async function activeRun(env) {
  const url = `https://api.github.com/repos/${env.REPO}/actions/workflows/${env.WORKFLOW}/runs?per_page=3`;
  const r = await fetch(url, { headers: ghHeaders(env) });
  if (!r.ok) throw new Error(`runs HTTP ${r.status}: ${(await r.text()).slice(0, 200)}`);
  const j = await r.json();
  const now = Date.now();
  for (const run of j.workflow_runs || []) {
    if (!ACTIVE.has(run.status)) continue;
    const ageMin = (now - Date.parse(run.created_at)) / 60000;
    if (Number.isFinite(ageMin) && ageMin > STUCK_MIN) continue; // haengender Lauf: ignorieren
    return { active: true, run: { id: run.id, status: run.status, event: run.event, ageMin } };
  }
  return { active: false };
}

export async function dispatch(env) {
  const url = `https://api.github.com/repos/${env.REPO}/actions/workflows/${env.WORKFLOW}/dispatches`;
  const init = {
    method: "POST",
    headers: { ...ghHeaders(env), "Content-Type": "application/json" },
    body: JSON.stringify({ ref: env.REF }),
  };
  let r = await fetch(url, init);
  if (r.status >= 500) r = await fetch(url, init); // ein Wiederholungsversuch bei GitHub-Fehlern
  if (r.status !== 204) {
    const e = new Error(`dispatch HTTP ${r.status}: ${(await r.text()).slice(0, 300)}`);
    e.status = r.status;
    throw e;
  }
}

/** Fehler im Log markieren (Suchbegriff DISPATCH_FEHLER bzw. FEHLER_*) und optional an den Webhook melden. */
export async function reportError(env, tag, err, status) {
  const hint = status === 401 || status === 403 ? " - GITHUB_TOKEN ungueltig/abgelaufen? (Token erneuern: worker/README.md)" : "";
  const text = `Flugwetter-Worker ${tag}: ${String(err && err.message ? err.message : err)}${hint}`;
  console.error(`${tag} ${text}`);
  if (env.ERROR_WEBHOOK_URL) {
    try {
      await fetch(env.ERROR_WEBHOOK_URL, {
        method: "POST",
        headers: { "Content-Type": "application/json", "User-Agent": UA },
        body: JSON.stringify({ text, content: text }),
      });
    } catch (e) {
      console.error("FEHLER_WEBHOOK", String(e));
    }
  }
}

export async function run(env, why) {
  const min = Number(env.MIN_AGE_MIN ?? 5);
  let age = null;
  try {
    age = await dataAgeMin(env);
  } catch (e) {
    console.log("Alter nicht lesbar, starte sicherheitshalber:", String(e));
  }
  if (age !== null && min > 0 && age < min) {
    console.log(`${why}: Daten ${age.toFixed(1)} min alt (< ${min}) - kein Start noetig`);
    return { dispatched: false, reason: "frisch", age };
  }
  try {
    const a = await activeRun(env);
    if (a.active) {
      console.log(`${why}: Lauf ${a.run.id} (${a.run.status}, ${a.run.event}, seit ${a.run.ageMin.toFixed(1)} min) - kein neuer Start (Datenalter ${age === null ? "unbekannt" : age.toFixed(1) + " min"})`);
      return { dispatched: false, reason: "laeuft", age };
    }
  } catch (e) {
    // Lauf-Liste nicht lesbar: lieber doppelt starten (concurrency reiht ein) als gar nicht
    await reportError(env, "FEHLER_RUNS", e, Number(/HTTP (\d+)/.exec(String(e.message))?.[1]));
  }
  try {
    await dispatch(env);
  } catch (e) {
    await reportError(env, "DISPATCH_FEHLER", e, e.status);
    return { dispatched: false, reason: "fehler", age, error: String(e.message || e) };
  }
  console.log(`${why}: workflow_dispatch gesendet (Datenalter ${age === null ? "unbekannt" : age.toFixed(1) + " min"})`);
  return { dispatched: true, age };
}

export default {
  async scheduled(event, env, ctx) {
    ctx.waitUntil(run(env, "cron"));
  },
  // GET / zeigt nur den Zustand; ausgeloest wird ausschliesslich per Cron.
  async fetch(request, env) {
    let age = null;
    try { age = await dataAgeMin(env); } catch (e) { age = String(e); }
    return Response.json({ worker: "flugwetter-ednh-trigger", repo: env.REPO, daten_alter_min: age, min_age_min: env.MIN_AGE_MIN });
  },
};
