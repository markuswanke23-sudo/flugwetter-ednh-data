#!/usr/bin/env python3
"""Flugwetter EDNH: Pipeline (laeuft alle 30 min per GitHub Actions) -> icond2.json

Ablauf: ICON-D2/EU-Basis (DWD Open Data) + Open-Meteo (Sicht-Kalibrierung, Wind, Ensemble) + METAR/TAF der Nachbarplaetze
-> zentrale Bewertung (assess.py / rating.py) -> icond2.json  (Webapp, HA und NAS zeigen nur noch an).

Aufruf: python dwd_icond2.py [ausgabeordner]      Benoetigt: pip install -r requirements.txt
Exit-Code: 0 = ok, 2 = Quelle seit mehreren Laeufen ausgefallen / Daten veraltet (Datei wurde trotzdem geschrieben),
           1 = es konnte keine Datei geschrieben werden.
"""
import json
import os
import statistics
import sys
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import assess
import dwdobs
import fwconfig
import iconmodel as im
import learn
import metarlib as ml
import mosmix
import niederschlag_wahr
import net
import omdata
import plaetze
import rating as rt
import regelversion
import satellite
import trend as trend_log
import rohlauf
import visibility as vis
import warnungen
import webcam
from fwutil import floor_hour, iso, parse_iso, sun_elevation
from net import log

CFG = fwconfig.load()
OUT = sys.argv[1] if len(sys.argv) > 1 else "."
PLAETZE = plaetze.load()       # weitere Plaetze: je eine volle Bewertung in plaetze/<ICAO>.json
T_START = time.time()          # Laufbeginn: Grundlage fuer das Auslassen von ICON-EU nach langem ICON-D2-Lauf


def jload(name, default):
    try:
        with open(os.path.join(OUT, name), encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return default


def jsave(name, obj):
    tmp = os.path.join(OUT, name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, os.path.join(OUT, name))


# ---------------------------------------------------------------- Modell (ICON-D2 und ICON-EU)
def frist(cache, schluessel):
    """Bis wann ein neuer Modelllauf geladen wird (Minuten nach Laufbeginn). Nur wenn ein frueherer, passender Lauf vorliegt:
    sonst gaebe es nichts zu veroeffentlichen, dann ohne Grenze."""
    m, grenze = cache.get("model"), CFG["modell"].get(schluessel)
    if not grenze or not m or cache.get("bezug") != CFG["modell"].get("basis_bezug") or not im.has_points(m):
        return None
    return T_START + grenze * 60


def load_model_d2(status):
    cache = jload("model_cache.json", {})
    try:
        run = im.latest_run()
        if cache.get("run") != run or cache.get("bezug") != CFG["modell"].get("basis_bezug") or (cache.get("model") and ("ring" not in cache["model"][0] or not im.has_points(cache["model"]))):
            log("ICON-D2-Lauf", run, "- rechne Modell (Kern + 10-km-Ring) ...")
            im.FRIST = frist(cache, "d2_laden_bis_min") if cache.get("model") and "ring" in cache["model"][0] else None
            model = im.compute_model(run)
            if im.is_complete(model):
                cache = {"run": run, "model": model, "komplett": True, "bezug": CFG["modell"].get("basis_bezug")}
                jsave("model_cache.json", cache)
            else:
                log("ICON-D2-Lauf", run, "unvollstaendig (Felder fehlen) - nicht gecacht")
                status["d2_unvollstaendig"] = run
                if not cache.get("model"):
                    cache = {"run": run, "model": model, "komplett": False, "bezug": CFG["modell"].get("basis_bezug")}
        else:
            log("ICON-D2-Lauf unveraendert", run)
    except im.Zeitbudget as e:
        log("ICON-D2-Lauf", run, f"noch nicht vollstaendig ({e}): weiter mit Lauf {cache.get('run')}, der naechste Lauf setzt dort fort")
        status["d2_vertagt"] = run
    except Exception as e:  # noqa: BLE001
        log("ICON-D2-Abruf fehlgeschlagen, nutze Cache:", e)
        net.FAILS["icon-d2"] = repr(e)
    finally:
        im.FRIST = None
    return cache


def shadow_ceiling(d2, now):
    """Schattenbetrieb: ICON-D2-Feld CEILING neben der CLC>=50%-Basis in ceiling_compare.json protokollieren (Auswertung: tools/auswerten_ceiling.py).
    Hat keinen Einfluss auf die Bewertung; jeder Fehler wird nur geloggt. Einmal je Modelllauf; wird ausgelassen, wenn der Lauf schon zu lange dauert."""
    try:
        if not d2.get("model") or not d2.get("komplett", True):
            return
        logf = jload("ceiling_compare.json", [])
        if any(e.get("run") == d2["run"] for e in logf):
            return
        if (time.time() - T_START) / 60 > CFG["modell"]["eu_ueberspringen_nach_min"]:
            log("CEILING-Vergleich ausgelassen (Lauf dauert schon zu lange)")
            return
        e = im.ceiling_shadow(d2["run"], d2["model"])
        if not e:
            log("CEILING-Vergleich: keine Daten")
            return
        e["logged"] = iso(now)
        cut = iso(now - timedelta(days=CFG["modell"]["ceiling_log_tage"]))
        logf = [x for x in logf if x.get("logged", "") >= cut] + [e]
        jsave("ceiling_compare.json", logf)
        log("CEILING-Vergleich geloggt:", d2["run"], len(e["steps"]), "Schritte")
    except Exception as ex:  # noqa: BLE001
        log("CEILING-Vergleich fehlgeschlagen (ohne Folgen):", repr(ex))


def load_model_ruc(status):
    """ICON-D2-RUC (stuendlich, 0-27 h) fuer die Wolkenbasis heute. Optional: bei Fehler/Timeout gilt ICON-D2 als Rueckfall."""
    if not CFG["modell"].get("ruc_aktiv"):
        return {}
    cache = jload("model_cache_ruc.json", {})
    try:
        if (time.time() - T_START) / 60 > CFG["modell"]["eu_ueberspringen_nach_min"]:
            log("ICON-D2-RUC uebersprungen (Lauf dauert schon zu lange)")
            return cache
        run = im.latest_run_ruc()
        if cache.get("run") != run or cache.get("bezug") != CFG["modell"].get("basis_bezug") or (cache.get("model") and ("ring" not in cache["model"][0] or not im.has_points(cache["model"]))):
            log("ICON-D2-RUC-Lauf", run, "- rechne Modell (0-27 h) ...")
            budget = CFG["modell"].get("ruc_laden_bis_min", 5)
            im.FRIST = time.time() + budget * 60 if budget else None
            model = im.compute_model_ruc(run)
            if im.is_complete(model):
                cache = {"run": run, "model": model, "komplett": True, "bezug": CFG["modell"].get("basis_bezug")}
                jsave("model_cache_ruc.json", cache)
            else:
                log("ICON-D2-RUC-Lauf", run, "unvollstaendig - nicht gecacht, weiter mit Cache/ICON-D2")
                status["ruc_unvollstaendig"] = run
        else:
            log("ICON-D2-RUC-Lauf unveraendert", run)
    except im.Zeitbudget as e:
        log("ICON-D2-RUC-Lauf", run, f"noch nicht vollstaendig ({e}): weiter mit Cache/ICON-D2")
        status["ruc_vertagt"] = run
    except Exception as e:  # noqa: BLE001
        log("ICON-D2-RUC-Abruf fehlgeschlagen, Rueckfall auf ICON-D2:", e)
    finally:
        im.FRIST = None
    return cache


def shadow_ruc(d2, now, ruc=None):
    """Vergleichsprotokoll: ICON-D2-RUC-Basis (CLC>=50%) neben ICON-D2 in ruc_compare.json (Auswertung: pipeline/auswerten_ruc.py).
    Nutzt ein bereits geladenes RUC-Modell ohne Extra-Download; im reinen Schattenbetrieb (ruc_aktiv=false) laedt es selbst."""
    try:
        if not d2.get("model") or not d2.get("komplett", True):
            return
        logf = jload("ruc_compare.json", [])
        if ruc and ruc.get("model") and ruc.get("komplett", True):
            run_ruc = ruc["run"]
            if any(e.get("run") == run_ruc for e in logf):
                return
            e = im.ruc_compare_entry(run_ruc, ruc["model"], d2["run"], d2["model"])
        else:
            if (time.time() - T_START) / 60 > CFG["modell"]["eu_ueberspringen_nach_min"]:
                log("RUC-Vergleich ausgelassen (Lauf dauert schon zu lange)")
                return
            run_ruc = im.latest_run_ruc()
            if any(e.get("run") == run_ruc for e in logf):
                return
            budget = CFG["modell"].get("ruc_laden_bis_min", 5)
            e = im.ruc_shadow(run_ruc, d2["run"], d2["model"], frist=time.time() + budget * 60 if budget else None)
        if not e:
            log("RUC-Vergleich: keine vollstaendigen Daten")
            return
        e["logged"] = iso(now)
        cut = iso(now - timedelta(days=CFG["modell"].get("ruc_log_tage", 14)))
        logf = [x for x in logf if x.get("logged", "") >= cut] + [e]
        jsave("ruc_compare.json", logf)
        log("RUC-Vergleich geloggt:", run_ruc, "vs", d2["run"], len(e["steps"]), "Schritte")
    except Exception as ex:  # noqa: BLE001
        log("RUC-Vergleich fehlgeschlagen (ohne Folgen):", repr(ex))


def load_model_eu(status=None, t_start=None):
    """ICON-EU nur ab Stunde d2_ende noetig. Hat ICON-D2 in diesem Lauf schon laenger als 'eu_ueberspringen_nach_min' gebraucht, wird ein
    neuer EU-Lauf ausgelassen (alter Cache bleibt; der naechste, dann schnelle Lauf holt ihn), damit der Gesamtlauf nicht ausufert."""
    cache = jload("model_cache_eu.json", {})
    try:
        run = im.latest_run_eu()
        if cache.get("run") != run and t_start is not None and (time.time() - t_start) / 60 > CFG["modell"]["eu_ueberspringen_nach_min"]:
            log("ICON-EU-Lauf", run, f"uebersprungen: ICON-D2 hat schon {(time.time() - t_start) / 60:.0f} min gebraucht")
            if status is not None:
                status["eu_uebersprungen"] = run
        elif cache.get("run") != run or cache.get("bezug") != CFG["modell"].get("basis_bezug") or not im.has_points(cache.get("model")):
            log("neuer ICON-EU-Lauf", run, "- rechne ...")
            im.FRIST = frist(cache, "eu_laden_bis_min")
            model = im.compute_model_eu(run)
            if im.is_complete(model):
                cache = {"run": run, "model": model, "bezug": CFG["modell"].get("basis_bezug")}
                jsave("model_cache_eu.json", cache)
            else:
                log("ICON-EU unvollstaendig - nicht gecacht")
                if not cache.get("model"):
                    cache = {"run": run, "model": model}
    except im.Zeitbudget as e:
        log("ICON-EU-Lauf", run, f"noch nicht vollstaendig ({e}): weiter mit Lauf {cache.get('run')}, der naechste Lauf setzt dort fort")
        if status is not None:
            status["eu_vertagt"] = run
    except Exception as e:  # noqa: BLE001
        log("ICON-EU fehlgeschlagen, nutze Cache:", e)
        net.FAILS["icon-eu"] = repr(e)
    finally:
        im.FRIST = None
    return cache


# ---------------------------------------------------------------- Hauptlauf
def satellite_log(sat, now):
    """Pixel-Historie (3 Tage) fuer spaetere Trefferstatistik 'Satellit frei vs. Beobachtung'"""
    if not sat or not sat.get("pixel"):
        return
    log_ = jload("satellite_log.json", [])
    if log_ and log_[-1].get("datei") == sat["datei"]:
        return
    log_.append({"t": iso(now), "datei": sat["datei"], "pixel": {k: [int(v["wolke"]), v["top_m"]] for k, v in sat["pixel"].items()}})
    cut = iso(now - timedelta(days=3))
    jsave("satellite_log.json", [e for e in log_ if e["t"] >= cut])


def main():
    now = datetime.now(timezone.utc)
    status = {}
    im.configure(CFG, OUT, extra=plaetze.points(CFG, PLAETZE))
    prev = jload("icond2.json", {})

    d2 = load_model_d2(status)
    shadow_ceiling(d2, now)
    ruc = load_model_ruc(status)
    shadow_ruc(d2, now, ruc=ruc)
    if not d2.get("model"):
        log("kein ICON-D2-Modell verfuegbar")
        return write_failure(now, prev, "ICON-D2 nicht verfuegbar")
    t0 = im.run_time(d2["run"])
    base_samples = im.samples_d2(d2["model"], t0)
    d2_end = t0 + timedelta(hours=im.STEPS[-1])
    eu = load_model_eu(status, T_START)
    t0e = None
    if eu.get("model"):
        t0e = im.run_time(eu["run"])
        base_samples.update({k: v for k, v in im.samples_eu(eu["model"], t0e, d2_end + timedelta(hours=1)).items() if k not in base_samples})
    model_alter = (now - t0).total_seconds() / 3600
    ring = im.ring_d2(d2["model"], t0)
    t0r = None
    if ruc.get("model") and ruc.get("komplett", True):
        tr = im.run_time(ruc["run"])
        if tr >= t0 and (now - tr).total_seconds() / 3600 <= CFG["betrieb"].get("max_alter_modell_h", 7):
            im.merge_ruc(base_samples, ring, ruc["model"], tr, CFG["modell"].get("ruc_stunden", 24))
            t0r = tr
            model_alter = min(model_alter, (now - tr).total_seconds() / 3600)
            log("ICON-D2-RUC aktiv fuer die naechsten", CFG["modell"].get("ruc_stunden", 24), "h ab", iso(tr))
    model = {"ring": ring, "base": base_samples, "alter_h": model_alter, "incomplete": not d2.get("komplett", True), "lauf": iso(t0r or t0)}

    # ---- Beobachtungen
    ids = ",".join(s["icao"] for s in CFG["stationen"]["metar"] + CFG["stationen"].get("anzeige_nur", []))
    metars, tafs = [], {}
    try:
        metars = net.get_json(f"https://aviationweather.gov/api/data/metar?ids={ids}&format=json&hours={CFG['metar']['hours']}", 30, source="metar") or []
    except Exception as e:  # noqa: BLE001
        log("METAR-Abruf fehlgeschlagen:", e)
    try:
        for t in net.get_json(f"https://aviationweather.gov/api/data/taf?ids={ids}&format=json", 30, source="taf") or []:
            tafs[t.get("icaoId")] = t
    except Exception as e:  # noqa: BLE001
        log("TAF-Abruf fehlgeschlagen:", e)
    obs = ml.latest_per_station(metars, CFG, now.timestamp())
    # ---- weitere Messpunkte: DWD-SYNOP (Brightsky), Satellit, Webcam (alles optional: Ausfall -> Hinweis, kein Abbruch)
    dwd = {}
    try:
        dwd = dwdobs.fetch(CFG, now)
    except Exception as e:  # noqa: BLE001
        log("DWD-Stationen fehlgeschlagen:", e)
    agg = ml.aggregate(obs, CFG, extra_vis=dwdobs.extra_vis(CFG, dwd))
    sat = None
    try:
        pts = {CFG["platz"]["icao"]: CFG["platz"], **{s["icao"]: s for s in CFG["stationen"]["metar"]}}
        sat = satellite.fetch(CFG, now, pts)
        satellite_log(sat, now)
    except Exception as e:  # noqa: BLE001
        log("Satellit fehlgeschlagen:", e)
    klarluft = bool(len(agg["stufen"]) >= 3 and agg["vis_min"] is not None and agg["vis_min"] >= 8.0 and (agg["base_min"] or 0) >= 3000)
    wcam = None
    try:
        wcam = webcam.evaluate(CFG, now, OUT, klarluft)
    except Exception as e:  # noqa: BLE001
        log("Webcam fehlgeschlagen:", e)
        net.FAILS["webcam"] = repr(e)

    # ---- Open-Meteo: Wind, Ensemble, Sichtkalibrierung
    om, om_stand = omdata.fetch_hourly_gesichert(CFG, OUT, now)
    ens = omdata.fetch_ensemble(CFG)
    vis_info, vis_d, vis_quelle, vis_cal = {}, {}, "keine", None
    try:
        cal = vis_cal = vis.get_calibration(CFG, now, OUT)
        omc = net.get_json(f"https://api.open-meteo.com/v1/forecast?latitude={CFG['platz']['lat']}&longitude={CFG['platz']['lon']}&hourly={vis.CAL_VARS}&forecast_days=5&timezone=UTC", 40, source="open-meteo-kal")
        if cal:
            vis_d = vis.vis_dists(CFG, cal, omc)
            vis_quelle = "Kalibrierung (Open-Meteo-Features, METAR-trainiert)"
            vis_info = {"kalibrierung": cal.get("fit"), "qualitaet": cal.get("qualitaet_cv14d")}
        else:
            for k, (f, mv) in vis.om_rows(omc).items():
                P = vis.shift_down([1.0 if i == vis.vclass(mv) else 0.0 for i in range(6)], 0.3)
                vis_d[k[:13] + ":00Z"] = (rt.Dist(vis.CLASS_EDGES, P), mv, mv, vis.vclass(mv), 0.0)
            vis_quelle = "Open-Meteo-Modellsicht (unkalibriert)"
    except Exception as e:  # noqa: BLE001
        log("Sichtprognose fehlgeschlagen:", e)

    gelernt, lernstand = None, {}
    try:
        tag = sun_elevation(now, CFG["platz"]["lat"], CFG["platz"]["lon"]) > CFG["tag"]["sonnenhoehe_grad"]
        gelernt, lernstand = learn.update(CFG, OUT, now, agg, tag)
    except Exception as e:  # noqa: BLE001
        log("Lernen fehlgeschlagen:", e)
    ctx = {"cfg": CFG, "now": now, "obs": obs, "agg": agg, "model": model, "vis": {k: v[0] for k, v in vis_d.items()},
           "vis_quelle": vis_quelle, "om": om, "om_stand": om_stand or (iso(now) if om else None),
           "rot_vorher": rote_stunden((prev.get("bewertung") or {}).get("stunden")),
           "rot_vorher_nvfr": rote_stunden((((prev.get("bewertung") or {}).get("modi") or {}).get("nvfr") or {}).get("stunden")),
           "ens": ens, "taf": tafs, "dwd": dwd, "sat": sat, "webcam": wcam, "gelernt": gelernt,
           "regeln": regelversion.version(CFG)}
    ctx["obs_umland"] = obs
    bew = assess.build(ctx)
    bew_full_hours = bew["stunden"]
    modi_out = {}
    for mk in ("nvfr",):
        try:
            mb = assess.build_mode(ctx, mk)
            if mb:
                mb["stunden"] = compact_hours(mb["stunden"])
                modi_out[mk] = mb
        except Exception as e:  # noqa: BLE001
            log(f"Modus {mk} fehlgeschlagen:", e)

    # ---- Altfelder (aeltere Karten-Versionen, z. B. HA auf dem NAS)
    hours_legacy, sicht_legacy = legacy_fields(d2, eu, t0, t0e, bew, vis_d, base_samples)
    bew["stunden"] = compact_hours(bew["stunden"])
    if modi_out:
        bew["modi"] = modi_out
    bew["lernstand"] = lernstand
    verlauf = trend_log.load(OUT)                  # Vorhersage von gestern: jede Stunde bekommt den Vergleichswert "vor"
    ctx["roh"] = rohlauf.Speicher.laden(OUT)       # Rohwerte fruehrer Laeufe: Pfeile ueberstehen Regelaenderungen
    try:
        key = f"{CFG['platz']['icao']}:vfr"
        bew["vor_stand"] = trend_log.anwenden(verlauf, key, bew["stunden"], now, ctx["regeln"], ctx["roh"].zugriff(ctx, key, now))
        ctx["verlauf"] = verlauf
        trend_log.save(OUT, verlauf)
    except Exception as e:  # noqa: BLE001
        log("Vorhersage-Verlauf fehlgeschlagen:", e)
    ruc_h = CFG["modell"].get("ruc_stunden", 24)
    basis_txt = f"ICON-D2-RUC bis +{ruc_h} h, ICON-D2 bis +48 h, danach ICON-EU" if t0r is not None else "ICON-D2 bis +48 h, danach ICON-EU"
    bew["modelle"] = {"basis": basis_txt, "sicht": vis_quelle}
    flog = jload("forecast_log.json", [])
    try:
        import verify
        verif = verify.run(OUT, CFG, obs, flog, now, bew, agg=agg, cmp_now=omdata.fetch_models_compare(CFG))
    except Exception as e:  # noqa: BLE001
        log("Verifikation fehlgeschlagen:", e)
        verif = jload("verification.json", {})
    try:
        entry = {"issued": iso(now), "platz": CFG["platz"]["icao"], "run": iso(t0), "regeln": ctx["regeln"], "hours": []}
        try:                                     # tatsaechliche Lage dieser Stunde (Wahrheit fuer tools/kalibrierung.py)
            import verify
            entry["ref"] = verify.referenz(obs, CFG)
        except Exception as e:  # noqa: BLE001
            log("Referenz fuers Log fehlgeschlagen:", e)
        folge = folgestunden(bew["stunden"], now, CFG["verifikation"])
        lg = {h["t"]: h for h in hours_legacy}
        sl = {h["t"]: h for h in sicht_legacy}
        for h in bew["stunden"][: CFG["verifikation"]["log_stunden"] + 1]:
            b_ft = (lg.get(h["t"]) or {}).get("basis_ft")
            entry["hours"].append({"t": h["t"], "basis_ft": None if b_ft is None else min(int(b_ft), 9999), "vis_km": (sl.get(h["t"]) or {}).get("vis_km"),
                                   "level": h["level"], "p_gruen": h.get("p_gruen"), "p_nicht_rot": h.get("p_nicht_rot"),
                                   **{k: h[k] for k in ("ens_p_gelb", "ens_p_rot", "chance_basis") if k in h}, **log_felder(h)})
        schon = {h["t"] for h in entry["hours"]}
        entry["hours"] += [{"t": h["t"], "level": h["level"], **{k: h[k] for k in ("p_gruen", "p_nicht_rot", "ens_p_rot", "chance_basis") if k in h}, **log_felder(h)}
                           for h in folge if h["t"] not in schon]
        if not any(e["issued"][:13] == entry["issued"][:13] for e in flog):          # eine Ausgabe je Stunde (Log bleibt klein)
            try:                                 # DWD MOSMIX mitschreiben (nur Log), nur bei neuer Ausgabe
                vorher = next((e["mosmix"]["stand"] for e in reversed(flog) if e.get("mosmix")), None)
                mos = mosmix.fuers_log(CFG, now, vorher)
                if mos:
                    entry["mosmix"] = mos
            except Exception as e:  # noqa: BLE001
                log("MOSMIX fehlgeschlagen:", e)
            flog.append(entry)
        cut = iso(now - timedelta(days=CFG["verifikation"]["log_tage"]))
        flog = [e for e in flog if e["issued"] >= cut]
        jsave("forecast_log.json", flog)
    except Exception as e:  # noqa: BLE001
        log("Log fehlgeschlagen:", e)
    try:                                             # woechentlicher Bericht zur Trefferquote (kalibrierung/)
        import kalibrierbericht
        if kalibrierbericht.faellig(OUT, now.date()):
            niederschlag_wahr.aktualisieren(OUT, CFG, jload("forecast_log.json", []), now.date())
            kalibrierbericht.schreiben(OUT, CFG, now.date())
    except Exception as e:  # noqa: BLE001
        log("Kalibrierungsbericht fehlgeschlagen:", e)

    hb = heartbeat(now, prev, t0, t0e, obs, metars, om, vis_d, d2, eu, status, dwd, sat, wcam, ens, om_stand)
    doc = {
        "quelle": "DWD ICON-D2 (opendata.dwd.de)", "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),  # UTC, Zeitpunkt des Schreibens: Karte (Stand/Alter) und Worker lesen es
        "lauf": iso(t0), "ruc_lauf": None if t0r is None else iso(t0r), "stand": iso(now), "eu_lauf": None if t0e is None else iso(t0e),
        "gitterpunkt": {"lat": CFG["platz"]["lat"], "lon": CFG["platz"]["lon"], "hoehe_m": CFG["platz"]["elev_m"], "zellen": 9},
        "basis_hinweis": "Basis = unterste Modellschicht mit Bedeckung >= 50 % (ft ueber Grund), 3x3-Punkte, Verteilung statt Einzelwert; 9999 = keine bis 8000 ft",
        "basis_guard_aktiv": any(h["basis_guard"] for h in hours_legacy), "metar_basis_ft": bew["deckel"]["basis_ft"],
        "modellfehler_24h": (verif or {}).get("24h"), "sicht_stunden": sicht_legacy, "sicht_info": {**vis_info, "obs_vis_km": bew["deckel"]["sicht_km"], "guard_aktiv": bool(bew["deckel"]["sicht_km"] is not None and bew["deckel"]["sicht_km"] < 5.0)},
        "stunden": hours_legacy,
        "bewertung": {"version": 2, "regel_version": ctx["regeln"], "erzeugt": iso(now),
                      "schwellen": {"platzrunde": CFG["platzrunde"], "plaetze_minima": plaetze.minima_je_platz(CFG, PLAETZE), "stufen": CFG["stufen"], "platz": CFG["platz"], "klassen": CFG["klassen"], "fenster": CFG["fenster"], "dichtehoehe": CFG["dichtehoehe"],
                                    "modi": CFG.get("modi"), "anzeige": CFG.get("anzeige"), "umkreis": CFG.get("umkreis"), "platzangaben": CFG.get("platzangaben"), "vorschau": CFG.get("vorschau"),
                                    "betrieb": {k: CFG["betrieb"][k] for k in ("alter_hinweis_min", "alter_warn_min", "alter_veraltet_min", "ha_info_min", "max_alter_om_heute_h")}},
                      "verifikation": {k: (verif or {}).get(k) for k in ("kennzahlen", "modellvergleich")}, "heartbeat": hb, **bew},
    }
    jsave("icond2.json", doc)
    # Weitere Plaetze erst NACH der EDNH-Datei: ein Fehler oder Zeitabbruch hier laesst EDNH unberuehrt
    try:
        orte = plaetze.run(CFG, PLAETZE, ctx, d2, eu, t0, t0e, OUT, legacy_fields, compact_hours, vis_cal, T_START, ruc=ruc, t0r=t0r)
        edja = ((orte.get("EDJA") or {}).get("bewertung") or {}).get("modi", {}).get("nvfr")
        if edja:                              # NVFR (EDJA) mit den Modelldaten von EDJA statt von EDNH
            doc["bewertung"].setdefault("modi", {})["nvfr"] = edja
        trend_log.save(OUT, verlauf)
        ctx["roh"].speichern(OUT)
        doc["umland"] = plaetze.umland(CFG, orte, now, places=PLAETZE)      # Modellwerte der METAR-Stationen (Vorschau ohne gueltiges TAF)
        quelle_dazu(hb, "Weitere Plätze", len(orte) >= len(PLAETZE))
        jsave("icond2.json", doc)
    except Exception as e:  # noqa: BLE001
        log("Weitere Plaetze fehlgeschlagen (EDNH unberuehrt):", repr(e))
        quelle_dazu(hb, "Weitere Plätze", False)
        jsave("icond2.json", doc)
    log("ok", iso(t0), "Stand", iso(now), "Stufe jetzt", bew["jetzt"]["level_name"], "Deckel", bew["deckel"], "Status", hb["status"])
    return exit_code(hb)


def log_felder(h):
    """Werte einer Stunde fuer das Prognose-Log (Wochenauswertung): Vorlauf, Boeen, Spanne, Niederschlag, Klassen."""
    w = ((h.get("e") or {}).get("w") or {}).get("m") or [None, None]
    spanne = None if w[0] is None or w[1] is None else round(w[1] - w[0], 1)
    out = {"lead_h": h.get("lead_h"), "boeen_kt": h.get("boeen_kt"), "spanne_kt": spanne, "basis_klasse": h.get("basis_klasse"),
           "sicht_klasse": h.get("sicht_klasse"), "niederschlag_pct": h.get("niederschlag_pct"), "niederschlag_mm": h.get("niederschlag_mm")}
    return {k: v for k, v in out.items() if v is not None}


def rote_stunden(stunden):
    """Zeiten der zuletzt rot bewerteten Stunden: ohne Wind/Niederschlag bleiben sie rot."""
    return {h["t"] for h in stunden or [] if h.get("level") == 2}


def compact_hours(hours):
    """Ausgabe verkleinern: Begruendungen als Texte, ab +24 h hoechstens 2, keine Quellenfelder je Stunde."""
    out = []
    for h in hours:
        c = {k: v for k, v in h.items() if k not in ("grund", "quelle_basis", "quelle_sicht")}
        g = [x["text"] for x in h.get("grund", [])]
        c["grund"] = g if h["lead_h"] <= 24 else g[:2] + [t for t in g[2:] if "Ensemble-Mitglieder" in t]
        out.append(c)
    return out


def legacy_fields(d2, eu, t0, t0e, bew, vis_d, base_samples):
    """Alte Felder 'stunden' (Basis) und 'sicht_stunden' (Sicht) fuer aeltere Karten-Versionen."""
    by = {h["t"]: h for h in bew["stunden"]}
    cl = im.cloud_cover(d2["model"], t0, "cl_low")
    ct = im.cloud_cover(d2["model"], t0, "cl_tot")
    hours = []
    keys = sorted(base_samples)
    for k in keys:
        cells = base_samples[k]
        vals = [v for v in cells if v is not None]
        q = int(sorted(vals)[len(vals) // 4]) if vals else None
        h = by.get(k)
        cap = h.get("deckel_basis_ft") if h else None
        fin = q if q is None or cap is None else min(q, cap)
        hours.append({"t": k, "basis_ft": fin if fin is not None else 9999, "basis_roh_ft": q, "basis_glatt_ft": q, "basis_guard": bool(cap is not None and q is not None and cap < q),
                      "basis_klasse": rt.base_klasse(fin, CFG) if fin is not None else None, "modell": "ICON-D2" if k in cl else "ICON-EU",
                      "ceil_ft": None if (fin is None or fin >= 9000) else fin, "cl_low": cl.get(k), "cl_tot": ct.get(k)})
    sicht = []
    for k in sorted(vis_d):
        d, mv, calkm, c, plt5 = vis_d[k]
        h = by.get(k)
        capv = h.get("deckel_sicht_km") if h else None
        fin = calkm if capv is None else min(calkm, capv)
        sicht.append({"t": k, "vis_km": round(fin, 1), "vis_klasse": rt.vis_klasse(fin, CFG), "vis_km_cal": calkm, "vis_cal_klasse": vis.CLASS_LAB[c], "p_lt5": round(plt5, 2),
                      "vis_guard": bool(capv is not None and capv < calkm), "model_vis_km": None if mv is None else round(mv, 2)})
    return hours, sicht


def folgestunden(stunden, now, cfg_v):
    """Stunden der naechsten Tage fuers Prognoselog: nur einzelne Ortszeit-Stunden, damit es klein bleibt."""
    zone = ZoneInfo("Europe/Berlin")
    heute, out = now.astimezone(zone).date(), []
    for h in stunden:
        t = parse_iso(h["t"]).astimezone(zone)
        if 1 <= (t.date() - heute).days <= cfg_v.get("log_folgetage", 2) and t.hour in cfg_v.get("log_folge_stunden_lokal", []) and h.get("level") != 3:
            out.append(h)
    return out


# ---------------------------------------------------------------- Betrieb: Heartbeat, Exit-Code
def quelle_dazu(hb, name, ok):
    """Quelle nachtraeglich in den Heartbeat eintragen; faellt sie aus, ist der Status mindestens 'degradiert'."""
    hb["quellen"].append({"name": name, "ok": ok})
    if not ok:
        hb["fehlend"] = hb.get("fehlend", []) + [name]
        if hb["status"] == "ok":
            hb["status"] = "degradiert"


def om_brauchbar(now, om, om_stand):
    """Fuer den Alarm: ein abgewiesener Open-Meteo-Abruf (z. B. HTTP 429) zaehlt erst, wenn auch der gespeicherte Stand aelter als
    betrieb.max_alter_om_alarm_h ist. Die Quelle selbst steht bis dahin nur als 'degradiert' im Status."""
    if not om:
        return False
    if om_stand is None:
        return True
    alter = now - datetime.fromisoformat(om_stand.replace("Z", "+00:00"))
    return alter <= timedelta(hours=CFG["betrieb"].get("max_alter_om_alarm_h", 2))


def heartbeat(now, prev, t0, t0e, obs, metars, om, vis_d, d2, eu, status, dwd=None, sat=None, wcam=None, ens=None, om_stand=None):
    fehler_prev = ((prev.get("bewertung") or {}).get("heartbeat") or {}).get("fehler_in_folge", {})
    quellen = [
        {"name": "ICON-D2", "ok": "icon-d2" not in net.FAILS, "alter_h": round((now - t0).total_seconds() / 3600, 1), "lauf": iso(t0)},
        {"name": "ICON-EU", "ok": "icon-eu" not in net.FAILS and t0e is not None, "alter_h": None if t0e is None else round((now - t0e).total_seconds() / 3600, 1)},
        {"name": "METAR", "ok": bool(obs), "anzahl": len(obs), "alter_min": max((o["age"] for o in obs), default=None)},
        {"name": "TAF", "ok": "taf" not in net.FAILS},
        {"name": "Open-Meteo", "ok": bool(om) and om_stand is None, **({"hinweis": f"Stand {om_stand}"} if om_stand else {})}, {"name": "Sichtkalibrierung", "ok": bool(vis_d)},
        {"name": "ECMWF-Ensemble", "ok": bool(ens)},
        {"name": "DWD-Stationen", "ok": bool(dwd), "anzahl": len(dwd or {}), "optional": True},
        {"name": "Satellit", "ok": bool(sat) and not sat.get("veraltet"), "alter_min": (sat or {}).get("alter_min"), "optional": True},
        {"name": "Webcam", "ok": bool(wcam) and "webcam" not in net.FAILS and not (wcam or {}).get("fehler"), "optional": True,
         "hinweis": (wcam or {}).get("hinweis")},
    ]
    kritisch = {"modell": quellen[0]["ok"] and quellen[0]["alter_h"] <= CFG["betrieb"]["max_alter_modell_h"], "metar": quellen[2]["ok"], "open-meteo": om_brauchbar(now, om, om_stand)}
    folge = {k: (0 if ok else fehler_prev.get(k, 0) + 1) for k, ok in kritisch.items()}
    bad = [k for k, v in kritisch.items() if not v]
    st = "ok" if not bad and all(q["ok"] for q in quellen if not q.get("optional")) else "kritisch" if any(folge[k] >= 2 for k in bad) else "degradiert"
    return {"status": st, "quellen": quellen, "ausgefallen": bad, "fehlend": [q["name"] for q in quellen if not q["ok"] and not q.get("optional")],
            "fehler_in_folge": folge, "fehlermeldungen": dict(net.FAILS), "hinweise": status,
            "warn_nach_min": CFG["betrieb"]["alter_warn_min"]}


def exit_code(hb):
    return 2 if hb["status"] == "kritisch" else 0


def write_failure(now, prev, reason):
    """Kein Modell: bisherige Datei bleibt erhalten, Heartbeat zeigt den Fehler (Exit 1)."""
    try:
        hb = {"status": "kritisch", "ausgefallen": ["modell"], "grund": reason, "zeit": iso(now)}
        prev = prev or {}
        prev.setdefault("bewertung", {})["heartbeat"] = hb
        jsave("icond2.json", prev)
    except Exception as e:  # noqa: BLE001
        log("Schreiben fehlgeschlagen:", e)
    return 1


if __name__ == "__main__":
    try:
        rc = main()
    except Exception as e:  # noqa: BLE001
        log("Fehler im Lauf:", repr(e))
        import traceback
        traceback.print_exc()
        rc = 1
    try:                      # ganz am Ende (frisch vor der Veroeffentlichung) und auch nach einem Modellausfall
        warnungen.run(CFG, PLAETZE, OUT)
    except Exception as e:  # noqa: BLE001
        log("Warnungen fehlgeschlagen:", repr(e))
    sys.exit(rc)
