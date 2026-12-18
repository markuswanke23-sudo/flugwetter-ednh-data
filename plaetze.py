"""Volle Bewertung fuer alle weiteren Plaetze, mit derselben Logik wie EDNH -> <ausgabe>/plaetze/<ICAO>.json.

Je Platz: ICON-D2/EU-Basis aus den eigenen Gitterzellen (iconmodel.EXTRA), Open-Meteo fuer Wind und Sicht, METAR/TAF
(eigener METAR, sonst Nachbarplaetze). Webcam, Satellit, DWD-Stationen und Lernkorrektur gibt es
nur fuer EDNH. Die Dateien werden vom Workflow ohne Versionsgeschichte veroeffentlicht (Zweig 'plaetze').
"""
import copy
import json
import math
import os
import time
from datetime import datetime, timedelta, timezone

import assess
import fwconfig
import iconmodel as im
import metarlib as ml
import net
import omdata
import trend as trend_log
import visibility as vis
from fwutil import floor_hour, iso, parse_iso
from net import log

HERE = os.path.dirname(os.path.abspath(__file__))
OM_URL = "https://api.open-meteo.com/v1/forecast"
ENS_URL = "https://ensemble-api.open-meteo.com/v1/ensemble"
CACHE_FILE = "plaetze_cache.json"
ENS_TTL_H = 6               # das ECMWF-Ensemble kommt nur alle 6 h neu (schont das Open-Meteo-Kontingent)
ENS_CHUNK = 6
BUDGET_MIN = 30             # nach dieser Laufzeit keine weiteren Plaetze mehr (Workflow-Schritt: 35 min)
MITTE_AB_NM = 25            # ab dieser Entfernung wird auch die Streckenmitte bewertet (wie die Karte: _routeGeo)


def load(path=None):
    """Weitere Plaetze (EDNH steht ebenfalls in der Liste: fuer seine NVFR-Datei, gerechnet mit den EDNH-Daten)."""
    try:
        with open(path or os.path.join(HERE, "plaetze.json"), encoding="utf-8") as f:
            return json.load(f)["plaetze"]
    except Exception as e:  # noqa: BLE001
        log("Platzliste nicht lesbar:", e)
        return []


def entfernung_nm(a, b):
    r = math.pi / 180
    x = math.sin((b["lat"] - a["lat"]) * r / 2) ** 2 + math.cos(a["lat"] * r) * math.cos(b["lat"] * r) * math.sin((b["lon"] - a["lon"]) * r / 2) ** 2
    return 3440.065 * 2 * math.atan2(math.sqrt(x), math.sqrt(1 - x))


def mitten(cfg, places):
    """Streckenmitten zu weiter entfernten Zielen als eigene Rechenpunkte (ohne Piste, ohne eigene Datei)."""
    start = cfg["platz"]
    return [{"icao": "M_" + p["icao"], "ziel": p["icao"], "name": "Streckenmitte " + p["icao"], "lat": round((start["lat"] + p["lat"]) / 2, 3),
             "lon": round((start["lon"] + p["lon"]) / 2, 3), "elev_m": round((start["elev_m"] + p["elev_m"]) / 2)}
            for p in places if p["icao"] != start["icao"] and not p.get("nur_modell") and round(entfernung_nm(start, p)) >= MITTE_AB_NM]


def points(cfg, places):
    """Rechenpunkte mit eigenen Gitterzellen: alle Plaetze ausser dem Hauptplatz, dazu die Streckenmitten."""
    return [p for p in places if p["icao"] != cfg["platz"]["icao"]] + mitten(cfg, places)


def station_pool(cfg, places):
    """Alle METAR-Stationen: die konfigurierten plus jeder Platz der Liste, der selbst METAR meldet."""
    pool = [dict(s) for s in cfg["stationen"]["metar"]]
    have = {s["icao"] for s in pool} | {s["icao"] for s in cfg["stationen"].get("anzeige_nur", [])}
    for p in places:
        if p.get("metar") and p["icao"] not in have:
            pool.append({"icao": p["icao"], "name": p["name"], "lat": p["lat"], "lon": p["lon"], "elev_m": p["elev_m"], "gewicht": 1.0})
    return pool


def config_for(cfg, p, pool):
    """Konfiguration mit diesem Platz als Bezugspunkt; Basis orange folgt seiner Platzrundenhoehe (fwconfig.platz_minima)."""
    c = copy.deepcopy(cfg)
    c["platz"] = {k: p[k] for k in ("icao", "name", "lat", "lon", "elev_m", "rwy_kurs", "rwy_kurs2", "referenz", "circuit_height_ft_agl") if k in p}
    fwconfig.platz_minima(c)
    for gruppe, werte in (p.get("minima") or {}).items():          # eigene Grenzen eines Platzes (plaetze.json "minima")
        c["platzrunde"][gruppe] = {**c["platzrunde"][gruppe], **werte}
    only = copy.deepcopy(cfg["stationen"].get("anzeige_nur", []))
    own = [s for s in only if s["icao"] == p["icao"]]            # am eigenen Platz zaehlt auch eine sonst nur angezeigte Station
    c["stationen"]["metar"] = copy.deepcopy(pool) + own
    c["stationen"]["anzeige_nur"] = [s for s in only if s["icao"] != p["icao"]]
    for mode in (c.get("modi") or {}).values():
        mode["platz"] = dict(c["platz"])
    return c


def minima_je_platz(cfg, places):
    """{icao: Orange-Basis, Platzrundenhoehe und Quelle} fuer die Anzeige der Karte (VFR)."""
    out = {}
    for p in places:
        c = config_for(cfg, p, [])
        out[p["icao"]] = {"orange_ft": c["platzrunde"]["gelb"]["basis_agl_ft"],
                          "platzrunde_ft": p.get("circuit_height_ft_agl") or cfg["platzrunde"]["platzrunde_standard_ft_agl"],
                          "quelle": p.get("circuit_quelle") or "Standardannahme"}
    return out


def _jload(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return default


def _jsave(path, obj):
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(path + ".tmp", path)


def _multi(base, places, query, source, timeout=60):
    """Open-Meteo mit mehreren Orten in einem Abruf -> Liste in der Reihenfolge von places."""
    lat = ",".join(str(p["lat"]) for p in places)
    lon = ",".join(str(p["lon"]) for p in places)
    j = net.get_json(f"{base}?latitude={lat}&longitude={lon}&{query}", timeout, source=source)
    out = j if isinstance(j, list) else [j]
    if len(out) != len(places):
        raise ValueError(f"{source}: {len(out)} statt {len(places)} Orte")
    return out


def fetch_hourly(places, model=None):
    hoehen = ",".join(str(p["elev_m"]) for p in places)
    q = f"hourly={omdata.OM_VARS}&wind_speed_unit=kn&forecast_days=5&timezone=UTC&elevation={hoehen}" + (f"&models={model}" if model else "")
    return {p["icao"]: omdata._hours(j) for p, j in zip(places, _multi(OM_URL, places, q, "open-meteo-plaetze"))}


def fetch_calvars(places):
    q = f"hourly={vis.CAL_VARS}&forecast_days=5&timezone=UTC"            # Einheiten wie beim Training der Kalibrierung (km/h)
    return {p["icao"]: j for p, j in zip(places, _multi(OM_URL, places, q, "open-meteo-plaetze-kal"))}


def _members(h):
    sfx = [k[len("wind_speed_10m"):] for k in h if k.startswith("wind_speed_10m")]
    out = {}
    for i, t in enumerate(h.get("time", [])):
        mem = []
        for s in sfx:
            w = (h.get("wind_speed_10m" + s) or [None] * (i + 1))[i]
            g = (h.get("wind_gusts_10m" + s) or [None] * (i + 1))[i]
            d = (h.get("wind_direction_10m" + s) or [None] * (i + 1))[i]
            if w is not None:
                mem.append([w, g if g is not None else w, d])
        out[t[:13] + ":00Z"] = mem
    return out


def fetch_ensemble(places, out_dir, now, max_alter_h=12):
    """{icao: {stunde: [(wind, boe, richtung)]}}, ENS_TTL_H Stunden zwischengespeichert. Fehlende Plaetze: ohne Ensemble."""
    path = os.path.join(out_dir, CACHE_FILE)
    cache = _jload(path, {})
    data = cache.get("data") or {}
    try:
        alter = now - parse_iso(cache["at"])
        fresh = alter < timedelta(hours=ENS_TTL_H)
    except Exception:  # noqa: BLE001
        alter, fresh = None, False
    if fresh and all(p["icao"] in data for p in places):
        return data
    got = {}
    q = "hourly=wind_speed_10m,wind_direction_10m,wind_gusts_10m&models=ecmwf_ifs025&wind_speed_unit=kn&forecast_days=5&timezone=UTC"
    for i in range(0, len(places), ENS_CHUNK):
        part = places[i:i + ENS_CHUNK]
        try:
            for p, j in zip(part, _multi(ENS_URL, part, q, "open-meteo-plaetze-ensemble", 90)):
                got[p["icao"]] = _members(j.get("hourly") or {})
        except Exception as e:  # noqa: BLE001
            log("Ensemble Plaetze fehlgeschlagen:", e)
    if len(got) == len(places):
        _jsave(path, {"at": iso(now), "data": got})
    if alter is None or alter > timedelta(hours=max_alter_h):          # veraltetes Ensemble nicht mehr verwenden
        data = {}
    return {**data, **got}


def _vis(cfg, cal, omc):
    if cal:
        d = vis.vis_dists(cfg, cal, omc)
        return {k: v[0] for k, v in d.items()}, d
    d = {}
    for k, (_, mv) in vis.om_rows(omc).items():
        P = vis.shift_down([1.0 if i == vis.vclass(mv) else 0.0 for i in range(6)], 0.3)
        d[k[:13] + ":00Z"] = (assess.rt.Dist(vis.CLASS_EDGES, P), mv, mv, vis.vclass(mv), 0.0)
    return {k: v[0] for k, v in d.items()}, d


def _model(d2, eu, t0, t0e, icao, alter_h, ruc=None, t0r=None, ruc_h=24):
    pts = im.point_model(d2["model"], icao)
    base = im.samples_d2(pts, t0)
    if t0e is not None and eu.get("model") and icao in eu["model"][0].get("plaetze", {}):
        d2_end = t0 + timedelta(hours=im.STEPS[-1])
        extra = im.samples_eu(im.point_model(eu["model"], icao, eu=True), t0e, d2_end + timedelta(hours=1))
        base.update({k: v for k, v in extra.items() if k not in base})
    ring = im.ring_d2(pts, t0)
    lauf = iso(t0)
    if t0r is not None and ruc and ruc.get("model") and icao in ruc["model"][0].get("plaetze", {}):
        im.merge_ruc(base, ring, im.point_model(ruc["model"], icao), t0r, ruc_h)
        lauf = iso(t0r)
    return pts, {"ring": ring, "base": base, "alter_h": alter_h, "incomplete": not d2.get("komplett", True), "lauf": lauf}


def build_place(ctx_main, cfg_p, p, model, metars, om, ens, cal, omc):
    """-> (ctx, vis_voll) fuer diesen Platz; ctx wie in dwd_icond2.main."""
    now_ts = ctx_main["now"].timestamp()
    obs = ml.latest_per_station(metars, cfg_p, now_ts)
    umgebung = obs
    own = [o for o in obs if o["ic"] == p["icao"]]
    if own:                                   # eigener METAR am Platz geht vor Nachbarn
        obs = own
    vis_d, vis_full = _vis(cfg_p, cal, omc)
    ctx = {"cfg": cfg_p, "now": ctx_main["now"], "obs": obs, "agg": ml.aggregate(obs, cfg_p),
           "model": model, "vis": vis_d, "vis_quelle": ctx_main["vis_quelle"], "om": om, "ens": ens, "taf": ctx_main["taf"],
           "om_stand": iso(ctx_main["now"]) if om else None,                       # Plaetze: Abruf in diesem Lauf
           "dwd": {}, "sat": None, "webcam": None, "gelernt": None, "verlauf": ctx_main.get("verlauf"), "regeln": ctx_main.get("regeln"), "roh": ctx_main.get("roh"),
           "obs_umland": umgebung}
    return ctx, vis_full


def vergleichen(ctx, key, stunden, now):
    """"vor" an die Stunden haengen (Vorhersage von gestern, nach Regelaenderung aus den Rohwerten neu bewertet)."""
    roh = ctx.get("roh")
    return trend_log.anwenden(ctx["verlauf"], key, stunden, now, ctx.get("regeln"), None if roh is None else roh.zugriff(ctx, key, now))


def document(ctx, bew, now, t0, t0e, hours_legacy, sicht_legacy, compact, t0r=None):
    ic, verlauf = ctx["cfg"]["platz"]["icao"], ctx.get("verlauf")
    nvfr = assess.build_mode(ctx, "nvfr")
    bew["stunden"] = compact(bew["stunden"])
    if verlauf is not None:
        bew["vor_stand"] = vergleichen(ctx, f"{ic}:vfr", bew["stunden"], now)
    if nvfr:
        nvfr["stunden"] = compact(nvfr["stunden"])
        if verlauf is not None:
            nvfr["vor_stand"] = vergleichen(ctx, f"{ic}:nvfr", nvfr["stunden"], now)
        bew["modi"] = {"nvfr": nvfr}
    ruc_h = ctx["cfg"].get("modell", {}).get("ruc_stunden", 24)
    basis_txt = f"ICON-D2-RUC bis +{ruc_h} h, ICON-D2 bis +48 h, danach ICON-EU" if t0r is not None else "ICON-D2 bis +48 h, danach ICON-EU"
    bew["modelle"] = {"basis": basis_txt, "sicht": ctx["vis_quelle"]}
    return {"icao": ctx["cfg"]["platz"]["icao"], "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "lauf": iso(t0), "ruc_lauf": None if t0r is None else iso(t0r), "eu_lauf": None if t0e is None else iso(t0e), "stunden": hours_legacy, "sicht_stunden": sicht_legacy,
            "bewertung": {"version": 2, "regel_version": ctx.get("regeln"), "erzeugt": iso(now), **bew}}


def mittelpunkt(ctx_main, cfg, m, pool, d2, eu, t0, t0e, alter_h, metars, om, cal, omc, compact, ruc=None, t0r=None):
    """Bewertung der Streckenmitte fuer VFR und NVFR, ohne Ensemble (schont das Kontingent) -> {modus: {stunden, rwy}}"""
    cfg_m = config_for(cfg, m, pool)
    _, model = _model(d2, eu, t0, t0e, m["icao"], alter_h, ruc=ruc, t0r=t0r, ruc_h=cfg.get("modell", {}).get("ruc_stunden", 24))
    ctx, _ = build_place(ctx_main, cfg_m, m, model, metars, om, {}, cal, omc)
    out = {}
    for mode, bew in (("vfr", assess.build(ctx)), ("nvfr", assess.build_mode(ctx, "nvfr"))):
        if not bew:
            continue
        stunden = compact(bew["stunden"])
        if ctx.get("verlauf") is not None:
            vergleichen(ctx, f"{m['icao']}:{mode}", stunden, ctx_main["now"])
        out[mode] = {"stunden": stunden, "rwy": bew["rwy"]}
    return out


def umland(cfg, orte, now, stunden=15, places=()):
    """Modellwerte je METAR-Station (auch Auswahlplaetze mit METAR, die im Umkreis erscheinen koennen) fuer die Vorschau der Karte: {icao: [[stunde, basis_ft ueber Grund (9999 = keine), sicht_km]]}."""
    ab, bis = iso(now.replace(minute=0, second=0, microsecond=0)), iso(now + timedelta(hours=stunden))
    out = {}
    for s in cfg["stationen"]["metar"] + cfg["stationen"].get("anzeige_nur", []) + [p for p in places if p.get("metar")]:
        d = orte.get(s["icao"]) or {}
        sicht = {h["t"]: h.get("vis_km_cal") for h in d.get("sicht_stunden") or []}
        rows = [[h["t"], h["basis_roh_ft"], sicht.get(h["t"])] for h in d.get("stunden") or [] if ab <= h["t"] <= bis and h.get("basis_roh_ft") is not None]
        if rows:
            out[s["icao"]] = rows
    return out


def run(cfg, places, ctx_main, d2, eu, t0, t0e, out_dir, legacy_fields, compact, cal, t_start=None, ruc=None, t0r=None):
    """Rechnet alle Plaetze und schreibt je eine Datei. Fehler bei einem Platz beruehren die anderen und EDNH nicht.
    -> {icao: dokument}"""
    now = ctx_main["now"]
    target = os.path.join(out_dir, "plaetze")
    os.makedirs(target, exist_ok=True)
    pts = points(cfg, places)
    pool = station_pool(cfg, places)
    alter_h = (now - t0).total_seconds() / 3600
    if t0r is not None:
        alter_h = min(alter_h, (now - t0r).total_seconds() / 3600)
    ruc_h = cfg.get("modell", {}).get("ruc_stunden", 24)
    ids = ",".join(s["icao"] for s in pool + cfg["stationen"].get("anzeige_nur", []))
    metars, tafs = [], {}
    try:
        metars = net.get_json(f"https://aviationweather.gov/api/data/metar?ids={ids}&format=json&hours={cfg['metar']['hours']}", 30, source="metar-plaetze") or []
        for t in net.get_json(f"https://aviationweather.gov/api/data/taf?ids={ids}&format=json", 30, source="taf-plaetze") or []:
            tafs[t.get("icaoId")] = t
    except Exception as e:  # noqa: BLE001
        log("METAR/TAF der Plaetze fehlgeschlagen:", e)
    om = fetch_hourly(pts, cfg.get("modell", {}).get("om_modell"))      # ohne Wind keine Bewertung: Fehler bricht hier ab (Karte zeigt dann keine)
    omc = fetch_calvars(pts)
    mitte_zu = {m["ziel"]: m for m in mitten(cfg, places)}
    ens = fetch_ensemble([p for p in pts if "ziel" not in p], out_dir, now, cfg["platzrunde"]["wind"]["ensemble_max_alter_h"])
    main = {**ctx_main, "taf": {**tafs, **(ctx_main.get("taf") or {})}}
    out = {}
    for p in places:
        ic = p["icao"]
        if t_start is not None and (time.time() - t_start) / 60 > BUDGET_MIN:
            log("Plaetze: Zeitbudget erschoepft, Rest ausgelassen ab", ic)
            break
        try:
            if ic == cfg["platz"]["icao"]:
                # Hauptplatz: dieselben Eingaben wie icond2.json, nur die NVFR-Bewertung bezogen auf EDNH statt EDJA
                cfg_p = copy.deepcopy(cfg)
                for mode in (cfg_p.get("modi") or {}).values():
                    mode["platz"] = dict(cfg["platz"])
                ctx = {**ctx_main, "cfg": cfg_p}
                bew, hours, sicht = assess.build(ctx), [], []
            elif p.get("nur_modell"):                 # nur Modellwerte fuer die Umland-Vorschau, keine Bewertung/Datei
                cfg_p = config_for(cfg, p, pool)
                d2_pts, model = _model(d2, eu, t0, t0e, ic, alter_h, ruc=ruc, t0r=t0r, ruc_h=ruc_h)
                hours, sicht = legacy_fields({"model": d2_pts}, eu, t0, t0e, {"stunden": []}, _vis(cfg_p, cal, omc[ic])[1], model["base"])
                out[ic] = {"icao": ic, "stunden": hours, "sicht_stunden": sicht}
                continue
            else:
                cfg_p = config_for(cfg, p, pool)
                d2_pts, model = _model(d2, eu, t0, t0e, ic, alter_h, ruc=ruc, t0r=t0r, ruc_h=ruc_h)
                ctx, vis_full = build_place(main, cfg_p, p, model, metars, om[ic], ens.get(ic) or {}, cal, omc[ic])
                bew = assess.build(ctx)
                hours, sicht = legacy_fields({"model": d2_pts}, eu, t0, t0e, bew, vis_full, model["base"])
                m = mitte_zu.get(ic)
                if m:
                    try:
                        bew["mitte"] = mittelpunkt(main, cfg, m, pool, d2, eu, t0, t0e, alter_h, metars, om[m["icao"]], cal, omc[m["icao"]], compact, ruc=ruc, t0r=t0r)
                    except Exception as e:  # noqa: BLE001
                        log(f"Streckenmitte {ic} fehlgeschlagen:", repr(e))
            doc = document(ctx, bew, now, t0, t0e, hours, sicht, compact, t0r=t0r)
            _jsave(os.path.join(target, ic + ".json"), doc)
            out[ic] = doc
        except Exception as e:  # noqa: BLE001
            log(f"Platz {ic} fehlgeschlagen:", repr(e))
    log(f"Plaetze: {len(out)}/{len(places)} berechnet")
    return out
