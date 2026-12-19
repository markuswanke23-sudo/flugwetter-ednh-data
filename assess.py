"""Gesamtbewertung eines Platzes (Konfiguration cfg["platz"]).

Grundlage ist das Modell am Platzpunkt (ICON-D2/EU + Sichtkalibrierung). Meldet der Platz selbst METAR, hat es Vorrang fuer die laufende
und die naechste Stunde. Meldungen anderer Plaetze aendern die Stufe nicht; sie liefern nur den Umland-Hinweis.
Beobachtungen am Platz selbst (Webcam) koennen die Werte deckeln.
"""
from datetime import timedelta

import fwconfig
import hinweise
import metarlib as ml
import nebel
import rating as rt
import umland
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
    mb = ctx["model"]["base"]
    b0, b3 = mb.get(k(0)), mb.get(k(3))
    if b0 and b3:
        q0, q3 = sorted(b0)[len(b0) // 4], sorted(b3)[len(b3) // 4]
        if q3 >= max(1.5 * q0, cfg["platzrunde"]["gelb"]["basis_agl_ft"]):
            pts += 1
            why.append("ICON hebt die Basis in 3 h")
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
            if wc.get("absolut") and wc.get("nur_untergrenze") and wc.get("sicht_min_km") and wc["sicht_min_km"] < cfg["platzrunde"]["gruen"]["sicht_km"]:
                vis_floor = max(vis_floor or 0.0, wc["sicht_min_km"])
                notes.append(f"Webcam: Ziel {wc.get('ziel_name') or ''} in {wc.get('ziel_km')} km klar erkennbar → Sicht mindestens ca. {wc['sicht_min_km']} km (Untergrenze, {al if al is not None else '?'} min alt); kein Beleg für ≥ 5 km")
            elif k and wc.get("absolut"):
                txt = f"Webcam: Fernsicht {k} km ({wc.get('konfidenz', 'mittel')}, Ziel {wc.get('ziel_km')} km, {al if al is not None else '?'} min alt)"
                if k in (">8", "5-8"):
                    if wc.get("sicht_min_km"):
                        vis_floor = max(vis_floor or 0.0, wc["sicht_min_km"])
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
        notes.append(f"Höhenstation {h['name']} ({h['elev_m']:.0f} m): Sicht {h['vis']:.0f} km, Tal schlechter – Hochnebel/Inversion möglich (kein Beleg für den Platz)")
    sat = ctx.get("sat")
    if sat and sat.get("pixel"):
        ic = cfg["platz"]["icao"]
        e = sat["pixel"].get(ic)
        if e is not None and not e.get("wolke"):
            notes.append(f"Satellit: {ic}-Pixel wolkenfrei ({sat.get('alter_min', '?')} min alt)")
        elif e is not None and e.get("wolke") and (e.get("top_m") is None or e["top_m"] <= 3500):
            against.append({"quelle": "satellit", "text": f"Satellit: Wolke über {ic} (Top {int(e['top_m'])} m)" if e.get("top_m") else f"Satellit: Wolke über {ic}", "aspekt": "basis", "alter_min": sat.get("alter_min")})
    g = ctx.get("gelernt")
    if g and g.get("ok"):          # gelernt je Lage der Nachbarplaetze: nur zur Information, kein Beleg
        notes.append(g["text"])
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
    ed = ["fliegbar", "eingeschränkt fliegbar", "nicht fliegbar", "Nacht", "unbekannt"][jetzt["level"]]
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
def _platz_metar(ctx):
    """Frische Meldung des Platzes selbst (oder None)."""
    icao = ctx["cfg"]["platz"]["icao"]
    return next((o for o in ctx["obs"] if o["ic"] == icao), None)


def _vorrang(dist, wert, gewicht, edges):
    """Beobachtung am Platz mit dem Gewicht einmischen (1,0 = nur die Beobachtung)."""
    if wert is None or gewicht <= 0:
        return dist
    punkt = rt.Dist.point(wert, edges)
    return punkt if dist is None or gewicht >= 1 else punkt.mix(dist, gewicht)


def build(ctx):
    """ctx -> {'stunden': [...], 'jetzt': {...}, 'tage': [...], 'vergleich': {...}, 'lokal': {...}}"""
    cfg, now = ctx["cfg"], ctx["now"]
    nc, kl = cfg["nowcast"], cfg["klassen"]
    icao = cfg["platz"]["icao"]
    t0 = floor_hour(now)
    obs, agg = ctx["obs"], ctx["agg"]
    own = _platz_metar(ctx)

    ev = local_evidence(ctx)
    lage_platz = None
    klar_by_day, neblig = {}, set()
    pts, why_diss = dissolution(ctx)
    fast = pts >= cfg["aufloesung"]["punkte_schnell"]
    b_rate = nc["basis_anstieg_aufloesung_ft_pro_h"] if fast else nc["basis_anstieg_ft_pro_h"]
    v_rate = nc["sicht_anstieg_aufloesung_km_pro_h"] if fast else nc["sicht_anstieg_km_pro_h"]
    # Deckel nur aus Belegen am Platz selbst (Webcam)
    extra_caps = {"vis": [], "base": []}
    for kind, val, src in ev["caps"]:
        if val is not None:
            extra_caps[kind].append((val, src))
    own_base = None if own is None else own["base_agl"]
    own_vis = None if own is None else own["vis"]
    obs_level = ml.level_of(own_vis, own_base, cfg) if (own_base is not None or own_vis is not None) else None
    refs = umland.referenzen(cfg, ctx.get("obs_umland") or obs)          # nur fuer den Hinweis, sie veraendern keinen Wert
    gewicht = nc["platz_metar_gewicht"]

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
        # Meldung am Platz geht vor (jetzt und naechste Stunde)
        if own is not None and lead < len(gewicht):
            bd = _vorrang(bd, own_base, gewicht[lead], kl["basis_ft"])
            vd = _vorrang(vd, own_vis, gewicht[lead], kl["sicht_km"])
        # Deckel aus Belegen am Platz
        cb = cv = None
        if lead <= nc["max_stunden"]:
            for val, _ in extra_caps["base"]:
                cb = val if cb is None else min(cb, cap_at(val, lead, b_rate, 3))
            for val, _ in extra_caps["vis"]:
                cv = val if cv is None else min(cv, cap_at(val, lead, v_rate, 3))
            if bd is not None and cb is not None:
                bd = bd.cap(cb)
            if vd is not None and cv is not None:
                vd = vd.cap(cv)
        # TAF des Platzes: erwartet er rot -> kein Gruen
        if lead <= 18 and icao in taf and icao in metas:
            if _taf_level(taf[icao], (t + timedelta(minutes=30)).timestamp(), cfg, icao, True) == 2:
                konflikt.append(f"TAF {icao} erwartet für diese Stunde Sicht/Basis unter Minimum")
        # Nahbereich-Ring (10 km, Modell): nur Kontext fuer die Sicherheit, die Ampel selbst bleibt am Platz
        rc = None
        om0 = (ctx.get("om") or {}).get(k) or {}
        if lead <= 12 and (model.get("ring") or {}).get(k):
            rc = ring_check(model["ring"][k], om0.get("wind_direction_10m"), om0.get("wind_speed_10m"), cfg)
            if rc["konflikt"] and (lead <= 6 or "fragil" in rc["konflikt"]):
                konflikt.append(rc["konflikt"])
        # Widerspruch lokaler Quellen untereinander (z. B. Webcam klar, Satellit Wolke)
        if lead <= 3 and ev["widerspruch"]:
            konflikt.append("lokale Quellen widersprechen sich: " + "; ".join(a_["text"] for a_ in ev["gegen"]))
        wind = None
        om = (ctx.get("om") or {}).get(k)
        if om:
            # Beobachtung am Platz nur in der laufenden und naechsten Stunde; das Ensemble zaehlt erst ab morgen (heute nur Hinweis)
            wind = {"w": om.get("wind_speed_10m"), "g": om.get("wind_gusts_10m"), "d": om.get("wind_direction_10m"), "ens": (ctx.get("ens") or {}).get(k),
                    "obs": [own] if own is not None and lead <= 1 else None, "zaehlt": day > now.astimezone(BERLIN).date()}
        nds = niederschlag_stunde(cfg, ctx.get("om") or {}, t)
        if lead <= 1 and ev["vis_gate"] and rt.nebel_code(cfg, nds) is not None:     # jetzt belegt gute Sicht schlaegt den Modell-Nebel
            del nds["wc"]
        if lead == 0 and own is not None and own.get("wx") and ml.TS_FZ_RE.search(own["wx"]):
            nds["ts"] = own["wx"]
        if lead == 0:                                  # Lage am Platz (Modell bzw. eigene Meldung) fuer den Umland-Vergleich
            lage_platz = umland.lage(cfg, None if bd is None else bd.quantile(0.5), None if vd is None else vd.quantile(0.5),
                                     rt.nebel_code(cfg, nds) is not None or bool(own and own["fog"]))
        # Nebelrisiko (nebel.py): Punktescore; Belege am Platz (Webcam, eigene Meldung) gehen in den ersten zwei Stunden vor
        sicht_med = None if vd is None else vd.quantile(0.5)
        lokal_t = t.astimezone(BERLIN)
        heute_lokal = now.astimezone(BERLIN).date()
        umland_vis = [o for o in obs if o.get("in_filter") and o.get("vis") is not None]
        umland_alle_klar = len(umland_vis) >= 2 and all(o["vis"] >= 8.0 and not o.get("fog") for o in umland_vis)
        platz_klar_jetzt = bool(
            ev["vis_gate"]
            or (ev["base_gate"] and not ev["gegen"] and umland_alle_klar)
            or (own is not None and own_vis is not None and own_vis >= cfg["platzrunde"]["nebel"]["sicht_km"] and not own["fog"])
        )
        if lokal_t.date() not in klar_by_day:
            klar_by_day[lokal_t.date()] = nebel.klare_nacht(cfg, ctx.get("om") or {}, t)
        nk, npts, merkmale = nebel.bewerte(cfg, om, sicht_med, rt.nebel_code(cfg, nds),
                                           referenz_dunst=lead <= 3 and any(r["dunst"] for r in refs),
                                           nacht_klar=klar_by_day[lokal_t.date()], vormittag=lokal_t.hour < nebel.VORMITTAG_BIS)
        if nk < 1 and not (platz_klar_jetzt and lokal_t.date() == heute_lokal) and nebel.haelt_an(cfg, om, t, lokal_t.date() in neblig):
            nk, merkmale = 1, ["nebliger Morgen, Auflösung unsicher (schwacher Wind)"]
        if lead <= 1 and platz_klar_jetzt:
            nk = 0
        elif lead <= 1 and nk == 2 and ev.get("vis_floor") is not None and ev["vis_floor"] >= cfg["platzrunde"]["gelb"]["sicht_km"]:
            nk = 1
            merkmale = [f"Webcam belegt ≥ {ev['vis_floor']:.1f} km Sicht, Modell warnt vor Nebel".replace(".", ",")] + merkmale
        elif nk == 2 and platz_klar_jetzt and lokal_t.date() == heute_lokal and lead <= cfg["platzrunde"]["nebel"].get("klar_deckel_lead_h", 4) and not any(r["dunst"] for r in refs):
            nk = 1
            merkmale = ["Platz aktuell frei, Modell warnt vor Nebel"] + merkmale
        if nk == 2 and lokal_t.hour < nebel.VORMITTAG_BIS and not night_dunkel(night):
            neblig.add(lokal_t.date())
        # ohne Wind oder Niederschlag keine Stufe besser als vorher: die Stunde wird grau, Rot bleibt (rating.bewerten)
        fehlt = not om or om.get("wind_speed_10m") is None or om.get("precipitation") is None
        h = {"t": t, "lead": lead, "daten_fehlen": fehlt, "rot_vorher": fehlt and k in (ctx.get("rot_vorher") or ()),
             "base": bd, "vis": vd, "nebel": nk, "nebel_text": ", ".join(merkmale) if nk else "", "wind_in": wind, "nds": nds, "night": night, "konflikt": konflikt, "blocker": blockers,
             "belegt_ok": lead <= 1 and own is not None and not ev["widerspruch"], "quelle_base": qb, "quelle_vis": qv,
             "os": obs_level, "og": ev["vis_gate"] and ev["base_gate"]}
        out = rt.rate_hour(cfg, h)
        if om:                                         # dieselben Modellwerte, die die Stufe bestimmen: die Anzeige liest sie aus der Stundenzeile
            out["met"] = stundenwerte(om)
        zusatz = hinweise.stunde(cfg, om)
        if nk == 0 and npts >= cfg["platzrunde"]["nebel"]["mittel_ab"] and not (lead <= 1 and platz_klar_jetzt) and not night_dunkel(night):
            zusatz.append("Nebelgefahr (enger Spread)")
        if zusatz:
            out["hinweise"] = zusatz
        if rc:
            out["_ring_text"] = rc["text"]
        deckel_b = [x for x in (cb, own_base if own is not None and lead < len(gewicht) and own_base is not None and own_base < NONE_FT else None) if x is not None]
        deckel_v = [x for x in (cv, own_vis if own is not None and lead < len(gewicht) else None) if x is not None]
        out["deckel_basis_ft"] = int(round(min(deckel_b))) if deckel_b else None
        out["deckel_sicht_km"] = round(min(deckel_v), 1) if deckel_v else None
        out["_t"] = t
        hours.append(out)

    rt.zeitversatz(cfg, hours)                  # ab morgen: Randabzug neben schlechteren Stunden
    jetzt = dict(hours[0]) if hours else {}
    jetzt.pop("_t", None)
    jetzt["ring_text"] = jetzt.pop("_ring_text", None)
    pos, neg = [], []
    if own is not None:
        pos.append(f"METAR am Platz ({icao}) hat Vorrang für jetzt und die nächste Stunde")
    for f in ev["fuer"]:
        pos.append(f["text"])
    for a_ in ev["gegen"]:
        neg.append(a_["text"])
    for n in ev["hinweise"]:
        pos.append(n)
    if icao in taf and ml.taf_abgelaufen(taf[icao], now.timestamp()):
        pos.append(f"TAF {icao} abgelaufen – nicht gewertet")
    if why_diss:
        pos.append("Auflösung: " + ", ".join(why_diss))
    jetzt["begruendung_gegen"], jetzt["begruendung_fuer"] = neg, pos
    jetzt["begruendung"] = [g["text"] for g in jetzt.get("grund", [])] + neg + pos
    jetzt["lokal"] = {"sicht_besser": ev["vis_gate"], "basis_besser": ev["base_gate"], "fuer": [f["text"] for f in ev["fuer"]], "gegen": [a_["text"] for a_ in ev["gegen"]]}
    om_jetzt = (ctx.get("om") or {}).get(iso(t0)) or {}
    hinweis = umland.hinweis(cfg, refs, lage_platz if jetzt.get("level") != 3 else None, om_jetzt.get("wind_direction_10m"), om_jetzt.get("wind_speed_10m"))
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
    return {"om_stand": ctx.get("om_stand"), "klima": fwconfig.klima(cfg["platz"]["icao"]), "stunden": hours, "rwy": rt.runways(cfg), "jetzt": jetzt, "tage": wins, "vergleich": vergleich, "bcmt_ecet": bw,
            "ensemble": {"ok": bool(ctx.get("ens"))}, "obs_stufe": obs_level, "aufloesung": {"punkte": pts, "schnell": fast, "gruende": why_diss},
            "umland_hinweis": hinweis,
            "deckel": {"basis_ft": None if own_base is None or own_base >= NONE_FT else round(own_base), "sicht_km": None if own_vis is None else round(own_vis, 1),
                       "basis_aufgehoben": ev["base_gate"], "sicht_aufgehoben": ev["vis_gate"], "angehoben": False}}


def night_dunkel(night):
    return night in ("dunkel", "nachtflugverbot")


def _night(t, win):
    from fwutil import night_state
    return night_state(t, None, win)


def stundenwerte(om):
    """Wind (kt), Richtung, Temperatur, Taupunkt, Luftdruck (MSL) und 0°-Grenze (ft MSL, auf 100) einer Modellstunde."""
    r = lambda k, n=1: None if om.get(k) is None else round(om[k], n)
    fz = om.get("freezing_level_height")
    return {"w": r("wind_speed_10m"), "g": r("wind_gusts_10m"), "d": r("wind_direction_10m", 0), "t": r("temperature_2m"), "td": r("dew_point_2m"),
            "p": r("pressure_msl"), "fz": None if fz is None else int(round(fz * 3.28084 / 100.0) * 100)}


def niederschlag_stunde(cfg, om, t):
    """Niederschlag, Wettercode, CAPE und Niederschlagsart der Stunde ab t. Open-Meteo gibt Menge und Wahrscheinlichkeit fuer die
    vorangegangene Stunde an, Wettercode und CAPE als Augenblickswert: es zaehlt der unguenstigere Wert von Stundenanfang und
    Stundenende; beim Wettercode Gewitter vor gefrierend vor Schnee vor dem Rest."""
    werte = [om.get(iso(t)) or {}, om.get(iso(t + timedelta(hours=1))) or {}]
    out = {}
    for name, key in (("pp", "precipitation_probability"), ("mm", "precipitation"), ("wc", "weather_code"), ("cape", "cape")):
        v = [x[key] for x in werte if x.get(key) is not None]
        if v:
            if name == "wc":
                n = cfg["platzrunde"]["niederschlag"]
                for gruppe in (range(95, 100), n["gefrierend_wettercodes"], n["schnee_wettercodes"] + n["schneeregen_wettercodes"]):
                    vor = [c for c in v if c in gruppe]
                    if vor:
                        v = vor
                        break
            out[name] = max(v)
    temp = [x["temperature_2m"] for x in werte if x.get("temperature_2m") is not None]
    schnee = [x["snowfall"] for x in werte if x.get("snowfall") is not None]
    art = rt.niederschlag_art(cfg, out.get("wc"), min(temp) if temp else None, out.get("mm"), max(schnee) if schnee else None)
    if art:
        out["art"] = art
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
    ctx_m = {**ctx, "cfg": cfg_m, "_zeit": mcfg.get("zeit", "tag"), "_schluss_uhr": mcfg.get("schluss_uhr", 23), "rot_vorher": ctx.get("rot_vorher_nvfr"),
             }
    if mcfg["platz"].get("icao") != ctx["cfg"]["platz"].get("icao"):
        # Fremdplatz (z. B. EDJA bei NVFR): direkte Platz-METAR nutzen, keine EDNH-Webcam uebernehmen
        icao = mcfg["platz"]["icao"]
        direct = [o for o in (ctx.get("obs") or []) if o["ic"] == icao]
        # eigene Meldung: Basis ueber dem eigenen Platz (nicht auf den Hauptplatz umgerechnet); sonst die Nachbarn mit den NVFR-Schwellen
        ctx_m["obs"] = direct + [o for o in ctx.get("obs") or [] if o["ic"] != icao]
        ctx_m["agg"] = ml.aggregate([{**direct[0], "base": direct[0]["base_agl"], "in_filter": True}] if direct else ctx.get("obs") or [], cfg_m)
        ctx_m["webcam"] = None
        ctx_m["gelernt"] = None
    elif ctx.get("obs") is not None:
        ctx_m["agg"] = ml.aggregate(ctx["obs"], cfg_m)
    res = build(ctx_m)
    return {"jetzt": res["jetzt"], "stunden": res["stunden"], "tage": res["tage"], "deckel": res["deckel"], "rwy": res["rwy"], "klima": res["klima"]}
