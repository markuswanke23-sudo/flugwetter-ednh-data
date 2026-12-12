"""Verifikation (Phase 4): jede Prognose (0-12 h) wird mit Zeitstempel geloggt und stuendlich gegen die Beobachtung geprueft.

Wahrheit (stark -> schwach):
  1. EDNH-Wahrheit: Pilot-Rueckmeldung (+-45 min) bzw. absolute Webcam-Auswertung (+-20 min)  -> 'offen' / 'zu'
  2. Umgebungs-Ersatz: aus den Nachbar-METAR (Sicht/Basis, auf EDNH umgerechnet) -> Stufe nur nach Sicht+Basis ('cv').
     Der Ersatz ist ungenau (EDNH kann besser sein); er wird deshalb getrennt ausgewiesen und nie mit EDNH-Wahrheit vermischt.
Kennzahlen: falsch-Gruen-Rate (Ziel < 5 %), falsch-Rot-Rate, Trefferquote 'Umgebung schlecht / EDNH offen', Fehler je Vorlaufzeit,
Nebel-Erkennungsrate. Je Kennzahl steht n daneben; unter 'min_n' wird kein Urteil abgegeben.
Zusatz: ICON-D2 gegen ICON-EU (Open-Meteo) je Variable; Bericht nach 7 Tagen.
"""
import json
import os
import re
import statistics
from datetime import timedelta

import learn
from fwconfig import NONE_FT
import metarlib as ml
from fwutil import iso, parse_iso, sun_elevation

MAX_LEAD = 12
MIN_N = 20          # darunter kein Urteil ueber Raten


def _load(p, default):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return default


def _save(p, obj):
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, p)


SICHT_DECKEL = 9.95          # ab 10 km melden METAR und Modell nur "10 oder mehr"


def cv_level(vis, base, cfg):
    return ml.level_of(vis, base if base is None or base < 5000 else None, cfg)


def observe(obs, agg, cfg, now):
    """Beobachtung der Umgebung fuer die laufende Stunde (None wenn zu alt/keine Daten)."""
    use = [o for o in obs if o["in_filter"] and o["age"] <= 60]
    if not use:
        return None
    ob_base = ml.worst2([(min(o["base"], 5000), o["km"], o["gewicht"]) for o in use if o["base"] is not None])
    vs = [(o["vis"], o["km"], o["gewicht"]) for o in use if o["vis"] is not None]
    ob_vis = ml.worst2(vs) if vs else None
    # fuer den Basis-Fehler zaehlen nur Meldungen mit Wolkenschicht: "keine Schicht" ist kein Messwert von 5.000 ft
    schichten = [(min(o["base"], 5000), o["km"], o["gewicht"]) for o in use if o["base"] is not None and o["base"] < NONE_FT]
    spreads = [o["temp"] - o["dew"] for o in use if o.get("temp") is not None and o.get("dew") is not None]
    winds = [o["wspd"] for o in use if o.get("wspd") is not None]
    return {"vis": None if ob_vis is None else round(ob_vis, 2), "base": None if ob_base is None else round(ob_base),
            "base_schicht": round(ml.worst2(schichten)) if schichten else None,
            "cv": cv_level(ob_vis, ob_base, cfg), "fog": bool(agg.get("fog")), "umg": learn.umgebung_zustand(agg, cfg),
            "n": len(use), "ids": sorted(o["ic"] for o in use), "spread": round(statistics.mean(spreads), 1) if spreads else None,
            "wind": round(statistics.mean(winds), 1) if winds else None,
            "vis_med": None if agg.get("vis_median") is None else round(agg["vis_median"], 2)}


# Niederschlag an der Station selbst (RA, DZ, SN, SH ...); "VC.." (Umgebung) und "RE.." (vorher) zaehlen nicht
NIEDERSCHLAG_RE = re.compile(r"^[-+]?(?:FZ|SH|TS)?(?:RA|DZ|SN|SG|PL|GS|GR)")


def regnet(wx):
    return any(NIEDERSCHLAG_RE.match(t) for t in str(wx or "").split())


def referenz(obs, cfg):
    """Tatsaechliche Lage fuer das Prognoselog (Kalibrierung): METAR am Platz, sonst die Nachbarn. None ohne frische Meldung."""
    use = [o for o in obs if o["age"] <= 60 and o["ic"] == cfg["platz"].get("icao")] or [o for o in obs if o["in_filter"] and o["age"] <= 60]
    if not use:
        return None
    vs = [(o["vis"], o["km"], o["gewicht"]) for o in use if o["vis"] is not None]
    bs = [(min(o["base"], 5000), o["km"], o["gewicht"]) for o in use if o["base"] is not None]
    winds = [o["wspd"] for o in use if o.get("wspd") is not None]
    boeen = [o["wgst"] for o in use if o.get("wgst") is not None]
    dirs = [o for o in use if isinstance(o.get("wdir"), (int, float))]
    return {"t": iso(max(o["t"] for o in use)), "vis_km": round(ml.worst2(vs), 2) if vs else None,
            "basis_ft": round(ml.worst2(bs)) if bs else None, "wdir": min(dirs, key=lambda o: o["km"])["wdir"] if dirs else None,
            "wspd_kt": round(statistics.mean(winds), 1) if winds else None, "boe_kt": max(boeen) if boeen else None,
            "quelle": sorted(o["ic"] for o in use),
            "n_wx": len(use), "n_regen": sum(1 for o in use if regnet(o.get("wx")))}


def forecasts_for(T, flog, cfg):
    """{lead: [level, cv, p_gruen, basis_ft, vis_km]} aus dem Log (juengste Ausgabe je Vorlaufstunde)."""
    out = {}
    for e in flog:
        lead = round((T - parse_iso(e["issued"])).total_seconds() / 3600)
        if not 1 <= lead <= MAX_LEAD:
            continue
        for h in e["hours"]:
            if h["t"] == iso(T):
                if h["level"] == 3:
                    break
                cv = cv_level(h.get("vis_km"), h.get("basis_ft"), cfg) if (h.get("vis_km") is not None or h.get("basis_ft") is not None) else None
                prev = out.get(lead)
                if prev is None or e["issued"] > prev[5]:
                    out[lead] = [h["level"], cv, h.get("p_gruen"), h.get("basis_ft"), h.get("vis_km"), e["issued"]]
    return {k: v[:5] for k, v in out.items()}


def _rate(num, den):
    return None if not den else round(num / den, 3)


def kennzahlen(stunden, cfg, now, tage=30):
    cut = iso(now - timedelta(days=tage))
    rows = []
    for T, s in stunden.items():
        if T < cut or not s.get("obs"):
            continue
        for lead, f in (s.get("f") or {}).items():
            rows.append((T, int(lead), f, s["obs"], s.get("wahr")))
    if not rows:
        return {"n_bewertet": 0, "tage": 0, "aussage": "noch keine Vergleichsdaten (Prognoselog baut sich auf)"}
    tage_n = len({r[0][:10] for r in rows})

    def with_truth(rs):            # EDNH-Wahrheit hat Vorrang; sonst Umgebungs-Ersatz
        return [(r, r[4] in ("offen", "zu")) for r in rs]

    g = [r for r in rows if r[2][0] == 0]
    # falsch Gruen: Prognose gruen, aber EDNH 'zu' (Wahrheit) bzw. Umgebung rot (Ersatz)
    g_w = [r for r in g if r[4] in ("offen", "zu")]
    fg_w = sum(1 for r in g_w if r[4] == "zu")
    g_u = [r for r in g if r[4] not in ("offen", "zu")]
    fg_u = sum(1 for r in g_u if r[3]["cv"] == 2)
    r_ = [r for r in rows if r[2][0] == 2 and r[2][1] == 2]          # Prognose rot wegen Sicht/Basis
    r_w = [x for x in r_ if x[4] in ("offen", "zu")]
    fr_w = sum(1 for x in r_w if x[4] == "offen")
    r_u = [x for x in r_ if x[4] not in ("offen", "zu")]
    fr_u = sum(1 for x in r_u if x[3]["cv"] == 0)
    ges_n = len(g_w) + len(g_u)
    fg_all = fg_w + fg_u
    out = {"n_bewertet": len(rows), "tage": tage_n, "min_n": MIN_N,
           "falsch_gruen_rate": _rate(fg_all, ges_n) if ges_n >= MIN_N else None, "falsch_gruen_n": ges_n,
           "falsch_gruen_ziel": cfg["verifikation"]["falsch_gruen_ziel"],
           "falsch_gruen_ednh": {"n": len(g_w), "rate": _rate(fg_w, len(g_w))},
           "falsch_gruen_umgebung_ersatz": {"n": len(g_u), "rate": _rate(fg_u, len(g_u)), "hinweis": "Ersatz: Umgebung rot trotz Prognose gruen (EDNH kann besser sein)"},
           "falsch_rot_rate": _rate(fr_w + fr_u, len(r_w) + len(r_u)) if len(r_w) + len(r_u) >= MIN_N else None, "falsch_rot_n": len(r_w) + len(r_u),
           "falsch_rot_ednh": {"n": len(r_w), "rate": _rate(fr_w, len(r_w))},
           "falsch_rot_umgebung_ersatz": {"n": len(r_u), "rate": _rate(fr_u, len(r_u))}}
    out["ziel_erreicht"] = None if out["falsch_gruen_rate"] is None else out["falsch_gruen_rate"] < out["falsch_gruen_ziel"]

    # Fall 'Umgebung schlecht, EDNH offen'
    fall = [r for r in rows if r[3].get("umg") == "schlecht" and r[4] in ("offen", "zu")]
    ohne = len({r[0] for r in rows if r[3].get("umg") == "schlecht" and r[4] not in ("offen", "zu")})
    treffer = sum(1 for r in fall if (r[2][0] == 0) == (r[4] == "offen"))
    out["umgebung_schlecht_ednh_offen"] = {"n": len(fall), "n_ednh_offen": sum(1 for r in fall if r[4] == "offen"), "stunden_ohne_wahrheit": ohne,
                                           "trefferquote": _rate(treffer, len(fall)) if len(fall) >= 10 else None,
                                           "hinweis": "Treffer = Prognose gruen genau dann, wenn EDNH laut Rueckmeldung/Webcam fliegbar war"}

    # Nebel/Dunst-Lagen: wie oft wurde 'nicht gruen' vorhergesagt?
    nb = [r for r in rows if r[3].get("fog") or (r[3].get("vis") is not None and r[3]["vis"] < 5.0)]
    out["nebel_erkennung"] = {"n": len(nb), "nicht_gruen_quote": _rate(sum(1 for r in nb if r[2][0] >= 1), len(nb)) if len(nb) >= 10 else None}

    # je Vorlaufzeit
    lead = {}
    for L in range(1, MAX_LEAD + 1):
        rs = [r for r in rows if r[1] == L]
        if not rs:
            continue
        be = [min(r[2][3], 5000) - r[3]["base"] for r in rs if r[2][3] is not None and r[3].get("base") is not None]
        se = [min(r[2][4], 10.0) - min(r[3]["vis"], 10.0) for r in rs if r[2][4] is not None and r[3].get("vis") is not None]
        tr = [1 for r in rs if r[2][1] is not None and r[2][1] == r[3]["cv"]]
        lead[str(L)] = {"n": len(rs), "basis_bias_ft": round(statistics.mean(be)) if be else None,
                        "basis_mae_ft": round(statistics.mean(abs(x) for x in be)) if be else None,
                        "sicht_bias_km": round(statistics.mean(se), 2) if se else None,
                        "sicht_mae_km": round(statistics.mean(abs(x) for x in se), 2) if se else None,
                        "stufen_trefferquote": _rate(len(tr), sum(1 for r in rs if r[2][1] is not None))}
    out["je_vorlauf_h"] = lead
    out["aussage"] = ("zu wenig Daten für ein Urteil (n < %d)" % MIN_N) if out["falsch_gruen_rate"] is None else (
        "falsch-Grün-Ziel erreicht" if out["ziel_erreicht"] else "falsch-Grün-Ziel NICHT erreicht")
    return out


# ------------------------------------------------------------------ ICON-D2 gegen ICON-EU
def model_compare(out_dir, cfg, obs, agg, cmp_now, now):
    """Loggt je Stunde beide Modelle (0-12 h) und bewertet gegen die Umgebungs-Beobachtung. Bericht ab 7 Tagen."""
    p = os.path.join(out_dir, "model_compare.json")
    st = _load(p, {"prog": {}, "fehler": {}})
    prog, fehler = st["prog"], st["fehler"]
    hk = iso(now.replace(minute=0, second=0, microsecond=0))
    if cmp_now:
        for m in ("icon_d2", "icon_eu"):
            for T, v in (cmp_now.get(m) or {}).items():
                if hk <= T <= iso(now + timedelta(hours=MAX_LEAD)):
                    lead = round((parse_iso(T) - parse_iso(hk)).total_seconds() / 3600)
                    vis = v.get("visibility")
                    td = (v.get("temperature_2m"), v.get("dew_point_2m"))
                    prog.setdefault(T, {}).setdefault(str(lead), {})[m] = [
                        None if vis is None else round(min(vis / 1000.0, 10.0), 1), v.get("cloud_cover_low"),
                        None if None in td else round(td[0] - td[1], 1), v.get("wind_speed_10m")]
    use = [o for o in obs if o["in_filter"] and o["age"] <= 60]
    if use:
        T = iso(max(o["t"] for o in use).replace(minute=0, second=0, microsecond=0))
        vs = [min(o["vis"], 10.0) for o in use if o["vis"] is not None]
        sp = [o["temp"] - o["dew"] for o in use if o.get("temp") is not None and o.get("dew") is not None]
        ws = [o["wspd"] for o in use if o.get("wspd") is not None]
        tief = [1.0 if o["base"] < 3000 else 0.0 for o in use if o["base"] is not None]
        lowcloud = statistics.mean(tief) if tief else None
        ob = [statistics.mean(vs) if vs else None, lowcloud, statistics.mean(sp) if sp else None, statistics.mean(ws) if ws else None]
        for lead, ms in (prog.get(T) or {}).items():
            for m, pv in ms.items():
                e = fehler.setdefault(T, {}).setdefault(m, {})
                if "ok" in e and e["ok"] > 0 and str(lead) in e.get("l", []):
                    continue
                err = [None if pv[0] is None or ob[0] is None else abs(pv[0] - ob[0]),
                       None if pv[1] is None else abs(pv[1] / 100.0 - ob[1]),
                       None if pv[2] is None or ob[2] is None else abs(pv[2] - ob[2]),
                       None if pv[3] is None or ob[3] is None else abs(pv[3] - ob[3])]
                for i, k in enumerate(("vis", "wolke_tief", "spread", "wind")):
                    if err[i] is not None:
                        e.setdefault(k, {})[str(lead)] = round(err[i], 3)
                e["ok"] = e.get("ok", 0) + 1
                e.setdefault("l", []).append(str(lead))
    cut = iso(now - timedelta(days=21))
    st = {"prog": {k: v for k, v in prog.items() if k >= cut}, "fehler": {k: v for k, v in fehler.items() if k >= cut}}
    _save(p, st)
    return model_report(st["fehler"], now)


def model_report(fehler, now):
    tage = len({T[:10] for T in fehler})
    res = {"tage": tage, "bericht_bereit": tage >= 7, "variablen": {}}
    for var, einheit in (("vis", "km"), ("wolke_tief", "Anteil"), ("spread", "K"), ("wind", "kt")):
        d2 = [x for T in fehler.values() for x in (T.get("icon_d2", {}).get(var) or {}).values()]
        eu = [x for T in fehler.values() for x in (T.get("icon_eu", {}).get(var) or {}).values()]
        if d2 and eu:
            a, b = statistics.mean(d2), statistics.mean(eu)
            res["variablen"][var] = {"einheit": einheit, "icon_d2_mae": round(a, 2), "icon_eu_mae": round(b, 2), "n": min(len(d2), len(eu)),
                                     "besser": "ICON-D2" if a < b * 0.95 else "ICON-EU" if b < a * 0.95 else "gleichwertig"}
    if res["bericht_bereit"] and res["variablen"]:
        res["bericht"] = "; ".join(f"{k}: {v['besser']} (D2 {v['icon_d2_mae']} / EU {v['icon_eu_mae']} {v['einheit']})" for k, v in res["variablen"].items())
    else:
        res["bericht"] = f"Sammelphase: {tage} von 7 Tagen"
    return res


# ------------------------------------------------------------------ Hauptfunktion
def run(out_dir, cfg, obs, flog, now, bew, agg=None, feedback=None, cmp_now=None):
    p = os.path.join(out_dir, "verification.json")
    v = _load(p, {})
    stunden = v.get("stunden", {})
    agg = agg or {}
    wh = _load(os.path.join(out_dir, "webcam_features.json"), [])
    # laufende Stunde bewerten (nur bei Tag und frischer Beobachtung)
    ob = observe(obs, agg, cfg, now)
    if ob:
        T = max(o["t"] for o in obs if o["in_filter"] and o["age"] <= 60).replace(minute=0, second=0, microsecond=0)
        if sun_elevation(T + timedelta(minutes=30), cfg["platz"]["lat"], cfg["platz"]["lon"]) > cfg["tag"]["sonnenhoehe_grad"]:
            f = forecasts_for(T, flog, cfg)
            if f:
                s = stunden.setdefault(iso(T), {})
                s["obs"] = ob
                s["f"] = {str(k): x for k, x in f.items()}
    for Ts, s in stunden.items():                         # Wahrheit nachtragen (Rueckmeldung kommt oft spaeter)
        if (now - parse_iso(Ts)).total_seconds() < 8 * 3600:
            s["wahr"] = learn.truth_at(parse_iso(Ts), feedback, wh, cfg)
    cut = iso(now - timedelta(days=45))
    stunden = {k: x for k, x in stunden.items() if k >= cut}
    kz = kennzahlen(stunden, cfg, now)

    # Altformat fuer aeltere Karten: Fehler der letzten 24 h
    samples = {}
    for Ts, s in stunden.items():
        if not s.get("obs") or Ts < iso(now - timedelta(days=30)):
            continue
        fb_ = [min(x[3], 5000) for x in s["f"].values() if x[3] is not None and x[3] < NONE_FT]      # nur Vorhersagen mit Schicht
        fv_ = [x[4] for x in s["f"].values() if x[4] is not None and x[4] < SICHT_DECKEL]      # am Deckel: kein Vergleichswert
        e = {}
        if fb_ and s["obs"].get("base_schicht") is not None:
            e["basis_err"] = round(statistics.mean(fb_) - s["obs"]["base_schicht"])
        if fv_ and s["obs"].get("vis") is not None and s["obs"]["vis"] < SICHT_DECKEL:
            e["sicht_err"] = round(statistics.mean(fv_) - s["obs"]["vis"], 2)
        if e:
            e["ids"] = s["obs"].get("ids") or []
            samples[Ts] = e
    rec = [x for k, x in samples.items() if k >= iso(now - timedelta(hours=24))]
    be = [x["basis_err"] for x in rec if "basis_err" in x]
    se = [x["sicht_err"] for x in rec if "sicht_err" in x]
    d24 = {"n_basis": len(be), "n_sicht": len(se), "min_n": cfg["verifikation"].get("min_vergleichswerte", 6),
           "stationen": sorted({i for x in rec for i in x.get("ids", [])}),
           "basis_bias_ft": round(statistics.mean(be)) if be else None, "basis_mae_ft": round(statistics.mean(abs(x) for x in be)) if be else None,
           "sicht_bias_km": round(statistics.mean(se), 1) if se else None, "sicht_median_km": round(statistics.median(se), 1) if se else None,
           "sicht_mae_km": round(statistics.mean(abs(x) for x in se), 1) if se else None}
    mv = None
    try:
        mv = model_compare(out_dir, cfg, obs, agg, cmp_now, now)
    except Exception as e:  # noqa: BLE001
        mv = {"fehler": repr(e)[:120]}
    out = {"stand": iso(now), "kennzahlen": kz, "modellvergleich": mv, "24h": d24, "stunden": stunden,
           "hinweis": "Fehler = Prognose - Beobachtung der Umgebung (+ = zu optimistisch); Basis ft ueber Platz (nur wenn Prognose und Messung eine Schicht haben, bei 5000 gekappt), Sicht km (nur wenn Prognose und Messung unter 10 km liegen)"}
    _save(p, out)
    return out
