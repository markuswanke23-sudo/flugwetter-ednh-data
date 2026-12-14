// Auslieferung der Flugwetter-Daten ueber Cloudflare, unabhaengig von GitHub.
//
//  GET  /icond2.json, /plaetze/<ICAO>.json, /warnungen/<ICAO>.json -> Datei aus dem Buendel (Workers KV), CORS offen
//  GET  /status                              -> Erzeugungszeit, Alter, Erzeuger (aus dem Schreibtor, sofort aktuell)
//  PUT  /buendel                             -> neues Buendel (Bearer PUBLISH_TOKEN = Hauptpipeline, RESERVE_TOKEN = NAS)
//  POST /test/alter?min=N, /test/alarm?min=N -> nur mit ADMIN_TOKEN (Secret nur waehrend eines Tests gesetzt)
//  Cron (alle 5 min)                         -> Alter der letzten Daten der HAUPTPIPELINE pruefen, Healthchecks pingen
//
// Buendel: 4 Byte Kopflaenge (big endian), Kopf als JSON
//   {"v":1,"generated_at":"...Z","regel_version":"...","dateien":{"icond2.json":[start,laenge],...}}, danach die Dateien.
// Geschrieben wird genau EIN KV-Wert je Lauf; der Worker schneidet je Platz die Datei heraus.
//
// Das Durable Object "Tor" reiht alle Schreibvorgaenge ein (KV allein kann das nicht): nur neuere Daten werden angenommen,
// die Reserve nur, wenn der gespeicherte Stand aelter als RESERVE_MIN_ALTER Minuten ist. So gibt es keine doppelte Veroeffentlichung.

const SCHLUESSEL = "buendel";
const MAX_BYTES = 24 * 1024 * 1024;            // KV-Grenze 25 MiB
const MAX_KOPF = 64 * 1024;
const DATEI = /^(icond2\.json|(plaetze|warnungen)\/[A-Z0-9]{4}\.json)$/;

const antwort = (o, status = 200) =>
  new Response(JSON.stringify(o), { status, headers: { "content-type": "application/json; charset=utf-8", "cache-control": "no-store", "access-control-allow-origin": "*" } });

const zahl = (v, d) => (Number.isFinite(Number(v)) && v !== "" && v != null ? Number(v) : d);
export const alterMin = (iso, jetzt = Date.now()) => (jetzt - Date.parse(iso)) / 60000;

/** Kopf eines Buendels lesen und pruefen; wirft bei ungueltigem Aufbau. */
export function leseKopf(bytes) {
  if (bytes.byteLength < 8) throw new Error("zu kurz");
  const n = new DataView(bytes.buffer, bytes.byteOffset, 4).getUint32(0);
  if (n < 2 || n > MAX_KOPF || 4 + n > bytes.byteLength) throw new Error("Kopflaenge ungueltig");
  const kopf = JSON.parse(new TextDecoder().decode(bytes.subarray(4, 4 + n)));
  if (kopf.v !== 1 || !Number.isFinite(Date.parse(kopf.generated_at))) throw new Error("Kopf ungueltig");
  const rest = bytes.byteLength - 4 - n;
  for (const [name, ort] of Object.entries(kopf.dateien || {})) {
    const [start, laenge] = ort;
    if (!DATEI.test(name) || !(start >= 0 && laenge > 0 && start + laenge <= rest)) throw new Error("Eintrag ungueltig: " + name);
  }
  if (!kopf.dateien || !kopf.dateien["icond2.json"]) throw new Error("icond2.json fehlt");
  return kopf;
}

/** Ein Lauf ohne Platz- oder Warnungsdateien (z. B. Open-Meteo gedrosselt) darf die gespeicherten nicht loeschen: dann bleiben sie,
 *  jede mit ihrer eigenen Zeit. Gleiches Verhalten wie beim Zweig 'plaetze' auf GitHub. Liefert das zu speichernde Buendel. */
export function behaltePlaetze(neu, alt) {
  const ordner = (n) => n.slice(0, n.indexOf("/") + 1);
  const kopfNeu = leseKopf(neu);
  const da = new Set(Object.keys(kopfNeu.dateien).map(ordner));
  const fehlt = ["plaetze/", "warnungen/"].filter((o) => !da.has(o));
  if (!alt || !fehlt.length) return { bytes: neu, kopf: kopfNeu };
  const dateiBereich = (b) => b.subarray(4 + new DataView(b.buffer, b.byteOffset, 4).getUint32(0));
  let kopfAlt;
  try { kopfAlt = leseKopf(alt); } catch { return { bytes: neu, kopf: kopfNeu }; }
  const behalten = Object.entries(kopfAlt.dateien).filter(([n]) => fehlt.includes(ordner(n)));
  if (!behalten.length) return { bytes: neu, kopf: kopfNeu };
  const teile = [
    ...Object.entries(kopfNeu.dateien).map(([n, [s, l]]) => [n, dateiBereich(neu).subarray(s, s + l)]),
    ...behalten.map(([n, [s, l]]) => [n, dateiBereich(alt).subarray(s, s + l)]),
  ];
  const dateien = {};
  let gesamt = 0;
  for (const [n, t] of teile) { dateien[n] = [gesamt, t.byteLength]; gesamt += t.byteLength; }
  const kopf = { ...kopfNeu, dateien };
  const roh = new TextEncoder().encode(JSON.stringify(kopf));
  const bytes = new Uint8Array(4 + roh.byteLength + gesamt);
  if (roh.byteLength > MAX_KOPF || bytes.byteLength > MAX_BYTES) return { bytes: neu, kopf: kopfNeu };
  new DataView(bytes.buffer).setUint32(0, roh.byteLength);
  bytes.set(roh, 4);
  let p = 4 + roh.byteLength;
  for (const [, t] of teile) { bytes.set(t, p); p += t.byteLength; }
  return { bytes, kopf };
}

/** Liest aus einem Strom nur, was gebraucht wird (icond2.json steht vorne: kein Laden des ganzen Buendels). */
function leser(strom) {
  const r = strom.getReader();
  let rest = new Uint8Array(0);
  async function lies(n, behalten = true) {
    const out = behalten ? new Uint8Array(n) : null;
    let da = 0;
    while (da < n) {
      if (!rest.byteLength) {
        const { value, done } = await r.read();
        if (done) throw new Error("Buendel abgeschnitten");
        rest = value;
      }
      const k = Math.min(n - da, rest.byteLength);
      if (out) out.set(rest.subarray(0, k), da);
      rest = rest.subarray(k);
      da += k;
    }
    return out;
  }
  return { lies, fertig: () => r.cancel().catch(() => {}) };
}

export async function ausschnitt(strom, name) {
  const l = leser(strom);
  try {
    const laenge = new DataView((await l.lies(4)).buffer).getUint32(0);
    if (laenge > MAX_KOPF) throw new Error("Kopflaenge ungueltig");
    const kopf = JSON.parse(new TextDecoder().decode(await l.lies(laenge)));
    const ort = kopf.dateien[name];
    if (!ort) return { kopf, daten: null };
    await l.lies(ort[0], false);
    return { kopf, daten: await l.lies(ort[1]) };
  } finally {
    await l.fertig();
  }
}

/** Vergleich ohne Zeitunterschiede je Zeichen; leeres/fehlendes Secret passt nie. */
export function gleich(a, b) {
  if (!a || !b) return false;
  const x = new TextEncoder().encode(a), y = new TextEncoder().encode(b);
  let d = x.length ^ y.length;
  for (let i = 0; i < x.length; i++) d |= x[i] ^ y[i % y.length];
  return d === 0;
}

function rolle(request, env) {
  const t = (request.headers.get("authorization") || "").replace(/^Bearer\s+/i, "");
  return gleich(t, env.PUBLISH_TOKEN) ? "haupt" : gleich(t, env.RESERVE_TOKEN) ? "reserve" : gleich(t, env.ADMIN_TOKEN) ? "admin" : null;
}

const tor = (env) => env.TOR.get(env.TOR.idFromName("tor"));

export class Tor {
  constructor(state, env) {
    this.state = state;
    this.env = env;
  }

  async fetch(request) {
    const url = new URL(request.url);
    const meta = await this.state.storage.get("meta");
    if (url.pathname === "/status") return antwort(meta || {});
    if (url.pathname === "/alter") {                                   // Test: Stand kuenstlich altern lassen (Daten bleiben)
      if (!meta) return antwort({ fehler: "noch keine Daten" }, 409);
      const min = Number(url.searchParams.get("min"));
      const damals = new Date(Date.now() - min * 60000).toISOString();
      await this.state.storage.put("meta", { ...meta, generated_at: damals, haupt_generated_at: damals, simuliert: true });
      return antwort({ simuliert_alter_min: min });
    }
    const wer = url.searchParams.get("rolle");
    const bytes = new Uint8Array(await request.arrayBuffer());
    let kopf;
    try {
      kopf = leseKopf(bytes);
    } catch (e) {
      return antwort({ fehler: "Buendel ungueltig: " + e.message }, 400);
    }
    if (alterMin(kopf.generated_at) < -10) return antwort({ fehler: "generated_at liegt in der Zukunft" }, 400);
    // blockConcurrencyWhile: Pruefen und Schreiben als ein Schritt, auch wenn zwei Absender gleichzeitig kommen
    return this.state.blockConcurrencyWhile(async () => {
      const alt = await this.state.storage.get("meta");
      // Lebenszeichen der Hauptpipeline, auch wenn die Reserve inzwischen Neueres geliefert hat
      let haupt = (alt && alt.haupt_generated_at) || null;
      if (wer === "haupt" && !(Date.parse(haupt) >= Date.parse(kopf.generated_at))) haupt = kopf.generated_at;
      if (alt && Date.parse(kopf.generated_at) <= Date.parse(alt.generated_at)) {
        if (haupt !== (alt.haupt_generated_at || null)) await this.state.storage.put("meta", { ...alt, haupt_generated_at: haupt });
        return antwort({ fehler: "nicht neuer", gespeichert: alt.generated_at }, 409);
      }
      const grenze = zahl(this.env.RESERVE_MIN_ALTER, 60);
      if (wer === "reserve" && alt && alterMin(alt.generated_at) <= grenze) return antwort({ fehler: "frisch", gespeichert: alt.generated_at }, 409);
      const vorher = alt ? await this.env.DATEN.get(SCHLUESSEL, { type: "arrayBuffer" }) : null;
      const ablage = behaltePlaetze(bytes, vorher && new Uint8Array(vorher));
      await this.env.DATEN.put(SCHLUESSEL, ablage.bytes);
      const neu = { generated_at: kopf.generated_at, haupt_generated_at: haupt, erzeuger: wer, regel_version: kopf.regel_version || null, veroeffentlicht_um: new Date().toISOString(), dateien: Object.keys(ablage.kopf.dateien).length };
      await this.state.storage.put("meta", neu);
      return antwort({ ok: true, ...neu });
    });
  }
}

export async function status(env) {
  const r = await tor(env).fetch("https://tor/status");
  const m = await r.json();
  return { ...m, alter_min: m.generated_at ? Math.round(alterMin(m.generated_at) * 10) / 10 : null };
}

/** Alarm ueber den Healthchecks-Check der Hauptpipeline: Ping "ok", solange ihre letzten Daten hoechstens ALARM_MIN alt sind.
 *  Die Reserve aendert daran nichts (sie haelt nur die Anzeige aktuell). Faellt der Worker selbst aus, bleiben die Pings aus
 *  und Healthchecks meldet sich nach seiner Gnadenfrist. Der Text steht in der Meldung von Healthchecks ("letzter Ping"). */
export async function ueberwache(env, simuliert = null) {
  const s = await status(env);
  const alter = simuliert ?? (s.haupt_generated_at ? Math.round(alterMin(s.haupt_generated_at)) : null);
  const grenze = zahl(env.ALARM_MIN, 90);
  const ok = alter !== null && alter <= grenze;
  const text = (ok ? `Hauptpipeline in Ordnung, Daten ${alter} min alt.`
    : `Hauptpipeline ohne Daten seit ${alter === null ? "unbekannt" : alter} min. Reserve auf der NAS übernimmt automatisch.`) + (simuliert === null ? "" : " (TEST)");
  if (!ok) console.error("DATENSTILLSTAND " + text);
  if (!env.HC_PING_URL) return { ok, alter, text, gepingt: false };
  try {
    const r = await fetch(env.HC_PING_URL.trim().replace(/\/$/, "") + (ok ? "" : "/fail"), { method: "POST", body: text, signal: AbortSignal.timeout(10000) });
    return { ok, alter, text, gepingt: r.ok };
  } catch (e) {
    console.error("FEHLER_HEALTHCHECK", String(e && e.message));   // ohne URL: die Ping-Adresse ist geheim
    return { ok, alter, text, gepingt: false };
  }
}

export default {
  async scheduled(event, env, ctx) {
    ctx.waitUntil(ueberwache(env));
  },

  async fetch(request, env) {
    const url = new URL(request.url);
    const pfad = url.pathname.replace(/^\//, "");
    if (request.method === "OPTIONS") return new Response(null, { status: 204, headers: { "access-control-allow-origin": "*", "access-control-allow-methods": "GET" } });
    if (request.method === "PUT" && pfad === "buendel") {
      const wer = rolle(request, env);
      if (wer !== "haupt" && wer !== "reserve") return antwort({ fehler: "nicht berechtigt" }, 401);
      if (Number(request.headers.get("content-length") || 0) > MAX_BYTES) return antwort({ fehler: "zu gross" }, 413);
      const body = await request.arrayBuffer();
      if (body.byteLength > MAX_BYTES) return antwort({ fehler: "zu gross" }, 413);
      return tor(env).fetch(`https://tor/schreiben?rolle=${wer}`, { method: "POST", body });
    }
    if (request.method === "POST" && pfad.startsWith("test/")) {
      if (rolle(request, env) !== "admin") return antwort({ fehler: "nicht berechtigt" }, 401);
      const min = Number(url.searchParams.get("min"));
      if (!(min >= 0 && min <= 240)) return antwort({ fehler: "min 0..240" }, 400);
      if (pfad === "test/alter") return tor(env).fetch(`https://tor/alter?min=${min}`);
      if (pfad === "test/alarm") return antwort(await ueberwache(env, min));
      return antwort({ fehler: "unbekannt" }, 404);
    }
    if (request.method !== "GET" && request.method !== "HEAD") return antwort({ fehler: "nicht erlaubt" }, 405);
    if (pfad === "status" || pfad === "") return antwort(await status(env));
    if (!DATEI.test(pfad)) return antwort({ fehler: "unbekannt" }, 404);
    const strom = await env.DATEN.get(SCHLUESSEL, { type: "stream", cacheTtl: 60 });
    if (!strom) return antwort({ fehler: "noch keine Daten" }, 404);
    const { kopf, daten } = await ausschnitt(strom, pfad);
    if (!daten) return antwort({ fehler: "Platz nicht vorhanden" }, 404);
    return new Response(daten, {
      headers: {
        "content-type": "application/json; charset=utf-8",
        "cache-control": "no-cache",
        "access-control-allow-origin": "*",
        "x-generated-at": kopf.generated_at,
      },
    });
  },
};
