"""Lokales Nowcast (0-3 h) und Gesamtbewertung fuer EDNH.

Idee: Das Modell (ICON-D2/EU + Sichtkalibrierung) liefert Verteilungen fuer Basis und Sicht. Beobachtungen der
Nachbarplaetze (auf EDNH umgerechnet) wirken als DECKEL: die Prognose darf nicht besser sein als die Beobachtung,
solange keine Besserung belegt ist; der Deckel steigt danach nur allmaehlich (Abklingen statt Spruenge).
'Lokal besser als die Umgebung' ist nur mit mindestens einer unabhaengigen Evidenz erlaubt.
"""
from datetime import timedelta

import metarlib as ml
import rating as rt
from fwconfig import NONE_FT
from fwutil import BERLIN, day_window, floor_hour, iso, parse_iso, sun_elevation

VIS_CLASS_CAP = {"<1": 1.0, "<2": 2.0, "1-2": 2.0, "2-5": 5.0, "5-8": 8.0}


# ------------------------------------------------------------------ Deckel
def cap_at(v0, lead, rate, hold):
    """Deckelwert zur Vorlaufzeit lead (h): v0 fuer lead < hold, danach linearer Anstieg."""
    if v0 is None:
        return None
    if lead < hold:
        return v0
    return v0 + rate * (lead - hold + 1)


def dissolution(ctx):
    """Aufloesungs-Punkte (0..n) + Hinweise: Strahlung, Wind, Spread-Trend, Beobachtungstrend, Modell-Basis, TAF."""
    cfg, now, om = ctx["cfg"], ctx["now"], ctx.get("om") or {}
    ac = cfg["aufloesung"]
    t0 = floor_hour(now)
    k = lambda h: iso(t0 + timedelta(hours=h))  # noqa: E731
    pts, why = 0, []
    rad = [om.get(k(h), {}).get("shortwave_radiation") for h in range(0, 4)]
    rad = [r for r in rad if r is not None]
    if rad and max(rad) >= ac["strahlung_w_m2_min"]:
        pts += 1
        why.append(f"Einstrahlung bis {int(max(rad))} W/m²")
    w = om.get(k(0), {}).get("wind_speed_10m")
    if w is not None and w >= ac["wind_kt_min"]:
        pts += 1
        why.append(f"Wind {int(round(w))} kt (Durchmischung)")
    sp = []
    for h in (0, 3):
        o = om.get(k(h), {})
        if o.get("temperature_2m") is not None and o.get("dew_point_2m") is not None:
            sp.append(o["temperature_2m"] - o["dew_point_2m"])
    if len(sp) == 2 and (sp[1] - sp[0]) / 3.0 >= ac["spread_trend_k_pro_h_min"]:
        pts += 1
        why.append(f"Spread steigt ({sp[0]:.1f} → {sp[1]:.1f} K in 3 h)")
    tr = ctx.get("obs_trend")
    if tr is not None and tr >= 1:
        pts += 1
        why.append("Beobachtung der Nachbarplätze bessert sich")
    mb = ctx["model"]["base"]
    b0, b3 = mb.get(k(0)), mb.get(k(3))
    if b0 and b3:
        q0, q3 = sorted(b0)[len(b0) // 4], sorted(b3)[len(b3) // 4]
        if q3 >= max(1.5 * q0, cfg["platzrunde"]["gelb"]["basis_agl_ft"]):
            pts += 1
            why.append("ICON hebt die Basis in 3 h")
    ts3 = (t0 + timedelta(hours=3)).timestamp()
    imp = [ic for ic, taf in (ctx.get("taf") or {}).items() if ml.station_meta(cfg).get(ic, {}).get("km", 99) <= 40 and _taf_level(taf, ts3, cfg, ic) == 0]
    if imp:
        pts += 1
        why.append("TAF " + "/".join(imp) + " erwartet Besserung")
    return pts, why


def _taf_level(taf, ts, cfg, ic, pessimistic=False):
    st = ml.taf_state(taf, ts, pessimistic)
    if not st:
        return None
    meta = ml.station_meta(cfg)[ic]
    return ml.level_of(st.get("vis"), ml.base_to_ednh(st.get("base", NONE_FT), meta["elev_m"], cfg), cfg)


# ------------------------------------------------------------------ Lokale Evidenz
def local_evidence(ctx):
    """Welche unabhaengigen Quellen sprechen fuer / gegen 'EDNH offen'? -> dict mit Listen und Gate je Groesse."""
    cfg, now = ctx["cfg"], ctx["now"]
    lc = cfg["lokal"]
    vis_for, base_for, against, notes, caps = [], [], [], [], []
    vis_floor = None
    wc = ctx.get("webcam")
    if wc:
        al = wc.get("alter_min")
        if not wc.get("tag"):
            notes.append("Webcam: " + (wc.get("hinweis") or "keine Auswertung (Dunkelheit)"))
        elif wc.get("fehler") or (al is not None and al > cfg["webcam"].get("max_alter_min", 30)):
            notes.append("Webcam: Bild nicht aktuell – nicht verwendet" + (f" ({al} min alt)" if al is not None else ""))
        else:
            if wc.get("blauer_himmel"):
                base_for.append({"quelle": "webcam", "text": f"Webcam: blauer Himmel sichtbar, keine tiefe Bewölkung ({al if al is not None else '?'} min alt)", "alter_min": al})
            k = wc.get("sicht_klasse")
            if wc.get("absolut") and wc.get("nur_untergrenze") and wc.get("sicht_min_km"):
                vis_floor = max(vis_floor or 0.0, wc["sicht_min_km"])
                notes.append(f"Webcam: Ziel {wc.get('ziel_name') or ''} in {wc.get('ziel_km')} km klar erkennbar → Sicht mindestens ca. {wc['sicht_min_km']} km (Untergrenze, {al if al is not None else '?'} min alt); kein Beleg für ≥ 5 km")
            elif k and wc.get("absolut"):
                txt = f"Webcam: Fernsicht {k} km ({wc.get('konfidenz', 'mittel')}, Ziel {wc.get('ziel_km')} km, {al if al is not None else '?'} min alt)"
                if k in (">8", "5-8"):
                    vis_for.append({"quelle": "webcam", "text": txt, "alter_min": al})
                else:
                    against.append({"quelle": "webcam", "text": txt, "aspekt": "sicht", "alter_min": al})
                    caps.append(("vis", VIS_CLASS_CAP.get(k), "Webcam"))
            elif k:
                against.append({"quelle": "webcam", "text": f"Webcam: Fernzone stark kontrastarm (nur {int(100 * wc.get('verhaeltnis', 0))} % der Klarluft, Landmarke unbestätigt) – Sicht vermutlich schlecht", "aspekt": "sicht", "alter_min": al})
                caps.append(("vis", VIS_CLASS_CAP.get(k), "Webcam"))
            elif not wc.get("ref_ok"):
                notes.append("Webcam: Klarluft-Referenz im Aufbau (" + str(wc.get("ref_n", 0)) + "/" + str(cfg["webcam"]["ref_min_n"]) + " Aufnahmen) – nur Merkmale gespeichert")
            else:
                notes.append("Webcam: Fernsicht " + str(int(100 * wc.get("verhaeltnis", 0))) + " % der Klarluft – Landmarke unbestätigt, zählt nicht als Beleg")
    dwd = ctx.get("dwd") or {}
    for sid, d in dwd.items():
        if d.get("rolle") == "lokal" and d.get("vis") is not None and d.get("age", 999) <= 100:      # nur echte Messpunkte nahe EDNH
            txt = f"DWD {d['name']} ({d['km']:.0f} km, {d['elev_m']:.0f} m): Sicht {d['vis']:.1f} km, {d.get('age', '?')} min alt"
            if d["vis"] >= lc["dwd_lokal_vis_km_min"]:
                vis_for.append({"quelle": "dwd_" + sid, "text": txt, "alter_min": d.get("age")})
            elif d["vis"] < cfg["platzrunde"]["gruen"]["sicht_km"]:
                against.append({"quelle": "dwd_" + sid, "text": txt, "aspekt": "sicht", "alter_min": d.get("age")})
    hoch = [d for d in dwd.values() if d.get("rolle") in ("berg", "hang") and d.get("vis") is not None and d.get("age", 999) <= 100]
    talsicht = [o["vis"] for o in ctx.get("obs", []) if o.get("in_filter") and o.get("vis") is not None]
    if hoch and talsicht and max(d["vis"] for d in hoch) >= 20 and min(talsicht) < 5:
        h = max(hoch, key=lambda d: d["vis"])
        notes.append(f"Höhenstation {h['name']} ({h['elev_m']:.0f} m): Sicht {h['vis']:.0f} km, Tal schlechter – Hochnebel/Inversion möglich (kein Beleg für EDNH)")
    sat = ctx.get("sat")
    if sat and sat.get("pixel"):
        e = sat["pixel"].get("EDNH")
        others = {k: v for k, v in sat["pixel"].items() if k != "EDNH"}
        cl = [k for k, v in others.items() if v.get("wolke")]
        if e is not None and not e.get("wolke") and cl:
            vis_for.append({"quelle": "satellit", "text": f"Satellit: EDNH-Pixel wolkenfrei, {'/'.join(cl)} bewölkt ({sat.get('alter_min', '?')} min alt)", "alter_min": sat.get("alter_min")})
            base_for.append(vis_for[-1])
        elif e is not None and e.get("wolke") and (e.get("top_m") is None or e["top_m"] <= 3500):
            against.append({"quelle": "satellit", "text": f"Satellit: Wolke über EDNH (Top {int(e['top_m'])} m)" if e.get("top_m") else "Satellit: Wolke über EDNH", "aspekt": "basis", "alter_min": sat.get("alter_min")})
    for fb in ctx.get("feedback") or []:
        age = (now - parse_iso(fb["t"])).total_seconds() / 60
        if 0 <= age <= 90:
            p = fb.get("platzrunde")
            if p == "moeglich":
                vis_for.append({"quelle": "feedback", "text": f"Pilot-Rückmeldung {int(age)} min alt: fliegbar", "alter_min": int(age)})
                base_for.append(vis_for[-1])
            elif p in ("nicht_moeglich", "eingeschraenkt"):
                against.append({"quelle": "feedback", "text": f"Pilot-Rückmeldung {int(age)} min alt: {'nicht fliegbar' if p == 'nicht_moeglich' else 'eingeschränkt fliegbar'}", "aspekt": "beides", "alter_min": int(age)})
                gy = cfg["platzrunde"]["gelb"] if p == "nicht_moeglich" else cfg["platzrunde"]["gruen"]
                caps.append(("vis", gy["sicht_km"] - 0.01, "Pilot"))
                caps.append(("base", gy["basis_agl_ft"] - 1, "Pilot"))
    g = ctx.get("gelernt")
    if g and g.get("ok"):
        vis_for.append({"quelle": "gelernt", "text": g["text"], "alter_min": None})
        base_for.append(vis_for[-1])
    against_vis = [a for a in against if a["aspekt"] in ("sicht", "beides")]
    against_base = [a for a in against if a["aspekt"] in ("basis", "beides")]
    return {
        "vis_gate": len(vis_for) >= lc["min_evidenz"] and not against_vis,
        "base_gate": len(base_for) >= lc["min_evidenz"] and not against_base,
        "fuer": _uniq(vis_for + base_for), "gegen": against, "hinweise": notes, "caps": caps, "vis_floor": vis_floor,
        "widerspruch": bool((vis_for or base_for) and against),
    }


def _uniq(items):
    seen, out = set(), []
    for x in items:
        if x["text"] not in seen:
            seen.add(x["text"])
            out.append(x)
    return out


# ------------------------------------------------------------------ Beschreibung der Umgebung
def station_text(o, cfg):
    """(Stufe, Wort, Text) fuer einen Nachbarplatz"""
    lv = ml.level_of(o["vis"], o["base"], cfg)
    fg = any(t in o["wx"] for t in ("FG", "FZFG", "BCFG", "MIFG", "PRFG"))
    if fg or (o["fog"] and o["vis"] is not None and o["vis"] < 1.0):
        word = "Nebel"
    elif o["fog"]:
        word = "Dunst"
    elif o["base"] is not None and o["base"] < cfg["platzrunde"]["gelb"]["basis_agl_ft"]:
        word = "tiefe Wolken"
    elif lv >= 1:
        word = "eingeschränkt fliegbar"
    elif o["base"] is None:
        word = "Wolken nicht gemeldet"
    else:
        word = "fliegbar"
    parts = []
    if o["base_agl"] is None:
        parts.append("Wolken nicht gemeldet")
    elif o["base_agl"] < NONE_FT:
        parts.append(f"Basis {int(o['base_agl'])} ft AGL")
    if o["vis"] is not None:
        parts.append(f"Sicht {o['vis']:.1f} km")
    if o["wx"]:
        parts.append(o["wx"])
    return lv, word, ", ".join(parts)


def comparison(ctx, jetzt):
    """Vergleichszeile 'Memmingen: Nebel · Bad Woerishofen (geschaetzt): fliegbar' samt Gruenden."""
    cfg = ctx["cfg"]
    umg = []
    for o in ctx["obs"]:
        if not o["in_filter"]:
            continue
        lv, word, txt = station_text(o, cfg)
        umg.append({"ic": o["ic"], "name": o["name"], "km": o["km"], "stufe": lv, "wort": word, "text": txt, "alter_min": o["age"],
                    "base_ednh_ft": None if o["base"] is None or o["base"] >= NONE_FT else o["base"]})
    worst = max((u["stufe"] for u in umg), default=None)
    zu = [u for u in umg if u["stufe"] >= 1]
    ed = ["fliegbar", "eingeschränkt fliegbar", "nicht fliegbar", "Nacht"][jetzt["level"]]
    platz = cfg["platz"]["name"]
    if jetzt["level"] in (1, 2) and zu and not jetzt.get("lokal", {}).get("fuer") and not jetzt.get("lokal", {}).get("gegen"):
        ed = "eingeschränkt fliegbar (unsicher)" if jetzt["level"] == 1 else ed
    near = umg[0] if umg else None
    if not near:
        zeile = f"Keine aktuellen Nachbar-METAR · {platz} (geschätzt): {ed}"
    elif len(zu) >= 2:
        words = sorted({u["wort"] for u in zu})
        zeile = f"Umgebung ({', '.join(u['name'] for u in zu)}): {'/'.join(words)} · {platz} (geschätzt): {ed}"
    else:
        shown = zu[0] if zu else near
        zeile = f"{shown['name']}: {shown['wort']} · {platz} (geschätzt): {ed}"
    dwd = []
    for sid, d in sorted((ctx.get("dwd") or {}).items(), key=lambda kv: kv[1].get("km", 999)):
        dwd.append({"id": sid, "name": d["name"], "km": d.get("km"), "elev_m": d["elev_m"], "rolle": d["rolle"], "alter_min": d["age"],
                    "sicht_km": None if d.get("vis") is None else round(d["vis"], 1), "spread": d.get("spread"), "bedeckung": d.get("cloud_cover")})
    sat = ctx.get("sat") or {}
    sat_o = None
    if sat.get("pixel"):
        sat_o = {"alter_min": sat.get("alter_min"), "pixel": {k: {"wolke": v["wolke"], "top_m": v.get("top_m")} for k, v in sat["pixel"].items()}}
    elif sat:
        sat_o = {"alter_min": sat.get("alter_min"), "veraltet": True}
    wc = ctx.get("webcam") or {}
    wc_o = {k: wc.get(k) for k in ("tag", "alter_min", "hinweis", "verhaeltnis", "sicht_klasse", "absolut", "blauer_himmel", "ref_n", "ref_ok", "sicht_min_km", "nur_untergrenze", "ziel_km") if k in wc} or None
    return {"zeile": zeile, "umgebung": umg, "umgebung_schlechtester": worst, "dwd": dwd, "satellit": sat_o, "webcam": wc_o,
            "ednh": {"stufe": jetzt["level"], "wort": ed, "sicherheit": jetzt["sicherheit"], "begruendung": jetzt["begruendung"]}}


RING_NAMES = ("N", "O", "S", "W")


def ring_check(ring, wdir, wspd, cfg):
    """Nahbereich (~10 km, Modell ICON-D2): Stabilitaets-/Luv-Pruefung und Uebungsraum-Hinweis.
    ring = [N, O, S, W] Basis ft AGL (NONE_FT = keine Wolke, None = unbekannt). wdir = Richtung, AUS der der Wind kommt.
    -> {'konflikt': str|None, 'uebungsraum': 'frei'|'eingeschränkt'|'nicht frei'|'unklar', 'text': str}"""
    pr = cfg["platzrunde"]
    gelb, gruen = pr["gelb"]["basis_agl_ft"], pr["gruen"]["basis_agl_ft"]
    tief = [i for i, v in enumerate(ring) if v is not None and v < gelb]
    mittel = [i for i, v in enumerate(ring) if v is not None and v < gruen]
    unbek = [i for i, v in enumerate(ring) if v is None]
    konflikt = None
    luv = None
    if wspd is not None and wspd >= 3 and wdir is not None:
        luv = int(round(wdir / 90.0)) % 4
        if luv in tief:
            konflikt = f"Nahbereich: tiefe Wolken im Luv ({RING_NAMES[luv]}, ~10 km, Basis ~{int(ring[luv])} ft) – können zum Platz driften"
    if konflikt is None and len(tief) >= 2:
        konflikt = f"Nahbereich (~10 km): tiefe Basis in {' und '.join(RING_NAMES[i] for i in tief)} – Lage am Platz fragil"
    if len(tief) >= 2:
        wort = "nicht frei"
    elif mittel or tief:
        wort = "eingeschränkt"
    elif len(unbek) >= 2:
        wort = "unklar"
    else:
        wort = "frei"
    teile = [f"{RING_NAMES[i]} {'frei' if ring[i] is not None and ring[i] >= NONE_FT else (str(int(ring[i])) + ' ft' if ring[i] is not None else '?')}" for i in range(4)]
    return {"konflikt": konflikt, "uebungsraum": wort, "text": "Basis im 10-km-Ring (Modell): " + ", ".join(teile), "luv": None if luv is None else RING_NAMES[luv]}


# ------------------------------------------------------------------ Gesamtbewertung
def build(ctx):
    """ctx -> {'stunden': [...], 'jetzt': {...}, 'tage': [...], 'vergleich': {...}, 'lokal': {...}}"""
    cfg, now = ctx["cfg"], ctx["now"]
    nc, kl = cfg["nowcast"], cfg["klassen"]
    t0 = floor_hour(now)
    obs, agg = ctx["obs"], ctx["agg"]

    ev = local_evidence(ctx)
    pts, why_diss = dissolution(ctx)
    fast = pts >= cfg["aufloesung"]["punkte_schnell"]
    b_rate = nc["basis_anstieg_aufloesung_ft_pro_h"] if fast else nc["basis_anstieg_ft_pro_h"]
    v_rate = nc["sicht_anstieg_aufloesung_km_pro_h"] if fast else nc["sicht_anstieg_km_pro_h"]
    # Deckel = schlechtester naher Platz (konservativ). Gemischte Lage (nur ein Teil schlecht) und keine Evidenz fuer
    # "EDNH zu": hoechstens gelb ("Umgebung eingeschraenkt, EDNH unklar"); eindeutige Lage (>= 75 % rot): voll.
    cap_b0, cap_v0 = agg.get("base_cap"), agg.get("vis_cap")
    # Stationen, die sich beurteilen lassen: ohne Wolkenangabe zaehlt eine Station nur, wenn ihre Sicht schlecht ist
    nb = len(agg["stufen"])
    full = (nb >= 3 and agg["n_rot"] / nb >= 0.75) or bool(ev["gegen"])
    gy = cfg["platzrunde"]["gelb"]
    if not full:
        if cap_b0 is not None:
            cap_b0 = max(cap_b0, gy["basis_agl_ft"])
        if cap_v0 is not None:
            cap_v0 = max(cap_v0, gy["sicht_km"])
    obs_level = ml.level_of(cap_v0, cap_b0, cfg) if (cap_v0 is not None or cap_b0 is not None) else None
    n_agree = sum(1 for lv in agg["stufen"].values() if obs_level is not None and lv == obs_level)
    obs_gut = obs_level == 0 and nb >= 2

    extra_caps = {"vis": [], "base": []}
    for kind, val, src in ev["caps"]:
        if val is not None:
            extra_caps[kind].append((val, src))

    # Deckel aus der Umgebung nur, wenn keine lokale Evidenz sie aufhebt
    use_cap_b = None if ev["base_gate"] else cap_b0
    use_cap_v = None if ev["vis_gate"] else cap_v0
    if use_cap_v is not None and ev.get("vis_floor"):
        use_cap_v = max(use_cap_v, ev["vis_floor"])            # Webcam belegt Untergrenze: Deckel steigt nur bis dorthin, nicht darueber

    # Anheben (Prognose zu schlecht, Beobachtung belegt Besserung): nur mit >= N uebereinstimmenden Plaetzen UND lokaler Evidenz
    can_raise = obs_gut and n_agree >= nc["anheben_erlaubt_ab_uebereinstimmung"] and (ev["vis_gate"] or ev["base_gate"] or nb >= 3) and not ev["gegen"]

    def p_model(k):
        b = ctx["model"]["base"].get(k)
        bd0 = rt.Dist.from_samples(b, kl["basis_ft"]) if b else None
        vd0 = (ctx.get("vis") or {}).get(k)
        g = cfg["platzrunde"]["gruen"]
        return (bd0.p_ge(g["basis_agl_ft"]) if bd0 else 0.0) * (vd0.p_ge(g["sicht_km"]) if vd0 else 0.0)

    # Meldet der Platz selbst METAR und ist er offen, ist das der staerkste lokale Beleg: die Prognose darf dann angehoben werden
    platz_metar = nb == 1 and agg["ids"] == [cfg["platz"]["icao"]]
    if platz_metar and obs_level == 0 and not ev["gegen"]:
        can_raise = True
    raise_w = (0.9, 0.6, 0.3) if platz_metar else (0.7, 0.4, 0.15)

    pm0 = p_model(iso(t0))
    if pm0 >= 0.5:
        can_raise = False        # Modell stimmt jetzt mit der Beobachtung ueberein: nichts anzuheben (und nie einen Nebelbeginn wegmischen)

    w_by_day = {}
    hours = []
    model = ctx["model"]
    zeit = ctx.get("_zeit", "tag")
    schluss = ctx.get("_schluss_uhr", 23)
    lead_max = max(0, int((max((parse_iso(k) for k in model["base"]), default=t0) - t0).total_seconds() // 3600))
    lead_max = min(lead_max, 120)
    taf = ctx.get("taf") or {}
    metas = ml.station_meta(cfg)
    for lead in range(0, lead_max + 1):
        t = t0 + timedelta(hours=lead)
        k = iso(t)
        day = t.astimezone(BERLIN).date()
        if day not in w_by_day:
            w_by_day[day] = day_window(day, cfg["platz"]["lat"], cfg["platz"]["lon"], cfg["tag"]["sonnenhoehe_grad"])
        night = nvfr_state(t, w_by_day[day], schluss) if zeit == "nacht_bis_23" else _night(t, w_by_day[day])
        samples = model["base"].get(k)
        bd = rt.Dist.from_samples(samples, kl["basis_ft"]) if samples and sum(1 for s in samples if s is not None) >= max(3, len(samples) // 2) else None
        vd = (ctx.get("vis") or {}).get(k)
        qb = "ICON-D2" if lead <= 48 else "ICON-EU"
        qv = ctx.get("vis_quelle", "Kalibrierung")
        blockers, konflikt = [], []
        if model.get("alter_h") is not None and model["alter_h"] > cfg["betrieb"]["max_alter_modell_h"]:
            blockers.append(f"Modelldaten veraltet (Lauf {model['alter_h']:.0f} h alt)")
        if model.get("incomplete"):
            blockers.append("ICON-Daten unvollständig")
        if lead <= nc["max_stunden"] and agg["n"] == 0:
            blockers.append("keine aktuellen METAR der Nachbarplätze")
        # Deckel
        cb = cv = None
        if lead <= nc["max_stunden"]:
            cb = cap_at(use_cap_b, lead, b_rate, nc["halte_stunden"])
            cv = cap_at(use_cap_v, lead, v_rate, nc["halte_stunden"])
            for val, _ in extra_caps["base"]:
                cb = val if cb is None else min(cb, cap_at(val, lead, b_rate, 3))
            for val, _ in extra_caps["vis"]:
                cv = val if cv is None else min(cv, cap_at(val, lead, v_rate, 3))
            if bd is not None and cb is not None:
                bd = bd.cap(cb)
            if vd is not None and cv is not None:
                vd = vd.cap(cv)
            if can_raise and lead <= 2 and p_model(k) <= pm0 + 0.1:
                w = raise_w[lead]
                if bd is not None and agg.get("base_median") is not None:
                    bd = rt.Dist.point(min(agg["base_median"], 5000), kl["basis_ft"]).mix(bd, w)
                if vd is not None and agg.get("vis_median") is not None:
                    vd = rt.Dist.point(agg["vis_median"], kl["sicht_km"]).mix(vd, w)
        # TAF: erwartet ein naher Platz rot -> kein Gruen
        if lead <= 18:
            for ic, tf in taf.items():
                m = metas.get(ic)
                if not m or m["km"] > 40:
                    continue
                if _taf_level(tf, (t + timedelta(minutes=30)).timestamp(), cfg, ic, True) == 2:
                    konflikt.append(f"TAF {ic} erwartet für diese Stunde Sicht/Basis unter Minimum")
                    break
        # Nahbereich-Ring (10 km): nur Kontext fuer die Sicherheit, die Ampel selbst bleibt am Platz
        rc = None
        om0 = (ctx.get("om") or {}).get(k) or {}
        if lead <= 12 and (model.get("ring") or {}).get(k):
            rc = ring_check(model["ring"][k], om0.get("wind_direction_10m"), om0.get("wind_speed_10m"), cfg)
            if rc["konflikt"] and (lead <= 6 or "fragil" in rc["konflikt"]):
                konflikt.append(rc["konflikt"])
        # Widerspruch lokaler Quellen untereinander (z. B. Webcam klar, Satellit Wolke)
        if lead <= 3 and ev["widerspruch"]:
            konflikt.append("lokale Quellen widersprechen sich: " + "; ".join(a["text"] for a in ev["gegen"]))
        # Modell zeigt tief/Nebel, lokale Evidenz sagt offen
        wind = None
        om = (ctx.get("om") or {}).get(k)
        if om:
            # Beobachtung nur in der laufenden und naechsten Stunde; das Ensemble zaehlt erst ab morgen (heute nur Hinweis)
            wind = {"w": om.get("wind_speed_10m"), "g": om.get("wind_gusts_10m"), "d": om.get("wind_direction_10m"), "ens": (ctx.get("ens") or {}).get(k),
                    "obs": [o for o in obs if o.get("in_filter")] if lead <= 1 else None, "zaehlt": day > now.astimezone(BERLIN).date()}
        nds = niederschlag_stunde(ctx.get("om") or {}, t)
        if lead <= 1 and ev["vis_gate"] and rt.nebel_code(cfg, nds) is not None:     # jetzt belegt gute Sicht schlaegt den Modell-Nebel
            del nds["wc"]
        if lead == 0:
            wx = sorted({o["wx"] for o in obs if o.get("in_filter") and o.get("wx") and ml.TS_FZ_RE.search(o["wx"]) and o["ic"] == cfg["platz"]["icao"]}
                        or {o["wx"] for o in obs if o.get("in_filter") and o.get("wx") and ml.TS_FZ_RE.search(o["wx"])})
            if wx:
                nds["ts"] = wx[0]
        h = {"t": t, "lead": lead, "base": bd, "vis": vd, "wind_in": wind, "nds": nds, "night": night, "konflikt": konflikt, "blocker": blockers,
             "belegt_ok": lead <= 1 and n_agree >= 2 and not ev["widerspruch"], "quelle_base": qb, "quelle_vis": qv,
             "os": obs_level, "og": ev["vis_gate"] and ev["base_gate"], "kr": can_raise}
        out = rt.rate_hour(cfg, h)
        if rc:
            out["_ring_text"] = rc["text"]
        out["deckel_basis_ft"] = None if cb is None else int(round(cb))
        out["deckel_sicht_km"] = None if cv is None else round(cv, 1)
        out["_t"] = t
        hours.append(out)

    jetzt = dict(hours[0]) if hours else {}
    jetzt.pop("_t", None)
    jetzt["ring_text"] = jetzt.pop("_ring_text", None)
    pos, neg = [], []
    icao = cfg["platz"]["icao"]
    if agg["n"] and agg["ids"] == [icao]:
        pos.append(f"METAR am Platz ({icao})")
    elif agg["n"]:
        pos.append(f"{agg['n']} Nachbar-METAR im Filter ({', '.join(agg['ids'])}), Basis auf {icao} umgerechnet")
    for f in ev["fuer"]:
        pos.append(f["text"])
    for a in ev["gegen"]:
        neg.append(a["text"])
    for n in ev["hinweise"]:
        pos.append(n)
    for ic, tf in sorted(taf.items()):
        if (metas.get(ic) or {}).get("km", 99) <= 40 and ml.taf_abgelaufen(tf, now.timestamp()):
            pos.append(f"TAF {ic} abgelaufen – nicht gewertet")
    if why_diss:
        pos.append("Auflösung: " + ", ".join(why_diss))
    elif obs_level is not None and obs_level >= 1:
        neg.append("keine Anzeichen für baldige Auflösung")
    jetzt["begruendung_gegen"], jetzt["begruendung_fuer"] = neg, pos
    jetzt["begruendung"] = [g["text"] for g in jetzt.get("grund", [])] + neg + pos
    jetzt["lokal"] = {"sicht_besser": ev["vis_gate"], "basis_besser": ev["base_gate"], "fuer": [f["text"] for f in ev["fuer"]], "gegen": [a["text"] for a in ev["gegen"]]}
    if obs_level is not None and obs_level >= 1 and not (ev["vis_gate"] and ev["base_gate"]) and jetzt.get("level") in (1, 2):
        jetzt["begruendung_gegen"].insert(0, f"Umgebung eingeschränkt/geschlossen, {icao}-Lage ohne lokale Evidenz unklar → vorsichtig bewertet")
        jetzt["begruendung"].insert(0, jetzt["begruendung_gegen"][0])
    vergleich = comparison({**ctx, "agg": agg}, jetzt) if hours else None
    active = ("nvfr",) if zeit == "nacht_bis_23" else ("tag",)
    wins = rt.compute_windows(hours, now, cfg, active_states=active)
    for w in wins:
        w["stufe"] = rt.day_level(w, cfg["fenster"]["mindestlaenge_h"])
    for h in hours:
        h.pop("_t", None)
        h.pop("_ring_text", None)
    bw = {d.isoformat(): [iso(v[0]), iso(v[1])] if v else None for d, v in w_by_day.items()}
    jetzt.pop("e", None)
    return {"stunden": hours, "rwy": rt.runways(cfg), "jetzt": jetzt, "tage": wins, "vergleich": vergleich, "bcmt_ecet": bw,
            "ensemble": {"ok": bool(ctx.get("ens"))}, "obs_stufe": obs_level, "aufloesung": {"punkte": pts, "schnell": fast, "gruende": why_diss},
            "deckel": {"basis_ft": None if cap_b0 is None else round(cap_b0), "sicht_km": None if cap_v0 is None else round(cap_v0, 1),
                       "basis_aufgehoben": ev["base_gate"], "sicht_aufgehoben": ev["vis_gate"], "angehoben": bool(can_raise)}}


def _night(t, win):
    from fwutil import night_state
    return night_state(t, None, win)


def niederschlag_stunde(om, t):
    """Niederschlag, Wettercode und CAPE der Stunde ab t. Open-Meteo gibt Menge und Wahrscheinlichkeit fuer die vorangegangene Stunde an,
    Wettercode und CAPE als Augenblickswert: es zaehlt der unguenstigere Wert von Stundenanfang und Stundenende."""
    werte = [om.get(iso(t)) or {}, om.get(iso(t + timedelta(hours=1))) or {}]
    out = {}
    for name, key in (("pp", "precipitation_probability"), ("mm", "precipitation"), ("wc", "weather_code"), ("cape", "cape")):
        v = [x[key] for x in werte if x.get(key) is not None]
        if v:
            gewitter = [c for c in v if 95 <= c <= 99] if name == "wc" else []
            out[name] = max(gewitter or v)
    return out


def nvfr_state(t, win, close_hour=23):
    """Zeitstatus fuer NVFR (EDJA): 'nvfr' zwischen ECET und close_hour (Ortszeit), 'teil' bei ECET-Uebergang,
    'tag_ausserhalb' vor ECET, 'nachtflugverbot' ab close_hour bzw. fruehmorgens (<6 Uhr)."""
    hr = t.astimezone(BERLIN).hour
    if hr >= close_hour or hr < 6:
        return "nachtflugverbot"
    if not win:
        return "nvfr"
    _, ecet = win
    t1 = t + timedelta(hours=1)
    if t1 <= ecet:
        return "tag_ausserhalb"
    if t >= ecet:
        return "nvfr"
    return "teil"


def build_mode(ctx, mode_key):
    """Berechnet eine zusaetzliche Modus-Bewertung ('ifr' fuer EDNH oder 'nvfr' fuer EDJA)."""
    mcfg = (ctx["cfg"].get("modi") or {}).get(mode_key)
    if not mcfg:
        return None
    cfg_m = dict(ctx["cfg"])
    cfg_m["platz"] = {**ctx["cfg"]["platz"], **mcfg["platz"]}
    cfg_m["platzrunde"] = {**ctx["cfg"]["platzrunde"], "gruen": mcfg["gruen"], "gelb": mcfg["gelb"]}
    ctx_m = {**ctx, "cfg": cfg_m, "_zeit": mcfg.get("zeit", "tag"), "_schluss_uhr": mcfg.get("schluss_uhr", 23),
             }
    if mcfg["platz"].get("icao") != ctx["cfg"]["platz"].get("icao"):
        # Fremdplatz (z. B. EDJA bei NVFR): direkte Platz-METAR nutzen, keine EDNH-Webcam/Feedback uebernehmen
        icao = mcfg["platz"]["icao"]
        direct = [o for o in (ctx.get("obs") or []) if o["ic"] == icao]
        # eigene Meldung: Basis ueber dem eigenen Platz (nicht auf den Hauptplatz umgerechnet); sonst die Nachbarn mit den NVFR-Schwellen
        ctx_m["agg"] = ml.aggregate([{**direct[0], "base": direct[0]["base_agl"], "in_filter": True}] if direct else ctx.get("obs") or [], cfg_m)
        ctx_m["webcam"] = None
        ctx_m["feedback"] = []
        ctx_m["gelernt"] = None
    elif ctx.get("obs") is not None:
        ctx_m["agg"] = ml.aggregate(ctx["obs"], cfg_m)
    res = build(ctx_m)
    return {"jetzt": res["jetzt"], "stunden": res["stunden"], "tage": res["tage"], "deckel": res["deckel"], "rwy": res["rwy"]}
