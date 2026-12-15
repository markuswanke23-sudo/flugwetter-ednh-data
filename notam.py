"""VFR-NOTAMs fuer das Gebiet Oberpfaffenhofen–Friedrichshafen / Aalen–Alpenrand (via Autorouter / Eurocontrol EAD).

Optional: benoetigt AUTOROUTER_USER und AUTOROUTER_PASS als Umgebungsvariablen (GitHub Secrets).
Bei fehlenden Zugangsdaten oder API-Fehlern wird ein Hinweis zurueckgegeben, der Hauptlauf bricht nie ab.

Aufbau der Eintraege (items), Stand FMT 2:
  id        eindeutige Kennung der API (Zeichenkette), Schluessel fuer Doppelte und fuer die Karte
  nr        NOTAM-Nummer wie im Briefing, z. B. "C4577/26" (id ist nur die Datenbanknummer)
  loc       Ort (A-Feld): lokaler Platz, sonst FIR; orte = alle A-Orte, falls mehrere
  bis       Ende der Gueltigkeit (UTC); None bei PERM (die API liefert dann das Jahr 2038), perm = True
  est       Ende ist geschaetzt (EST)
  d, f, g   D)-Zeitplan, untere und obere Grenze (F/G) im Wortlaut; nur vorhanden, wenn das NOTAM sie hat
"""
import hashlib
import hmac
import json
import math
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from net import log

TOKEN_URL = "https://api.autorouter.aero/v1.0/oauth2/token"
NOTAM_URL = "https://api.autorouter.aero/v1.0/notam"
UA = "flugwetter-ednh/1.0"

# Alle in der Karte waehlbaren Plaetze (pipeline/plaetze.json) und weitere im Umland
AIRFIELDS = ("EDNH", "EDJA", "ETSL", "ETHA", "EDMA", "EDMO", "EDNY", "EDPA", "EDMN", "EDMK", "EDNL", "EDNT", "EDMJ", "EDNG", "EDNU",
             "EDMT", "EDTM", "EDTD", "EDMQ", "EDTY", "EDDS", "EDDM", "LSZR", "LOWI", "LOWS", "ETHL")
QUERY_ITEMAS = ("EDMM", "EDGG", "LOVV", "LSAS") + AIRFIELDS
HORIZONT_H = 120          # so weit voraus, wie das Flugfenster reicht
MAX_ITEMS = 150
FMT = 2                   # Aufbau der Eintraege; ein Zwischenergebnis mit anderem FMT wird nicht wiederverwendet
CACHE_MIN = 55            # so lange gilt ein erfolgreicher Abruf (Pipeline-Takt 30 min: Abruf etwa stuendlich)
PERM_TS = 2147483647      # endvalidity der API bei PERM (19.01.2038)

# Das Token gilt bei Autorouter mehrere Tage (zuletzt 259200 s), pro Konto sind nur 20 gleichzeitig gueltige erlaubt
# (https://www.autorouter.aero/wiki/api/authentication/). Ein neues Token je Lauf (stuendlich) haette das Limit nach rund
# 20 Stunden erreicht; darum wird es verschluesselt im Actions-Zwischenspeicher gehalten und wiederverwendet.
TOKEN_DATEI = "notam_token.enc"

# Rechteck um alle waehlbaren Plaetze: Donaueschingen bis Salzburg, Schwaebisch Hall bis Innsbruck
BBOX = {"lat_min": 47.15, "lat_max": 49.25, "lon_min": 8.40, "lon_max": 13.10}

# Reine IFR-Q-Codes (ILS/NDB/VOR/SID/STAR/IAP), fuer VFR uninteressant
IFR_Q23 = {
    "IC", "ID", "IG", "IL", "IM", "IN", "IS", "IT", "IU", "IW", "IX",
    "PA", "PD", "PE", "PF", "PH", "PI", "PK", "PL", "PM", "PO", "PR", "PT", "PU", "PX", "PZ",
}
PRIO1_Q23 = {"FA", "MR", "RT", "RR", "RD", "RP", "RA", "AR", "AF", "AT"}
PRIO1_Q45 = {"LC", "LT", "AW", "CA", "XX", "AU"}


def _decode_coord(val):
    """Autorouter liefert Koordinaten teils als skalierte Ganzzahl (1<<30 entspricht 90 Grad), teils als Dezimalgrad."""
    if val is None:
        return None
    try:
        v = float(val)
    except (TypeError, ValueError):
        return None
    if abs(v) > 100000:
        return v * 90.0 / (1 << 30)
    if abs(v) > 180:
        return v / 60.0
    return v


def _in_bbox(lat, lon, radius_nm=0):
    if lat is None or lon is None:
        return False
    pad_lat = min(max(float(radius_nm or 0), 0.0), 60.0) / 60.0
    pad_lon = pad_lat / max(0.3, math.cos(math.radians(48.0)))
    return (
        BBOX["lat_min"] - pad_lat <= lat <= BBOX["lat_max"] + pad_lat
        and BBOX["lon_min"] - pad_lon <= lon <= BBOX["lon_max"] + pad_lon
    )


def _norm_fl(val):
    """Normalisiert lower/upper auf Flight Level (0..999). Autorouter nutzt FL (z. B. 0, 65, 100, 999)."""
    if val is None:
        return None
    try:
        v = int(val)
    except (TypeError, ValueError):
        return None
    if v >= 1000:
        return v // 100
    return max(0, v)


def _alt_text(lo, hi):
    if lo is None and hi is None:
        return ""
    s_lo = "GND" if (lo is None or lo <= 0) else f"FL{lo:03d}"
    s_hi = "UNL" if (hi is None or hi >= 999) else f"FL{hi:03d}"
    return f"{s_lo}–{s_hi}"


def _classify(code23, code45, text):
    q23 = (code23 or "").upper()
    q45 = (code45 or "").upper()
    up = (text or "").upper()
    if q23.startswith("R") or "ED-R" in up or "RESTRICTED" in up or "PROHIBITED" in up:
        return "Luftraum / ED-R", 1
    if q23 in ("FA", "MR", "MT", "MX", "FM", "FU") or "CLSD" in up or "CLOSED" in up:
        prio = 1 if ("CLSD" in up or "CLOSED" in up or q45 in PRIO1_Q45) else 2
        return "Platz / Piste", prio
    if q23.startswith("W") or "PJE" in up or "PARACHUT" in up or "UAS" in up or "DRONE" in up or "AEROBAT" in up or "GLIDER" in up:
        return "Aktivität / VFR", 2
    if q23.startswith("A"):
        return "Luftraum", 2 if q45 not in PRIO1_Q45 else 1
    if q23.startswith("O"):
        return "Hindernis", 3
    if q23.startswith("L") or q23.startswith("F"):
        return "Platz-Info", 3
    return "VFR-Hinweis", 3


def _w(key, ganz=False):
    """Suchmuster fuer ein Stichwort im englischen NOTAM-Text: nie mitten in einem Wort beginnen (FLIGHT enthaelt LIGHT, nicht gemeint);
    mit ganz=True darf auch kein Buchstabe folgen (INFO, nicht INFORMATION)."""
    return r"(?<![A-Z])" + re.escape(key) + (r"(?![A-Z])" if ganz else "")


# (alle|eines, Stichwoerter, Anzeige): erste passende Zeile gewinnt, Reihenfolge wie bisher
_KURZ_REGELN = (
    ("eines", (_w("AD CLSD"), _w("AERODROME CLSD"), _w("AD CLOSED")), "Platz geschlossen"),
    ("alle", (_w("RWY"), _w("CLSD")), "Piste gesperrt"),
    ("alle", (_w("TWY"), _w("CLSD")), "Rollweg gesperrt"),
    ("eines", (_w("ED-R"), _w("RESTRICTED AREA"), _w("TEMPO RESTRICTED")), "Beschränkungsgebiet (ED-R)"),
    ("eines", (_w("PROHIBITED"),), "Flugbeschränkung"),
    ("eines", (_w("PJE", True), _w("PARACHUT")), "Fallschirmspringen"),
    ("eines", (_w("UAS", True), _w("DRONE"), _w("UNMANNED")), "Drohnen / UAS"),
    ("eines", (_w("AEROBAT"),), "Kunstflug"),
    ("eines", (_w("GLIDER"), _w("GLIDING")), "Segelflug-Aktivität"),
    ("eines", (_w("MODEL", True), _w("MODELS", True)), "Modellflug"),
    ("eines", (_w("CRANE"), _w("OBST")), "Hindernis / Kran"),
    ("eines", (_w("FUEL"), _w("AVGAS"), _w("MOGAS")), "Kraftstoff / Tanken"),
    ("eines", (_w("FREQ"), _w("TWR", True), _w("INFO", True), _w("RADIO", True)), "Funk / Frequenz"),
    ("eines", (_w("LGT"), _w("LIGHT")), "Befeuerung"),
    ("eines", (_w("WIP", True), _w("WORK IN PROGRESS"), _w("GRASS CUT"), _w("MOWING")), "Bau- / Platzarbeiten"),
    ("eines", (_w("BIRD"),), "Vogelschlag-Warnung"),
)


def _short_summary(kat, text):
    """Erzeugt einen knappen deutschen Stichpunkt fuer die zugeklappte NOTAM-Zeile."""
    up = (text or "").upper()
    for modus, muster, label in _KURZ_REGELN:
        treffer = [re.search(m, up) is not None for m in muster]
        if all(treffer) if modus == "alle" else any(treffer):
            return label
    s = (text or "").split(".")[0].strip()
    return (s[:47].rstrip() + "…") if len(s) > 50 else (s or kat)


def _iso_ts(epoch):
    if epoch is None:
        return None
    try:
        return datetime.fromtimestamp(int(epoch), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError, OSError):
        return None


def _orte(r):
    """A-Orte der Zeile. Die API liefert itema als Liste (["EDGG", "EDMM"]); Zeichenkette und fehlendes Feld (dann die FIR) bleiben erlaubt."""
    roh = r.get("itema")
    if isinstance(roh, str):
        roh = [roh]
    orte = [str(x).upper().strip() for x in (roh or []) if str(x).strip()]
    if not orte:
        fir = str(r.get("fir") or "").upper().strip()
        orte = [fir] if fir else []
    return orte


def _hauptort(orte):
    """Anzeigeort: ein lokaler Platz vor einer FIR vor dem ersten Eintrag."""
    for o in orte:
        if o in AIRFIELDS:
            return o
    for o in orte:
        if o in QUERY_ITEMAS:
            return o
    return orte[0] if orte else ""


def _nr(r):
    """NOTAM-Nummer wie im Briefing (Serie, vierstellige Nummer, Jahr), z. B. C4577/26."""
    try:
        return f"{str(r['series']).strip()}{int(r['number']):04d}/{int(r['year']) % 100:02d}"
    except (KeyError, TypeError, ValueError):
        return None


def _feld(v):
    s = " ".join(str(v or "").split())
    return s or None


def filter_vfr_notams(rows, now_ts):
    """Filtert Autorouter-NOTAM-Zeilen auf VFR-relevante Meldungen im Gebiet EDMO–EDNY / EDMA–Alpenrand."""
    af_set = set(AIRFIELDS)
    seen = set()
    out = []
    for r in rows or []:
        nid = str(r.get("id") or r.get("series", "") + str(r.get("number", ""))).strip()
        if not nid or nid in seen:
            continue
        orte = _orte(r)
        loc = _hauptort(orte)
        if not loc:
            continue

        # Traffic-Filter: reine IFR-NOTAMs (nur "I") verwerfen
        traffic = r.get("traffic")
        if isinstance(traffic, list):
            t_str = "".join(str(x) for x in traffic).upper()
        else:
            t_str = str(traffic or "").upper()
        if t_str and "V" not in t_str:
            continue

        q23 = str(r.get("code23") or "").upper()
        q45 = str(r.get("code45") or "").upper()
        if q23 in IFR_Q23:
            continue

        lo = _norm_fl(r.get("lower"))
        hi = _norm_fl(r.get("upper"))
        if lo is not None and lo > 100:
            continue

        # Gebietsfilter: lokale Plaetze immer, FIR EDMM nur innerhalb BBOX (ohne riesige Gesamt-FIR-Meldungen)
        is_local_af = loc in af_set
        if not is_local_af:
            rad = r.get("radius") or 0
            try:
                rad = float(rad)
            except (TypeError, ValueError):
                rad = 0
            if rad >= 150:
                continue
            lat = _decode_coord(r.get("lat"))
            lon = _decode_coord(r.get("lon"))
            if not _in_bbox(lat, lon, rad):
                continue

        txt = " ".join(str(r.get("iteme") or r.get("text") or "").split())
        if not txt:
            continue
        if len(txt) > 1200:
            txt = txt[:1197].rstrip() + "…"

        start_ts = r.get("startvalidity")
        end_ts = r.get("endvalidity")
        perm = False
        if end_ts is not None:
            try:
                perm = int(end_ts) >= PERM_TS
                if int(end_ts) < now_ts:
                    continue
            except (TypeError, ValueError):
                pass
        aktiv = True
        if start_ts is not None:
            try:
                aktiv = int(start_ts) <= now_ts
            except (TypeError, ValueError):
                pass

        kat, prio = _classify(q23, q45, txt)
        lat, lon = _decode_coord(r.get("lat")), _decode_coord(r.get("lon"))
        try:
            radius_nm = float(r.get("radius")) if r.get("radius") is not None else None
        except (TypeError, ValueError):
            radius_nm = None
        seen.add(nid)
        item = {
            "id": nid,
            "nr": _nr(r),
            "loc": loc,
            "q": (q23 + q45) or None,
            "kat": kat,
            "kurz": _short_summary(kat, txt),
            "prio": prio,
            "aktiv": aktiv,
            "von": _iso_ts(start_ts),
            "bis": None if perm else _iso_ts(end_ts),
            "perm": perm,
            "est": str(r.get("estimation") or "").upper() == "EST",
            "hoehe": _alt_text(lo, hi),
            "lat": None if lat is None else round(lat, 4),       # Mittelpunkt und Radius fuer Entfernung und Betroffenheit
            "lon": None if lon is None else round(lon, 4),
            "radius_nm": radius_nm,
            "lo_fl": lo,
            "text": txt,
        }
        if len(orte) > 1:
            item["orte"] = orte
        for k, feld in (("d", "itemd"), ("f", "itemf"), ("g", "itemg")):       # Zeitplan und Grenzen, die im E-Text fehlen
            v = _feld(r.get(feld))
            if v:
                item[k] = v
        out.append(item)

    def naehe(x):       # Entfernung von EDNH in Grad, nur fuer die Auswahl beim Kuerzen
        if x["loc"] == "EDNH":
            return 0.0
        if x["lat"] is None or x["lon"] is None:
            return 9.0
        return math.hypot(x["lat"] - 48.01, (x["lon"] - 10.60) * math.cos(math.radians(48.0)))

    def sort_key(x):
        loc_rank = 0 if x["loc"] == "EDNH" else 1 if x["loc"] in af_set else 2
        return (0 if x["aktiv"] else 1, x["prio"], loc_rank, x["loc"], x["id"])

    if len(out) > MAX_ITEMS:
        out = sorted(out, key=lambda x: (naehe(x), x["prio"], x["id"]))[:MAX_ITEMS]
    out.sort(key=sort_key)
    return out


class NotamHttpFehler(RuntimeError):
    """HTTP-Fehler der Autorouter-API (code = Statuscode), die Meldung enthaelt nie Zugangsdaten."""

    def __init__(self, code, text):
        super().__init__(text)
        self.code = code


def _http_fehler(prefix, e):
    detail = ""
    try:
        detail = e.read().decode("utf-8", errors="ignore").strip()[:200]
    except Exception:
        pass
    return NotamHttpFehler(e.code, f"{prefix} HTTP {e.code}{(': ' + detail) if detail else ''}")


def _token_anfordern(user, password, timeout=20):
    """-> (Token, Gueltigkeit in Sekunden)"""
    body = urllib.parse.urlencode({
        "grant_type": "client_credentials",
        "client_id": user,
        "client_secret": password,
    }).encode("utf-8")
    req = urllib.request.Request(
        TOKEN_URL,
        data=body,
        headers={"User-Agent": UA, "Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            j = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise _http_fehler("Token", e) from e
    tok = j.get("access_token")
    if not tok:
        raise RuntimeError("Autorouter: kein access_token erhalten")
    try:
        gueltig = int(j.get("expires_in") or 3600)
    except (TypeError, ValueError):
        gueltig = 3600
    return tok, gueltig


def _get_token(user, password, timeout=20):
    return _token_anfordern(user, password, timeout)[0]


# ---- Token zwischen den Laeufen behalten (verschluesselt, Schluessel aus den Zugangsdaten; nie im Klartext auf der Platte) ----
def _schluessel(user, pw):
    return hashlib.sha256(("notam-token-v1\0" + user + "\0" + pw).encode("utf-8")).digest()


def _strom(key, nonce, n):
    out = bytearray()
    zaehler = 0
    while len(out) < n:
        out += hmac.new(key, b"enc" + nonce + zaehler.to_bytes(4, "big"), hashlib.sha256).digest()
        zaehler += 1
    return bytes(out[:n])


def _token_speichern(pfad, user, pw, token, gueltig_bis):
    try:
        key, nonce = _schluessel(user, pw), os.urandom(16)
        klar = json.dumps({"t": token, "bis": int(gueltig_bis)}).encode("utf-8")
        ct = bytes(a ^ b for a, b in zip(klar, _strom(key, nonce, len(klar))))
        tag = hmac.new(key, b"tag" + nonce + ct, hashlib.sha256).digest()
        Path(pfad).write_bytes(nonce + tag + ct)
    except Exception:  # noqa: BLE001
        log("NOTAM: Token konnte nicht zwischengespeichert werden")


def _token_laden(pfad, user, pw, now_ts):
    """-> Token oder None (Datei fehlt, beschaedigt, fremde Zugangsdaten oder abgelaufen)."""
    try:
        p = Path(pfad)
        if not p.is_file():
            return None
        roh = p.read_bytes()
        nonce, tag, ct = roh[:16], roh[16:48], roh[48:]
        key = _schluessel(user, pw)
        if not hmac.compare_digest(tag, hmac.new(key, b"tag" + nonce + ct, hashlib.sha256).digest()):
            return None
        d = json.loads(bytes(a ^ b for a, b in zip(ct, _strom(key, nonce, len(ct)))).decode("utf-8"))
        return d["t"] if int(d["bis"]) > now_ts and d.get("t") else None
    except Exception:  # noqa: BLE001
        return None


def _token_neu(user, pw, now_ts):
    tok, gueltig = _token_anfordern(user, pw)
    log(f"NOTAM: neues Token, gueltig {gueltig / 3600:.0f} h")
    bis = now_ts + gueltig - min(3600, gueltig // 4)          # Sicherheitsabstand zum Ablauf
    if bis > now_ts:
        _token_speichern(TOKEN_DATEI, user, pw, tok, bis)
    return tok


def _fetch_rows(token, now_ts, horizon_h=HORIZONT_H, timeout=25):
    rows = []
    itemas = urllib.parse.quote(json.dumps(list(QUERY_ITEMAS), separators=(",", ":")))
    end_ts = int(now_ts + horizon_h * 3600)
    for offset in range(0, 1000, 100):
        url = f"{NOTAM_URL}?itemas={itemas}&startvalidity={int(now_ts)}&endvalidity={end_ts}&offset={offset}&limit=100"
        req = urllib.request.Request(
            url,
            headers={"User-Agent": UA, "Authorization": f"Bearer {token}", "Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                j = json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            raise _http_fehler("NOTAM", e) from e
        batch = j.get("rows") or []
        rows.extend(batch)
        total = int(j.get("total") or 0)
        if not batch or offset + len(batch) >= total:
            break
    return rows


HINWEIS_AUS = "NOTAM derzeit nicht verfügbar – DFS-Briefing nutzen"


def fetch(cfg, now):
    """Laedt VFR-NOTAMs fuer die Region. Gibt immer ein Dict mit ok/hinweis/items zurueck (bricht nie ab)."""
    user = os.environ.get("AUTOROUTER_USER", "").strip()
    pw = os.environ.get("AUTOROUTER_PASS", "").strip()
    if not user or not pw:
        log("NOTAM: AUTOROUTER_USER / AUTOROUTER_PASS fehlen")
        return {"ok": False, "konfiguriert": False, "hinweis": HINWEIS_AUS, "items": []}
    now_ts = int(now.timestamp())
    t0 = time.monotonic()
    try:
        tok = _token_laden(TOKEN_DATEI, user, pw, now_ts)
        aus_speicher = tok is not None
        if aus_speicher:
            log("NOTAM: Token aus dem Zwischenspeicher")
        else:
            tok = _token_neu(user, pw, now_ts)
        try:
            rows = _fetch_rows(tok, now_ts)
        except NotamHttpFehler as e:
            if e.code != 401 or not aus_speicher:
                raise
            log("NOTAM: gespeichertes Token abgelehnt (401), hole ein neues")
            rows = _fetch_rows(_token_neu(user, pw, now_ts), now_ts)
        items = filter_vfr_notams(rows, now_ts)
        log(f"NOTAM: {len(rows)} Zeilen, {len(items)} VFR-relevant, {time.monotonic() - t0:.1f} s")
        return {
            "ok": True,
            "konfiguriert": True,
            "fmt": FMT,
            "quelle": "Autorouter (Eurocontrol EAD)",
            "gebiet": "Donaueschingen–Salzburg / Schwäbisch Hall–Innsbruck (VFR bis FL100)",
            "stand": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "anzahl": len(items),
            "items": items,
        }
    except Exception as e:  # noqa: BLE001
        log(f"NOTAM-Abruf (Autorouter) nach {time.monotonic() - t0:.1f} s:", e)     # Einzelheiten nur ins Log, die Datei ist oeffentlich
        return {"ok": False, "konfiguriert": True, "hinweis": HINWEIS_AUS, "items": []}
