"""Amtliche DWD-Warnungen je Platz -> <ausgabe>/warnungen/<ICAO>.json (Anzeige in der Karte, ohne Einfluss auf die Bewertung).

Quelle: opendata.dwd.de/weather/alerts/cap, Verzeichnis DISTRICT_DWD_STAT, Sprache DE:
  DISTRICT = Landkreis-Ebene (traegt alle Warnungen der enthaltenen Gemeinden, also eher eine zu viel als eine zu wenig),
  DWD      = Aktualisierungsregeln des DWD (wie die WarnWetter-App), STAT = vollstaendiger Stand aller gueltigen Warnungen
             (DIFF enthaelt nur die Aenderungen seit der letzten Ausgabe und braeuchte eine lueckenlose Fortschreibung).
Ob eine Warnung einen Platz trifft, entscheidet der Punkt im Polygon (abzueglich EXCLUDE_POLYGON), nie der Name.

Rueckfall: DWD direkt -> Bright Sky -> zuletzt veroeffentlichter Stand (behaelt seine Zeit) -> "nicht verfuegbar".
Eine Datei ohne Daten heisst nie "keine Warnungen": dann steht verfuegbar=false mit Grund darin.

Aufruf:  python warnungen.py [Ausgabeverzeichnis]
"""
import io
import json
import os
import re
import sys
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

import net
from fwutil import iso
from net import log

NS = {"c": "urn:oasis:names:tc:emergency:cap:1.2"}
DWD_URL = "https://opendata.dwd.de/weather/alerts/cap/DISTRICT_DWD_STAT/"
DWD_NAME = re.compile(r'href="(Z_CAP_C_EDZW_(\d{14})_PVW_STATUS_PREMIUMDWD_DISTRICT_DE\.zip)"')
BRIGHTSKY_URL = "https://api.brightsky.dev/alerts?lat={lat}&lon={lon}"
VORHER_URL = "https://flugwetter-ednh-daten.markus-wanke23.workers.dev/warnungen/{icao}.json"
VERALTET_MIN = 60
ABBRUCH_NACH = 3          # so viele Fehlschlaege in Folge, dann die uebrigen Plaetze nicht mehr versuchen
STUFEN = {"minor": 1, "moderate": 2, "severe": 3, "extreme": 4}


def im_dwd_gebiet(p):
    """Der DWD warnt nur fuer Deutschland (ICAO ED.. und ET..); fuer LS.., LO.. gibt es keine Aussage."""
    return str(p.get("icao", "")).upper()[:2] in ("ED", "ET")


def _zeit(s):
    """CAP-/JSON-Zeit mit Zeitzone -> datetime (UTC); None bei fehlendem oder unlesbarem Wert."""
    try:
        t = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t.replace(tzinfo=timezone.utc) if t.tzinfo is None else t.astimezone(timezone.utc)


def kurz(text, laenge=300):
    t = " ".join(str(text or "").split())
    return t if len(t) <= laenge else t[:laenge].rsplit(" ", 1)[0] + " …"


def punkte(text):
    """'lat,lon lat,lon ...' -> [(lat, lon), ...]"""
    return [(float(a), float(b)) for a, b in (paar.split(",") for paar in (text or "").split())]


def im_ring(lat, lon, ring):
    """Punkt im Polygon (Strahlverfahren)."""
    drin = False
    for (a1, o1), (a2, o2) in zip(ring, ring[1:] + ring[:1]):
        if (a1 > lat) != (a2 > lat) and lon < o1 + (lat - a1) / (a2 - a1) * (o2 - o1):
            drin = not drin
    return drin


def lies_meldung(xml):
    """CAP-Datei -> Meldung mit Gebieten; None fuer Uebungen, Tests, Stornos und Aufhebungen."""
    r = ET.fromstring(xml)

    def txt(e, name):
        return (e.findtext("c:" + name, default="", namespaces=NS) or "").strip()

    if txt(r, "status") != "Actual" or txt(r, "msgType") == "Cancel":
        return None
    infos = r.findall("c:info", NS)
    info = next((i for i in infos if txt(i, "language").lower().startswith("de")), infos[0] if infos else None)
    if info is None or txt(info, "responseType") == "AllClear":
        return None
    gebiete = []
    for a in info.findall("c:area", NS):
        ringe = [punkte(p.text) for p in a.findall("c:polygon", NS)]
        loecher = [punkte(g.findtext("c:value", namespaces=NS)) for g in a.findall("c:geocode", NS)
                   if (g.findtext("c:valueName", namespaces=NS) or "").strip() == "EXCLUDE_POLYGON"]
        gebiete.append({"name": txt(a, "areaDesc"), "ringe": ringe, "loecher": loecher})
    return {"ereignis": txt(info, "event"), "stufe": txt(info, "severity").lower(), "beginn": _zeit(txt(info, "onset") or txt(info, "effective")),
            "ende": _zeit(txt(info, "expires")), "ueberschrift": txt(info, "headline"), "beschreibung": kurz(txt(info, "description")), "gebiete": gebiete}


def trifft(meldung, lat, lon):
    """Namen der Warngebiete der Meldung, in denen der Punkt liegt (Loecher ausgenommen)."""
    return [g["name"] for g in meldung["gebiete"]
            if any(im_ring(lat, lon, r) for r in g["ringe"]) and not any(im_ring(lat, lon, h) for h in g["loecher"])]


def lade_dwd(url=DWD_URL, holen=None):
    """Juengster vollstaendiger Stand -> (Meldungen, Zeit der DWD-Ausgabe). Wirft, wenn er nicht abrufbar oder unbrauchbar ist."""
    holen = holen or net.get
    liste = DWD_NAME.findall(holen(url, 30, retries=2).decode("utf-8", "replace"))
    if not liste:
        raise ValueError("kein Stand im Verzeichnis")
    name, stempel = max(liste, key=lambda x: x[1])
    stand = datetime.strptime(stempel, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
    z = zipfile.ZipFile(io.BytesIO(holen(url + name, 60, retries=2)))         # ohne Warnungen ist das Archiv leer
    meldungen = [m for m in (lies_meldung(z.read(n)) for n in z.namelist() if n.endswith(".xml")) if m]
    return meldungen, stand


def _ordne(warnungen, now):
    """Abgelaufene und doppelte weglassen; hoechste Stufe zuerst, dann nach Beginn."""
    out, schon = [], set()
    for w in sorted(warnungen, key=lambda w: (-STUFEN.get(w["stufe"], 0), w["beginn"] or "", w["ereignis"])):
        ende = _zeit(w["ende"]) if w["ende"] else None
        if ende is not None and ende <= now:
            continue
        k = (w["ereignis"], w["stufe"], w["beginn"], w["ende"], w["beschreibung"])
        if k not in schon:
            schon.add(k)
            out.append(w)
    return out


def fuer_platz(meldungen, p, now):
    out = []
    for m in meldungen:
        namen = trifft(m, p["lat"], p["lon"])
        if namen:
            out.append({**{k: m[k] for k in ("ereignis", "stufe", "ueberschrift", "beschreibung")},
                        "beginn": None if m["beginn"] is None else iso(m["beginn"]), "ende": None if m["ende"] is None else iso(m["ende"]),
                        "gebiet": ", ".join(namen)})
    return _ordne(out, now)


def von_brightsky(antwort, now):
    """Antwort von Bright Sky /alerts -> dieselbe Form wie fuer_platz (Gemeinde statt Landkreis)."""
    gebiet = ((antwort.get("location") or {}).get("name")) or ""
    out = []
    for a in antwort["alerts"]:
        if a.get("status", "actual") != "actual" or a.get("response_type") == "allclear":
            continue
        t0, t1 = _zeit(a.get("onset") or a.get("effective")), _zeit(a.get("expires"))
        out.append({"ereignis": a.get("event_de") or a.get("event_en") or "", "stufe": str(a.get("severity") or "").lower(),
                    "beginn": None if t0 is None else iso(t0), "ende": None if t1 is None else iso(t1),
                    "ueberschrift": a.get("headline_de") or "", "beschreibung": kurz(a.get("description_de")), "gebiet": gebiet})
    return _ordne(out, now)


def brauchbar(doc, icao):
    return isinstance(doc, dict) and doc.get("icao") == icao and doc.get("verfuegbar") is True and _zeit(doc.get("stand")) is not None and isinstance(doc.get("warnungen"), list)


def sammle(places, now, cfg=None, holen=None):
    """-> {icao: Dokument} mit der Rueckfallkette. holen wie net.get (fuer Tests ersetzbar)."""
    holen = holen or net.get
    c = (cfg or {}).get("warnungen") or {}
    grenze = c.get("veraltet_min", VERALTET_MIN)
    kopf = lambda p: {"icao": p["icao"], "name": p.get("name", p["icao"]), "veraltet_min": grenze, "abgerufen": iso(now)}      # noqa: E731
    daten = lambda p, quelle, stand, liste: {**kopf(p), "verfuegbar": True, "quelle": quelle, "generated_at": iso(stand),      # noqa: E731
                                             "stand": iso(stand), "warnungen": liste}
    out = {p["icao"]: {**kopf(p), "verfuegbar": False, "ausland": True, "generated_at": iso(now), "grund": "außerhalb des DWD-Warngebiets"}
           for p in places if not im_dwd_gebiet(p)}
    inland = [p for p in places if im_dwd_gebiet(p)]

    alt = {}                                                             # DWD erreichbar, aber der Stand ist zu alt
    try:
        meldungen, stand = lade_dwd(c.get("dwd_url", DWD_URL), holen)
        docs = {p["icao"]: daten(p, "dwd", stand, fuer_platz(meldungen, p, now)) for p in inland}
        if now - stand <= timedelta(minutes=grenze):
            log(f"Warnungen: DWD Stand {iso(stand)}, {len(meldungen)} Meldungen, {sum(bool(d['warnungen']) for d in docs.values())} Plaetze betroffen")
            return {**out, **docs}
        alt = docs
        log(f"Warnungen: DWD-Stand zu alt ({iso(stand)}) - versuche Bright Sky")
    except Exception as e:  # noqa: BLE001
        log("Warnungen: DWD direkt fehlgeschlagen:", repr(e))

    offen, fehler = [], 0
    for p in inland:
        if fehler < ABBRUCH_NACH:
            try:
                url = c.get("brightsky_url", BRIGHTSKY_URL).format(lat=p["lat"], lon=p["lon"])
                out[p["icao"]] = daten(p, "brightsky", now, von_brightsky(json.loads(holen(url, 10, retries=1)), now))
                fehler = 0
                continue
            except Exception as e:  # noqa: BLE001
                fehler += 1
                log(f"Warnungen: Bright Sky {p['icao']} fehlgeschlagen:", repr(e))
        offen.append(p)

    fehler = 0
    for p in offen:
        ic, vorher = p["icao"], None
        if fehler < ABBRUCH_NACH:
            try:
                vorher = json.loads(holen(c.get("vorher_url", VORHER_URL).format(icao=ic), 10, retries=1))
                fehler = 0
            except Exception as e:  # noqa: BLE001
                fehler += 1
                log(f"Warnungen: letzter Stand {ic} nicht abrufbar:", repr(e))
        kandidaten = [d for d in (vorher, alt.get(ic)) if brauchbar(d, ic)]
        if kandidaten:
            d = max(kandidaten, key=lambda d: _zeit(d["stand"]))
            out[ic] = {**d, "veraltet_min": grenze, "warnungen": _ordne(d["warnungen"], now)}
        else:
            out[ic] = {**kopf(p), "verfuegbar": False, "grund": "DWD und Bright Sky nicht erreichbar"}
    return out


def run(cfg, places, out_dir=".", now=None, holen=None):
    """Alle Plaetze abrufen und als warnungen/<ICAO>.json schreiben -> {icao: Dokument}"""
    docs = sammle(places, now or datetime.now(timezone.utc), cfg, holen)
    ziel = os.path.join(out_dir, "warnungen")
    os.makedirs(ziel, exist_ok=True)
    for icao, doc in docs.items():
        pfad = os.path.join(ziel, icao + ".json")
        with open(pfad + ".tmp", "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(pfad + ".tmp", pfad)
    return docs


if __name__ == "__main__":
    import fwconfig
    import plaetze

    run(fwconfig.load(), plaetze.load(), sys.argv[1] if len(sys.argv) > 1 else ".")
