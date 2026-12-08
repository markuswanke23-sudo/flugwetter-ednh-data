// Zweite, von GitHub-Cron unabhaengige Ausloesung des Workflows "update.yml".
// Cloudflare ruft scheduled() alle 30 min auf. Der Worker startet den Workflow per workflow_dispatch,
// aber nur wenn icond2.json aelter als MIN_AGE_MIN ist (sonst waere jeder Lauf doppelt).
// Secret GITHUB_TOKEN: fine-grained PAT, nur dieses Repo, nur "Actions: Read and write".

const UA = "flugwetter-ednh-trigger/1.0";

async function dataAgeMin(env) {
  const url = `https://raw.githubusercontent.com/${env.REPO}/${env.REF}/icond2.json?t=${Date.now()}`;
  const r = await fetch(url, { headers: { "User-Agent": UA, "Cache-Control": "no-cache" } });
  if (!r.ok) throw new Error(`icond2.json HTTP ${r.status}`);
  const j = await r.json();
  const t = Date.parse(j.generated_at || (j.stand || "").replace(/Z$/, ":00Z"));
  if (!Number.isFinite(t)) throw new Error("generated_at fehlt oder ungueltig");
  return (Date.now() - t) / 60000;
}

async function dispatch(env) {
  const url = `https://api.github.com/repos/${env.REPO}/actions/workflows/${env.WORKFLOW}/dispatches`;
  const init = {
    method: "POST",
    headers: {
      Authorization: `Bearer ${env.GITHUB_TOKEN}`,
      Accept: "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": UA,
      "Content-Type": "application/json",
    },
    body: JSON.stringify({ ref: env.REF }),
  };
  let r = await fetch(url, init);
  if (r.status >= 500) r = await fetch(url, init);      // ein Wiederholungsversuch bei GitHub-Fehlern
  if (r.status !== 204) throw new Error(`dispatch HTTP ${r.status}: ${(await r.text()).slice(0, 300)}`);
}

async function run(env, why) {
  const min = Number(env.MIN_AGE_MIN ?? 20);
  let age = null;
  try {
    age = await dataAgeMin(env);
  } catch (e) {
    console.log("Alter nicht lesbar, starte sicherheitshalber:", String(e));
  }
  if (age !== null && min > 0 && age < min) {
    console.log(`${why}: Daten ${age.toFixed(1)} min alt (< ${min}) - kein Start noetig`);
    return { dispatched: false, age };
  }
  await dispatch(env);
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
