#!/usr/bin/env python3
"""ICON-D2-Punktwerte fuer EDNH (Bad Woerishofen) aus DWD Open Data -> icond2.json

Wolkenbasis (stabilisiert):
  1. je Gitterpunkt die unterste Modellschicht mit Bedeckung >= 50 % (CLC), Hoehe ueber Grund in ft
     (kein CEILING-Feld); keine solche Schicht bis ~8000 ft = 9999 ("keine")
  2. raeumlich: 3x3 Gitterpunkte um EDNH (die 9 naechsten), 25. Perzentil (konservativ)
  3. zeitlich: Median ueber +-1 h (Raender mit den vorhandenen Stunden)
  4. Persistenz-Waechter: solange die METAR-Basis der Nachbarplaetze (gewichteter Median) < 1000 ft ist, bleibt die
     Prognose <= 1000 ft, bis das geglaettete Modell 2 Stunden in Folge darueber liegt (basis_guard: true)
Verifikation: forecast_log.json (Prognose der naechsten 6 h, 14 Tage), verification.json (Modellfehler 24 h).
Fehler einzelner Abrufe brechen den Lauf nicht ab.

Aufruf: python dwd_icond2.py [ausgabeordner]      Benoetigt: pip install ecmwflibs eccodes numpy
"""
import json
import os
import statistics
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import eccodes as ec
import numpy as np

LAT, LON, ELEV = 48.01, 10.60, 619            # EDNH
BASE = "https://opendata.dwd.de/weather/nwp/v1/m/icon-d2/p/"
STEPS = list(range(0, 49))
LEVELS = list(range(65, 39, -1))               # Modellschichten 65 (unten) .. 40 (~8100 ft ueber Grund)
M2FT = 3.28084
NONE = 9999
GUARD_FT = 1000
UA = {"User-Agent": "flugwetter-ednh/1.0"}
# Nachbarplaetze: ICAO, Entfernung km, Hoehe m
STATIONS = [("EDJA", 27.8, 633), ("ETSL", 22.2, 553), ("EDMA", 46.3, 462), ("ETHL", 55.6, 538)]
OUT = sys.argv[1] if len(sys.argv) > 1 else "."


def log(*a):
    print(*a, flush=True)


def get(url, timeout=90):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def hrefs(url):
    return [p.split('"')[0] for p in get(url).decode("utf-8", "replace").split('href="')[1:]]


def jload(name, default):
    try:
        with open(os.path.join(OUT, name), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def jsave(name, obj):
    with open(os.path.join(OUT, name), "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))


def iso(t):
    return t.strftime("%Y-%m-%dT%H:%MZ")


# ---------------------------------------------------------------- Modell
def latest_run():
    p = BASE + "CLC/lvt1/150/lv1/65/r/"
    for run in reversed(sorted(x for x in hrefs(p) if x.startswith("20"))):
        try:
            if "PT048H00M.grib2" in hrefs(f"{p}{run}s/"):
                return run.rstrip("/")
        except Exception:
            continue
    raise RuntimeError("kein vollstaendiger ICON-D2-Lauf")


def field(path, idx):
    for _ in range(3):
        try:
            g = ec.codes_new_from_message(get(BASE + path))
            v = ec.codes_get_values(g)
            ec.codes_release(g)
            return v[idx]
        except Exception:
            time.sleep(1)
    return None


def nine_cells():
    def one(p):
        run = sorted(x for x in hrefs(f"{BASE}{p}/r/") if x.startswith("20"))[-1]
        g = ec.codes_new_from_message(get(f"{BASE}{p}/r/{run}s/PT000H00M.grib2"))
        v = ec.codes_get_values(g)
        ec.codes_release(g)
        return v
    la, lo = one("CLAT"), one("CLON")
    if np.abs(la).max() < 3:
        la, lo = np.degrees(la), np.degrees(lo)
    d = (la - LAT) ** 2 + ((lo - LON) * np.cos(np.radians(LAT))) ** 2
    return np.argsort(d)[:9]


def compute_model(run):
    cells = nine_cells()
    with ThreadPoolExecutor(max_workers=8) as ex:
        # Schichthoehen (Halbflaechen 66..LEVELS[-1]) an den 9 Punkten, zeitunabhaengig (Schritt 0)
        hl = list(range(66, LEVELS[-1] - 1, -1))
        hh = dict(zip(hl, ex.map(lambda l: field(f"HHL/lvt1/150/lv1/{l}/r/{run}/s/PT000H00M.grib2", cells), hl)))
        if any(v is None for v in hh.values()):
            raise RuntimeError("HHL unvollstaendig")
        jobs = [(l, s) for l in LEVELS for s in STEPS]
        res = list(ex.map(lambda ls: field(f"CLC/lvt1/150/lv1/{ls[0]}/r/{run}/s/PT{ls[1]:03d}H00M.grib2", cells), jobs))
        clc = dict(zip(jobs, res))
        extra = {}
        for p in ("CLCL", "CLCT"):
            vals = list(ex.map(lambda s: field(f"{p}/r/{run}/s/PT{s:03d}H00M.grib2", cells[:1]), STEPS))
            extra[p] = [None if v is None else float(v[0]) for v in vals]
    out = []
    for s in STEPS:
        base9 = []
        for c in range(9):
            b = NONE
            for l in LEVELS:                    # von unten nach oben
                v = clc[(l, s)]
                if v is None:
                    continue
                if v[c] >= 50.0:
                    b = max(0, int(round((hh[l + 1][c] - hh[66][c]) * M2FT / 100.0)) * 100)
                    break
            base9.append(b)
        out.append({"cells": base9, "cl_low": extra["CLCL"][s], "cl_tot": extra["CLCT"][s]})
    return out


def smooth(raw):
    sm = []
    for i in range(len(raw)):
        w = [x for x in raw[max(0, i - 1): i + 2] if x is not None]
        sm.append(statistics.median_low(w) if w else None)
    return sm


def klasse(ft):
    return "<500" if ft < 500 else "500-1000" if ft < 1000 else "1000-2000" if ft < 2000 else ">2000"


# ---------------------------------------------------------------- METAR (Nachbarplaetze)
def obs_now():
    """Aktuelle Beobachtung: Liste der Plaetze (<= 90 min alt) mit Sicht (km) und Basis (ft, 9999 = keine)."""
    try:
        ids = ",".join(s[0] for s in STATIONS)
        data = json.loads(get(f"https://aviationweather.gov/api/data/metar?ids={ids}&format=json", 30).decode())
    except Exception as e:
        log("METAR-Abruf fehlgeschlagen:", e)
        return []
    now = time.time()
    meta = {s[0]: s for s in STATIONS}
    res = []
    for m in data or []:
        ic = m.get("icaoId")
        if ic not in meta or not m.get("obsTime"):
            continue
        age = (now - m["obsTime"]) / 60
        if age > 90 or age < -10:
            continue
        v = m.get("visib")
        vis = None
        if v is not None and v != "":
            vis = 10.0 if isinstance(v, str) and "+" in v else min(10.0, float(v) * 1.609)
        lay = [c["base"] for c in (m.get("clouds") or []) if c.get("cover") in ("BKN", "OVC", "OVX", "VV") and c.get("base") is not None]
        res.append({"ic": ic, "km": meta[ic][1], "age": round(age), "vis": vis, "base": min(lay) if lay else NONE,
                    "t": datetime.fromtimestamp(m["obsTime"], timezone.utc)})
    return res


def wmedian(pairs):
    """gewichteter Median; pairs = [(wert, gewicht)]"""
    pairs = sorted(pairs)
    tot = sum(w for _, w in pairs)
    acc = 0
    for v, w in pairs:
        acc += w
        if acc >= tot / 2:
            return v
    return pairs[-1][0] if pairs else None


def agg_worst2(vals):
    """gewichtetes Mittel (1/d^2) der zwei schlechtesten Werte; vals = [(wert, km)]"""
    s = sorted(vals)[:2]
    w = [1 / (km * km) for _, km in s]
    return sum(v * x for (v, _), x in zip(s, w)) / sum(w) if s else None


# ---------------------------------------------------------------- Open-Meteo-Sicht (nur fuer das Verifikationslog)
def om_vis():
    try:
        u = ("https://api.open-meteo.com/v1/forecast?latitude=48.01&longitude=10.60&hourly=visibility&forecast_days=2&timezone=UTC")
        j = json.loads(get(u, 30).decode())
        return {t + "Z": (None if v is None else v / 1000.0) for t, v in zip(j["hourly"]["time"], j["hourly"]["visibility"])}
    except Exception as e:
        log("Open-Meteo-Sicht fehlgeschlagen:", e)
        return {}


def main():
    now = datetime.now(timezone.utc)
    prev = jload("icond2.json", {})
    cache = jload("model_cache.json", {})
    # ---- Modell (nur bei neuem Lauf neu rechnen)
    try:
        run = latest_run()
        if cache.get("run") != run:
            log("neuer Lauf", run, "- rechne Modell ...")
            model = compute_model(run)
            cache = {"run": run, "model": model}
            jsave("model_cache.json", cache)
        else:
            log("Lauf unveraendert", run)
    except Exception as e:
        log("Modellabruf fehlgeschlagen, nutze Cache:", e)
    if not cache.get("model"):
        log("kein Modell verfuegbar")
        return
    run_iso = cache["run"].replace("%3A", ":")
    t0 = datetime.strptime(run_iso, "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc)
    model = cache["model"]

    # ---- 2./3. raeumlich 25. Perzentil, zeitlich Median +-1 h
    raw = [int(np.percentile(m["cells"], 25, method="lower")) for m in model]
    sm = smooth(raw)

    # ---- 4. Persistenz-Waechter
    obs = obs_now()
    obs_base = wmedian([(o["base"], 1 / (o["km"] ** 2)) for o in obs]) if obs else None
    s_now = max(0, int((now - t0).total_seconds() // 3600))
    final, guard = list(sm), [False] * len(sm)
    guard_active = obs_base is not None and obs_base < GUARD_FT
    if guard_active:
        k = len(sm)
        for s in range(s_now, len(sm) - 1):
            if sm[s] > GUARD_FT and sm[s + 1] > GUARD_FT:
                k = s
                break
        for s in range(s_now, min(k, len(sm))):
            if sm[s] > GUARD_FT:
                final[s], guard[s] = GUARD_FT, True

    hours = []
    for s in STEPS:
        f = final[s]
        hours.append({
            "t": iso(t0 + timedelta(hours=s)),
            "basis_ft": f, "basis_roh_ft": raw[s], "basis_glatt_ft": sm[s], "basis_guard": guard[s],
            "basis_klasse": klasse(f),
            "ceil_ft": None if f >= 9000 else f,          # Alias fuer aeltere Kartenversionen
            "cl_low": None if model[s]["cl_low"] is None else round(model[s]["cl_low"]),
            "cl_tot": None if model[s]["cl_tot"] is None else round(model[s]["cl_tot"]),
        })

    # ---- 6. Verifikation: Log der naechsten 6 h, Vergleich aktueller METAR gegen frueher abgegebene Prognosen
    vis_fc = om_vis()
    flog = jload("forecast_log.json", [])
    try:
        verif = verify(obs, flog, now)
    except Exception as e:
        log("Verifikation fehlgeschlagen:", e)
        verif = jload("verification.json", {})
    try:
        entry = {"issued": iso(now), "run": iso(t0), "hours": []}
        for s in range(s_now, min(s_now + 6, len(hours))):
            tt = hours[s]["t"]
            v = vis_fc.get(tt)
            entry["hours"].append({"t": tt, "basis_ft": hours[s]["basis_ft"], "vis_km": None if v is None else round(v, 2)})
        flog.append(entry)
        cut = iso(now - timedelta(days=14))
        flog = [e for e in flog if e["issued"] >= cut]
        jsave("forecast_log.json", flog)
    except Exception as e:
        log("Log fehlgeschlagen:", e)

    doc = {
        "quelle": "DWD ICON-D2 (opendata.dwd.de)",
        "lauf": iso(t0),
        "stand": iso(now),
        "gitterpunkt": {"lat": LAT, "lon": LON, "hoehe_m": ELEV, "zellen": 9},
        "basis_hinweis": "Basis = unterste Modellschicht mit Bedeckung >= 50 % (ft ueber Grund), 3x3-Punkte 25. Perzentil, Median +-1 h; 9999 = keine bis 8000 ft",
        "basis_guard_aktiv": bool(guard_active),
        "metar_basis_ft": obs_base,
        "modellfehler_24h": (verif or {}).get("24h"),
        "stunden": hours,
    }
    jsave("icond2.json", doc)
    log("ok", iso(t0), "Stand", iso(now), "Waechter", guard_active, "METAR-Basis", obs_base)


def verify(obs, flog, now):
    """Fehler = Modell - Beobachtung (+ = Modell zu hoch / zu gut). Basis und Sicht, je Stunde ein Wert."""
    v = jload("verification.json", {})
    samples = v.get("samples", {})
    if obs:
        hk = max(o["t"] for o in obs).strftime("%Y-%m-%dT%H:00Z")
        ob_base = agg_worst2([(min(o["base"], 5000), o["km"]) for o in obs])
        ob_vis = agg_worst2([(o["vis"], o["km"]) for o in obs if o["vis"] is not None])
        fb, fv = [], []
        for e in flog:
            lead = (now - datetime.strptime(e["issued"], "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc)).total_seconds() / 3600
            if lead < 1:
                continue
            for h in e["hours"]:
                if h["t"] == hk:
                    if h.get("basis_ft") is not None:
                        fb.append(min(h["basis_ft"], 5000))
                    if h.get("vis_km") is not None:
                        fv.append(min(h["vis_km"], 10.0))
        s = {}
        if fb and ob_base is not None:
            s["basis_err"] = round(statistics.mean(fb) - ob_base)
        if fv and ob_vis is not None:
            s["sicht_err"] = round(statistics.mean(fv) - ob_vis, 2)
        if s:
            s["n_prog"] = len(fb) or len(fv)
            samples[hk] = s
    cut = (now - timedelta(days=7)).strftime("%Y-%m-%dT%H:00Z")
    samples = {k: x for k, x in samples.items() if k >= cut}
    c24 = (now - timedelta(hours=24)).strftime("%Y-%m-%dT%H:00Z")
    rec = [x for k, x in samples.items() if k >= c24]
    be = [x["basis_err"] for x in rec if "basis_err" in x]
    se = [x["sicht_err"] for x in rec if "sicht_err" in x]
    d24 = {
        "n_basis": len(be), "n_sicht": len(se),
        "basis_bias_ft": round(statistics.mean(be)) if be else None,
        "basis_mae_ft": round(statistics.mean(abs(x) for x in be)) if be else None,
        "sicht_bias_km": round(statistics.mean(se), 1) if se else None,
        "sicht_mae_km": round(statistics.mean(abs(x) for x in se), 1) if se else None,
    }
    out = {"stand": iso(now), "hinweis": "Fehler = Modell - Beobachtung (+ = Modell zu hoch bzw. zu optimistisch); Basis in ft (bei 5000 ft gekappt), Sicht in km (bei 10 km gekappt)",
           "24h": d24, "samples": samples}
    jsave("verification.json", out)
    return out


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # Lauf nie abbrechen
        log("Fehler im Lauf:", repr(e))
    sys.exit(0)
