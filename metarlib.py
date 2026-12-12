"""METAR/TAF normalisieren, Wolkenbasen auf die Platzhoehe EDNH umrechnen, Nachbarplaetze aggregieren.

Wolkenbasen im METAR sind AGL am Messplatz. Umrechnung auf EDNH:
    base_ednh = base_agl + elev_station - elev_ednh     (alles in ft; < 0 -> 0: EDNH liegt in der Wolke)
"""
import re
from datetime import datetime, timezone

from fwconfig import M2FT, NONE_FT, elev_ft
from fwutil import haversine_km

FOG_RE = re.compile(r"(^|\s)[-+]?(BR|FG|BCFG|MIFG|PRFG|FZFG|VCFG)(\s|$)")
PRECIP_RE = re.compile(r"(^|\s)[-+]?(RA|SN|DZ|SG|PL|GR|GS|SH|TS|FZRA|FZDZ|UP)")
TS_RE = re.compile(r"(^|\s)[-+]?(VC)?TS")
TS_FZ_RE = re.compile(r"(^|\s)[-+]?(VC)?(TS|FZRA|FZDZ)")          # Gewitter / gefrierender Niederschlag am Boden
CEIL_COVER = ("BKN", "OVC", "OVX", "VV")
# Automatische Meldung ohne Wolkenangabe ("//////", "BKN///", "VV///", "///015"): Basis unbekannt, nicht wolkenlos
WOLKEN_UNBEKANNT_RE = re.compile(r"(?<=\s)(//////|(BKN|OVC|VV)///|///\d{3})(CB|TCU|///)?(?=\s|=|$)")


def vis_km(v, max_km=10.0):
    """AWC-'visib' (Statute Miles, Zahl oder Text wie '6+') -> km (auf max_km gedeckelt). None, wenn unbekannt."""
    if v is None or v == "":
        return None
    try:
        if isinstance(v, str):
            if "+" in v:
                return float(max_km)
            v = float(v)
        return min(float(max_km), float(v) * 1.609)
    except (TypeError, ValueError):
        return None


def ceiling_agl(clouds):
    """tiefste Schicht BKN/OVC/OVX/VV in ft AGL; NONE_FT, wenn keine"""
    lay = [c["base"] for c in (clouds or []) if c.get("cover") in CEIL_COVER and c.get("base") is not None]
    return min(lay) if lay else NONE_FT


def base_to_ednh(base_agl, elev_stn_m, cfg):
    """Wolkenbasis AGL am Messplatz -> ft ueber Grund EDNH (min. 0). NONE_FT bleibt NONE_FT."""
    if base_agl is None or base_agl >= NONE_FT:
        return NONE_FT
    msl = base_agl + elev_stn_m * M2FT
    return max(0, int(round(msl - elev_ft(cfg))))


def station_meta(cfg):
    out = {}
    for s in cfg["stationen"]["metar"] + cfg["stationen"].get("anzeige_nur", []):
        d = dict(s)
        d["km"] = max(0.1, round(haversine_km(cfg["platz"]["lat"], cfg["platz"]["lon"], s["lat"], s["lon"]), 1))   # nie 0: Gewicht 1/d^2
        d["dz_m"] = s["elev_m"] - cfg["platz"]["elev_m"]
        out[s["icao"]] = d
    return out


def normalize_metar(m, cfg, now_ts):
    """AWC-JSON-Eintrag -> Beobachtung. None bei unbrauchbaren Daten (unbekannter Platz, ohne Zeit)."""
    meta = station_meta(cfg)
    ic = m.get("icaoId")
    if ic not in meta or not m.get("obsTime"):
        return None
    s = meta[ic]
    age = (now_ts - m["obsTime"]) / 60.0
    raw = m.get("rawOb") or ""
    wx = str(m.get("wxString") or "")
    vis = vis_km(m.get("visib"), cfg["metar"]["max_vis_km"])
    b_agl = ceiling_agl(m.get("clouds"))
    if b_agl >= NONE_FT and WOLKEN_UNBEKANNT_RE.search(raw.split(" RMK")[0]):
        b_agl = None
    return {
        "ic": ic, "name": s["name"], "km": s["km"], "dz_m": s["dz_m"], "gewicht": s.get("gewicht", 1.0),
        "age": int(round(age)), "t": datetime.fromtimestamp(m["obsTime"], timezone.utc),
        "vis": vis, "base_agl": b_agl, "base": None if b_agl is None else base_to_ednh(b_agl, s["elev_m"], cfg),
        "fog": bool(FOG_RE.search(wx)), "wx": wx, "precip": bool(PRECIP_RE.search(wx)), "ts": bool(TS_RE.search(wx)),
        "temp": m.get("temp"), "dew": m.get("dewp"), "wdir": m.get("wdir"), "wspd": m.get("wspd"), "wgst": m.get("wgst"),
        "auto": "AUTO" in raw, "unsicher": ("//" in raw), "qnh": m.get("altim"), "raw": raw,
        "in_filter": s["km"] <= cfg["stationen"]["radius_km"] and abs(s["dz_m"]) <= cfg["stationen"]["dz_max_m"] and s["icao"] not in {x["icao"] for x in cfg["stationen"].get("anzeige_nur", [])},
    }


def latest_per_station(metars, cfg, now_ts):
    """Neueste Meldung je Platz, nicht aelter als max_alter_min (Zukunft bis 10 min toleriert)."""
    best = {}
    for m in metars or []:
        o = normalize_metar(m, cfg, now_ts)
        if not o or o["age"] > cfg["stationen"]["max_alter_min"] or o["age"] < -10:
            continue
        if o["ic"] not in best or o["t"] > best[o["ic"]]["t"]:
            best[o["ic"]] = o
    return sorted(best.values(), key=lambda o: o["km"])


def level_of(vis, base, cfg):
    """Stufe 0/1/2 nach Platzrunden-Schwellen (nur Sicht und Basis; None = unbekannt wird nicht bewertet)."""
    g, y = cfg["platzrunde"]["gruen"], cfg["platzrunde"]["gelb"]
    lv = 0
    if base is not None:
        lv = max(lv, 0 if base >= g["basis_agl_ft"] else 1 if base >= y["basis_agl_ft"] else 2)
    if vis is not None:
        lv = max(lv, 0 if vis >= g["sicht_km"] else 1 if vis >= y["sicht_km"] else 2)
    return lv


def wmedian(pairs):
    """gewichteter Median; pairs = [(wert, gewicht)]"""
    pairs = sorted(pairs)
    if not pairs:
        return None
    tot = sum(w for _, w in pairs)
    acc = 0
    for v, w in pairs:
        acc += w
        if acc >= tot / 2:
            return v
    return pairs[-1][0]


def worst2(vals):
    """Gewichtetes Mittel (Gewicht = g/d^2) der zwei schlechtesten Werte; vals = [(wert, km, gewicht)]"""
    s = sorted(vals)[:2]
    if not s:
        return None
    w = [g / (km * km) for _, km, g in s]
    return sum(v * x for (v, _, _), x in zip(s, w)) / sum(w)


def basis_deckel(vals, nah_km):
    """Wolken-Deckel aus den Nachbarn: die tiefste Meldung eines nahen Platzes (bis nah_km) oder die zweittiefste ueberhaupt
    (dann melden zwei Plaetze mindestens so tief). Ein einzelner weit entfernter Platz zieht die Bewertung also nicht allein
    herunter; gibt es nur eine Meldung, zaehlt sie. vals = [(basis, km, gewicht)]"""
    s = sorted(b for b, _, _ in vals)
    if not s:
        return None
    if len(s) == 1 or nah_km is None:
        return s[0]
    return min([b for b, km, _ in vals if km <= nah_km] + [s[1]])


def aggregate(obs, cfg, extra_vis=None):
    """Zusammenfassung der Beobachtungen im Filter (Radius, Hoehenunterschied).
    extra_vis: zusaetzliche Sichtwerte [(km_wert, entfernung_km, gewicht, name)] (z. B. DWD-Station Buchloe)."""
    use = [o for o in obs if o["in_filter"]]
    vs = [(o["vis"], o["km"], o["gewicht"]) for o in use if o["vis"] is not None]
    if extra_vis:
        vs += [(v, km, g) for v, km, g, _ in extra_vis if v is not None]
    bs = [(min(o["base"], 5000), o["km"], o["gewicht"]) for o in use if o["base"] is not None]
    # Deckel (= was die Bewertung herunterziehen darf). Fuer manche Plaetze steht fest, welche Nachbarn dafuer taugen (Ortskunde):
    # dann nur diese (und der Platz selbst); melden sie nichts, gibt es keinen Deckel und das Modell gilt.
    nur = cfg.get("nowcast", {}).get("deckel_plaetze", {}).get(cfg.get("platz", {}).get("icao"))
    if nur:
        zaehlt = [o for o in use if o["ic"] in nur or o["ic"] == cfg["platz"]["icao"]]
        vis_deckel = min((o["vis"] for o in zaehlt if o["vis"] is not None), default=None)
        base_deckel = min((min(o["base"], 5000) for o in zaehlt if o["base"] is not None), default=None)
    else:
        vis_deckel = min((v for v, _, _ in vs), default=None)
        base_deckel = basis_deckel(bs, cfg.get("nowcast", {}).get("deckel_nah_km"))
    res = {
        "n": len(use), "ids": [o["ic"] for o in use],
        "vis_worst2": worst2(vs), "base_worst2": worst2(bs) if bs else None,
        "vis_median": wmedian([(v, g / (km * km)) for v, km, g in vs]),
        "base_median": wmedian([(b, g / (km * km)) for b, km, g in bs]) if bs else None,
        "vis_min": min((v for v, _, _ in vs), default=None), "base_min": min((b for b, _, _ in bs), default=None),
        "vis_cap": vis_deckel, "base_cap": base_deckel,
        "n_rot": sum(1 for o in use if level_of(o["vis"], o["base"], cfg) == 2),
        "n_gelb": sum(1 for o in use if level_of(o["vis"], o["base"], cfg) == 1),
        "vis_max": max((v for v, _, _ in vs), default=None), "base_max": max((b for b, _, _ in bs), default=None),
        "fog": [o["ic"] for o in use if o["fog"]],
        # Uebereinstimmung: ohne Wolkenangabe kann eine Station "schlecht" (Sicht) belegen, aber nicht "gut"
        "stufen": {o["ic"]: level_of(o["vis"], o["base"], cfg) for o in use if o["base"] is not None or level_of(o["vis"], None, cfg) > 0},
    }
    return res


# ------------------------------------------------------------------ TAF
def _grp_state(f, prev):
    v = vis_km(f.get("visib"))
    cl = f.get("clouds")
    b = ceiling_agl(cl) if cl else None
    return {"vis": v if v is not None else (prev or {}).get("vis"),
            "base": b if b is not None else (prev or {}).get("base", NONE_FT)}


def _worse(a, b):
    if a is None:
        return b
    if b is None:
        return a
    va = [x for x in (a.get("vis"), b.get("vis")) if x is not None]
    return {"vis": min(va) if va else None, "base": min(a.get("base", NONE_FT), b.get("base", NONE_FT))}


def _taf_zeit(taf):
    """(gueltig ab, gueltig bis) als Unix-Zeit, None wenn unbekannt"""
    fcsts = (taf or {}).get("fcsts") or []
    ab = (taf or {}).get("validTimeFrom") or min((f["timeFrom"] for f in fcsts if f.get("timeFrom") is not None), default=None)
    bis = (taf or {}).get("validTimeTo") or max((f["timeTo"] for f in fcsts if f.get("timeTo") is not None), default=None)
    return ab, bis


def taf_abgelaufen(taf, jetzt_ts):
    bis = _taf_zeit(taf)[1]
    return bis is not None and jetzt_ts >= bis


def taf_state(taf, ts, pessimistic=True):
    """Erwarteter Zustand (Sicht km, Basis ft AGL am Messplatz) laut TAF zum Zeitpunkt ts (Unix).
    pessimistic: TEMPO/PROB/BECMG-Uebergang zaehlen als schlechtester Fall."""
    main = None
    over = None
    fcsts = (taf or {}).get("fcsts") or []
    # ausserhalb der Gueltigkeit sagt ein TAF nichts (z. B. das letzte TAF von gestern, wenn kein neues kommt)
    ab, bis = _taf_zeit(taf)
    if ab is None or bis is None or not ab <= ts < bis:
        return None
    for f in sorted(fcsts, key=lambda x: x.get("timeFrom") or 0):
        tf, tt, chg = f.get("timeFrom"), f.get("timeTo"), f.get("fcstChange")
        if tf is None or tt is None:
            continue
        st = _grp_state(f, main)
        if not chg or chg == "FM":
            if tf <= ts:
                main = st
        elif chg == "BECMG":
            if ts >= tt:
                main = st
            elif ts >= tf and pessimistic:
                over = _worse(over, st)
        elif chg in ("TEMPO", "PROB") or str(chg).startswith("PROB"):
            if tf <= ts < tt and pessimistic:
                over = _worse(over, st)
    if main is None:
        return None
    return _worse(main, over) if pessimistic else main


def obs_trend(metars, cfg, now_ts):
    """Beobachtungstrend: groesste Verbesserung der Stufe (0/1/2) eines Platzes gegenueber der Meldung vor ca. 2 h
    (positiv = bessert sich). None, wenn keine Vergleichsmeldung vorliegt."""
    per = {}
    for m in metars or []:
        o = normalize_metar(m, cfg, now_ts)
        if o and o["in_filter"]:
            per.setdefault(o["ic"], []).append(o)
    gains = []
    for lst in per.values():
        lst.sort(key=lambda o: o["t"])
        cur = lst[-1]
        if cur["age"] > cfg["stationen"]["max_alter_min"]:
            continue
        past = [o for o in lst if 90 <= (cur["t"] - o["t"]).total_seconds() / 60 <= 210]
        if past:
            p = min(past, key=lambda o: abs((cur["t"] - o["t"]).total_seconds() / 60 - 120))
            mit_wolken = p["base"] is not None and cur["base"] is not None     # sonst nur die Sicht vergleichen
            gains.append(level_of(p["vis"], p["base"] if mit_wolken else None, cfg) - level_of(cur["vis"], cur["base"] if mit_wolken else None, cfg))
    return max(gains) if gains else None
