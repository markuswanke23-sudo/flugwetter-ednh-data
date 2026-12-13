// Zweite, von GitHub-Cron unabhaengige Ausloesung des Workflows "update.yml".
// Cloudflare ruft scheduled() alle 30 min auf. Der Worker startet den Workflow per workflow_dispatch,
// aber nur wenn (a) icond2.json aelter als MIN_AGE_MIN ist und (b) nicht schon ein Lauf laeuft/wartet.
// Anmeldung bei GitHub, eine von beiden:
//   a) Secrets GH_APP_ID, GH_APP_INSTALLATION_ID, GH_APP_PRIVATE_KEY (GitHub App; der Worker holt sich 1-Stunden-Tokens, nichts laeuft ab)
//   b) Secret GITHUB_TOKEN: fine-grained PAT, nur dieses Repo, nur "Actions: Read and write" (laeuft am 08.03.2027 ab, docs/token.md)
// Optionales Secret ERROR_WEBHOOK_URL: bei Fehlern (z. B. 401 = Token abgelaufen) wird dorthin ein JSON {text, content} gepostet.

const UA = "flugwetter-ednh-trigger/1.1";
const ACTIVE = new Set(["queued", "in_progress", "waiting", "requested", "pending"]);
const STUCK_MIN = 60; // ein "aktiver" Lauf, der aelter ist, gilt als haengend (Workflow-Timeout 45 min) und blockiert nicht

const apiHeaders = (token) => ({
  Authorization: `Bearer ${token}`,
  Accept: "application/vnd.github+json",
  "X-GitHub-Api-Version": "2022-11-28",
  "User-Agent": UA,
});
const ghHeaders = async (env) => apiHeaders(await githubToken(env));

// ---- GitHub App ----
const b64url = (bytes) => btoa(String.fromCharCode(...new Uint8Array(bytes))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
const text64 = (o) => b64url(new TextEncoder().encode(JSON.stringify(o)));
/** ASN.1-Element: Kennung + Laenge + Inhalt */
function der(tag, inhalt) {
  const n = inhalt.length;
  const laenge = n < 128 ? [n] : n < 256 ? [0x81, n] : [0x82, n >> 8, n & 255];
  return Uint8Array.from([tag, ...laenge, ...inhalt]);
}
/** PEM -> PKCS#8. GitHub liefert PKCS#1 ("BEGIN RSA PRIVATE KEY"), WebCrypto versteht nur PKCS#8: dann umhuellen. */
export function pkcs8(pem) {
  const roh = Uint8Array.from(atob(pem.replace(/-----[^-]+-----/g, "").replace(/\s+/g, "")), (c) => c.charCodeAt(0));
  if (!pem.includes("RSA PRIVATE KEY")) return roh;
  const rsa = [0x30, 0x0d, 0x06, 0x09, 0x2a, 0x86, 0x48, 0x86, 0xf7, 0x0d, 0x01, 0x01, 0x01, 0x05, 0x00];
  return der(0x30, [0x02, 0x01, 0x00, ...rsa, ...der(0x04, roh)]);
}
export async function appJwt(env, jetztS = Math.floor(Date.now() / 1000)) {
  const teil = `${text64({ alg: "RS256", typ: "JWT" })}.${text64({ iat: jetztS - 60, exp: jetztS + 540, iss: String(env.GH_APP_ID).trim() })}`;
  const key = await crypto.subtle.importKey("pkcs8", pkcs8(env.GH_APP_PRIVATE_KEY), { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" }, false, ["sign"]);
  return `${teil}.${b64url(await crypto.subtle.sign("RSASSA-PKCS1-v1_5", key, new TextEncoder().encode(teil)))}`;
}
let appToken = null;                                                  // {token, bis, app}
export const vergissAppToken = () => { appToken = null; };
export async function githubToken(env) {
  if (!env.GH_APP_ID || !env.GH_APP_INSTALLATION_ID || !env.GH_APP_PRIVATE_KEY) return env.GITHUB_TOKEN;
  const app = `${env.GH_APP_ID}/${env.GH_APP_INSTALLATION_ID}`;
  if (appToken && appToken.app === app && appToken.bis - Date.now() > 5 * 60000) return appToken.token;
  try {
    const r = await fetch(`https://api.github.com/app/installations/${String(env.GH_APP_INSTALLATION_ID).trim()}/access_tokens`,
      { method: "POST", headers: apiHeaders(await appJwt(env)) });
    if (r.status !== 201) throw new Error(`app token HTTP ${r.status}`);
    const j = await r.json();
    appToken = { token: j.token, bis: Date.parse(j.expires_at), app };
    return appToken.token;
  } catch (e) {
    if (!env.GITHUB_TOKEN) throw e;
    console.error("FEHLER_APP_TOKEN", String(e && e.message), "- nehme GITHUB_TOKEN");   // solange der PAT noch gilt
    return env.GITHUB_TOKEN;
  }
}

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
  const r = await fetch(url, { headers: await ghHeaders(env) });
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
    headers: { ...(await ghHeaders(env)), "Content-Type": "application/json" },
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
