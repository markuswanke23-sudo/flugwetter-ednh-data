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
BASE_EU = "https://opendata.dwd.de/weather/nwp/v1/m/icon-eu/p/"      # ab +48 h: ICON-EU (bis +120 h)
EU_LEVELS = list(range(74, 54, -1))                                  # Schichten 74 (unten) .. 55 (~8500 ft ueber Grund)
EU_STEPS = list(range(36, 79)) + list(range(81, 121, 3))             # stuendlich bis +78 h, danach 3-stuendlich
STEPS = list(range(0, 49))
LEVELS = list(range(65, 39, -1))               # Modellschichten 65 (unten) .. 40 (~8100 ft ueber Grund)
M2FT = 3.28084
NONE = 9999
GUARD_FT = 1000
UA = {"User-Agent": "flugwetter-ednh/1.0"}
# Nachbarplaetze: ICAO, Entfernung km, Hoehe m
STATIONS = [("EDJA", 27.8, 633), ("ETSL", 22.2, 553), ("EDMA", 46.3, 462), ("ETHL", 55.6, 538)]
OUT = sys.argv[1] if len(sys.argv) > 1 else "."


FAILS = []     # kritische Fehler -> Exit-Code != 0 (GitHub meldet den Lauf als fehlgeschlagen)


def log(*a):
    print(*a, flush=True)


def fail(msg):
    FAILS.append(msg)
    log("FEHLER:", msg)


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


def field(path, idx, base=None):
    for _ in range(3):
        try:
            g = ec.codes_new_from_message(get((base or BASE) + path))
            v = ec.codes_get_values(g)
            ec.codes_release(g)
            return v[idx]
        except Exception:
            time.sleep(1)
    return None


def nine_cells(base=None):
    base = base or BASE
    def one(p):
        run = sorted(x for x in hrefs(f"{base}{p}/r/") if x.startswith("20"))[-1]
        g = ec.codes_new_from_message(get(f"{base}{p}/r/{run}s/PT000H00M.grib2"))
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


def latest_run_eu():
    p = BASE_EU + "CLC/lvt1/150/lv1/74/r/"
    for run in reversed(sorted(x for x in hrefs(p) if x.startswith("20"))):
        try:
            if "PT120H00M.grib2" in hrefs(f"{p}{run}s/"):       # nur Laeufe 00/06/12/18 reichen bis +120 h
                return run.rstrip("/")
        except Exception:
            continue
    raise RuntimeError("kein vollstaendiger ICON-EU-Lauf")


def compute_model_eu(run):
    cells = nine_cells(BASE_EU)
    with ThreadPoolExecutor(max_workers=8) as ex:
        hl = list(range(75, EU_LEVELS[-1] - 1, -1))
        hh = dict(zip(hl, ex.map(lambda l: field(f"HHL/lvt1/150/lv1/{l}/r/{run}/s/PT000H00M.grib2", cells, BASE_EU), hl)))
        if any(v is None for v in hh.values()):
            raise RuntimeError("HHL (EU) unvollstaendig")
        jobs = [(l, s) for l in EU_LEVELS for s in EU_STEPS]
        clc = dict(zip(jobs, ex.map(lambda ls: field(f"CLC/lvt1/150/lv1/{ls[0]}/r/{run}/s/PT{ls[1]:03d}H00M.grib2", cells, BASE_EU), jobs)))
        extra = {}
        for p in ("CLCL", "CLCT"):
            vals = list(ex.map(lambda s: field(f"{p}/r/{run}/s/PT{s:03d}H00M.grib2", cells[:1], BASE_EU), EU_STEPS))
            extra[p] = [None if v is None else float(v[0]) for v in vals]
    out = []
    for k, s in enumerate(EU_STEPS):
        base9 = []
        for c in range(9):
            b = NONE
            for l in EU_LEVELS:
                v = clc[(l, s)]
                if v is not None and v[c] >= 50.0:
                    b = max(0, int(round((hh[l + 1][c] - hh[75][c]) * M2FT / 100.0)) * 100)
                    break
            base9.append(b)
        out.append({"s": s, "cells": base9, "cl_low": extra["CLCL"][k], "cl_tot": extra["CLCT"][k]})
    return out


def eu_hours(d2_end):
    """Stunden nach dem Ende von ICON-D2: Basis aus ICON-EU (gleiches Verfahren: 3x3, 25. Perzentil, Median ueber die Nachbar-Zeitschritte)."""
    cache = jload("model_cache_eu.json", {})
    try:
        run = latest_run_eu()
        if cache.get("run") != run:
            log("neuer ICON-EU-Lauf", run, "- rechne ...")
            cache = {"run": run, "model": compute_model_eu(run)}
            jsave("model_cache_eu.json", cache)
    except Exception as e:
        log("ICON-EU fehlgeschlagen, nutze Cache:", e)
    if not cache.get("model"):
        return [], None
    t0e = datetime.strptime(cache["run"].replace("%3A", ":"), "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc)
    m = cache["model"]
    raw = [int(np.percentile(x["cells"], 25, method="lower")) for x in m]
    sm = smooth(raw)
    steps = [x["s"] for x in m]
    out = []
    T = d2_end + timedelta(hours=1)
    while T <= t0e + timedelta(hours=steps[-1]):
        h = (T - t0e).total_seconds() / 3600
        k = min(range(len(steps)), key=lambda i: (abs(steps[i] - h), steps[i]))
        if abs(steps[k] - h) <= 1.5:
            f = sm[k]
            out.append({"t": iso(T), "basis_ft": f, "basis_roh_ft": raw[k], "basis_glatt_ft": f, "basis_guard": False,
                        "basis_klasse": klasse(f), "ceil_ft": None if f >= 8500 else f, "modell": "ICON-EU",
                        "cl_low": None if m[k]["cl_low"] is None else round(m[k]["cl_low"]),
                        "cl_tot": None if m[k]["cl_tot"] is None else round(m[k]["cl_tot"])})
        T += timedelta(hours=1)
    return out, iso(t0e)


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


# ---------------------------------------------------------------- Sicht: Kalibrierung (Modellwerte -> METAR-Sichtklasse)
CLASS_EDGES = [1.0, 2.0, 5.0, 8.0, 9.95]                 # km; Klassen: <1, 1-2, 2-5, 5-8, 8-10, >10 (>10 = gedeckelt/zensiert)
CLASS_LAB = ["<1", "1-2", "2-5", "5-8", "8-10", ">10"]
REP_DEF = [0.6, 1.5, 3.5, 6.5, 9.0, 10.0]                # Vertreterwert je Klasse (km), ersetzt durch den Median aus den Trainingsdaten
STN_XY = {"EDJA": (47.989, 10.239), "ETSL": (48.186, 10.861), "EDMA": (48.425, 10.932), "ETHL": (48.220, 9.910)}
OM_VARS = "temperature_2m,dew_point_2m,relative_humidity_2m,wind_speed_10m,cloud_cover_low,shortwave_radiation,visibility"
CAL_FILE = "calibration.json"
NFEAT = 9
TRAIN_DAYS = 14


def vclass(km):
    return int(np.searchsorted(CLASS_EDGES, km, side="right"))


def dclass(km):
    """Anzeigeklassen ab +3 h"""
    return "<2" if km < 2 else "2-5" if km < 5 else "5-8" if km < 8 else ">8"


def feats(t2, td, rh, ws, cl, rad, hour, vis_km):
    sp = min(max(t2 - td, 0.0), 8.0)
    a = 2 * np.pi * hour / 24.0
    return [sp, sp * sp / 8.0, rh / 100.0, min(ws, 40.0) / 10.0, cl / 100.0, min(rad, 800.0) / 400.0, float(np.sin(a)), float(np.cos(a)), float(np.log(min(max(vis_km, 0.1), 30.0))) / 3.0]


def om_rows(j):
    """Open-Meteo-Antwort -> {zeitschluessel: (features, modellsicht_km)}"""
    h = j["hourly"]
    out = {}
    for i, t in enumerate(h["time"]):
        v = [h[k][i] for k in ("temperature_2m", "dew_point_2m", "relative_humidity_2m", "wind_speed_10m", "cloud_cover_low", "shortwave_radiation")]
        if any(x is None for x in v):
            continue
        vis = h["visibility"][i]
        if vis is None:
            continue
        out[t[:13]] = (feats(*v, int(t[11:13]), vis / 1000.0), vis / 1000.0)
    return out


def fetch_training(now):
    """METAR der letzten 14 Tage (je Station/Stunde der Bericht nahe der vollen Stunde) + zugehoerige Modellwerte"""
    end = now.replace(hour=0, minute=0, second=0, microsecond=0)
    obs = {}
    wins = [(end - timedelta(days=k), 24) for k in range(TRAIN_DAYS)] + [(now, max(2, int((now - end).total_seconds() // 3600) + 2))]
    ids = ",".join(STN_XY)
    for we, hrs in wins:
        try:
            data = json.loads(get(f"https://aviationweather.gov/api/data/metar?ids={ids}&format=json&hours={hrs}&date={we:%Y-%m-%dT%H:%M:%SZ}", 40).decode())
        except Exception as e:
            log("METAR-Fenster fehlgeschlagen:", we, e)
            continue
        for m in data or []:
            ic, ot, v = m.get("icaoId"), m.get("obsTime"), m.get("visib")
            if ic not in STN_XY or not ot or v is None or v == "":
                continue
            cens = isinstance(v, str) and "+" in v
            km = 10.0 if cens else float(v) * 1.609
            tt = datetime.fromtimestamp(ot + 600, timezone.utc)
            hk = tt.strftime("%Y-%m-%dT%H")
            dist = abs(ot - (tt.replace(minute=0, second=0).timestamp()))
            if (ic, hk) not in obs or dist < obs[(ic, hk)][2]:
                obs[(ic, hk)] = (min(km, 10.0), cens or km >= 9.95, dist)
        time.sleep(0.4)
    rows = []
    sd, ed = (end - timedelta(days=TRAIN_DAYS)).strftime("%Y-%m-%d"), now.strftime("%Y-%m-%d")
    for ic, (la, lo) in STN_XY.items():
        try:
            j = json.loads(get(f"https://historical-forecast-api.open-meteo.com/v1/forecast?latitude={la}&longitude={lo}&start_date={sd}&end_date={ed}&hourly={OM_VARS}&timezone=UTC", 60).decode())
            om = om_rows(j)
        except Exception as e:
            log("Open-Meteo-Historie fehlgeschlagen:", ic, e)
            continue
        for (i2, hk), (km, cens, _) in obs.items():
            if i2 == ic and hk in om:
                x, mv = om[hk]
                rows.append({"ic": ic, "t": hk, "x": x, "km": km, "cls": vclass(km), "model_km": mv})
    return rows


def softmax(z):
    z = z - z.max(axis=1, keepdims=True)
    e = np.exp(z)
    return e / e.sum(axis=1, keepdims=True)


def fit_softmax(X, y, K=6, l2=0.02, iters=1500):
    mu, sd = X.mean(axis=0), X.std(axis=0)
    sd[sd < 1e-6] = 1.0
    Xs = np.hstack([np.ones((len(X), 1)), (X - mu) / sd])
    W = np.zeros((Xs.shape[1], K))
    Y = np.eye(K)[y]
    m, v = np.zeros_like(W), np.zeros_like(W)
    for t in range(1, iters + 1):
        g = Xs.T @ (softmax(Xs @ W) - Y) / len(Xs) + l2 * np.r_[np.zeros((1, K)), W[1:]] 
        m = 0.9 * m + 0.1 * g
        v = 0.999 * v + 0.001 * g * g
        W -= 0.05 * (m / (1 - 0.9 ** t)) / (np.sqrt(v / (1 - 0.999 ** t)) + 1e-8)
    return {"mu": mu.tolist(), "sd": sd.tolist(), "W": W.tolist()}


def predict_p(model, X):
    mu, sd, W = np.array(model["mu"]), np.array(model["sd"]), np.array(model["W"])
    Xs = np.hstack([np.ones((len(X), 1)), (np.array(X) - mu) / sd])
    return softmax(Xs @ W)


def pick_class(p, q=0.4):
    """konservativ: unterste Klasse, bei der die kumulierte Wahrscheinlichkeit >= q ist"""
    c = np.cumsum(p)
    return int(np.argmax(c >= q))


def quality(rows, P, reps, model_cls):
    y = np.array([r["cls"] for r in rows])
    pc = np.array([pick_class(p) for p in P])
    km = np.array([r["km"] for r in rows])
    disp = lambda a: np.array([0 if x < 2 else 1 if x < 5 else 2 if x < 8 else 3 for x in a])
    ykm = np.array(reps)[pc]
    mk = np.array([r["model_km"] if r["model_km"] is not None else np.nan for r in rows])
    ok = ~np.isnan(mk)
    res = {
        "n": int(len(rows)),
        "treffer_kalibriert": round(float((pc == y).mean()), 3),
        "treffer_modell": round(float((model_cls[ok] == y[ok]).mean()), 3) if ok.any() else None,
        "treffer_anzeige_kalibriert": round(float((disp(ykm) == disp(km)).mean()), 3),
        "treffer_anzeige_modell": round(float((disp(mk[ok]) == disp(km[ok])).mean()), 3) if ok.any() else None,
        "fehler_je_klasse_km": {},
    }
    for c in range(6):
        sel = y == c
        if sel.any():
            res["fehler_je_klasse_km"][CLASS_LAB[c]] = {"n": int(sel.sum()), "kalibriert": round(float(np.mean(ykm[sel] - km[sel])), 2),
                                                        "modell": round(float(np.nanmean(np.minimum(mk[sel], 10) - km[sel])), 2) if (sel & ok).any() else None}
    return res


def fit_calibration(now):
    rows = fetch_training(now)
    if len(rows) < 200:
        raise RuntimeError(f"zu wenig Trainingsdaten ({len(rows)})")
    X = np.array([r["x"] for r in rows])
    y = np.array([r["cls"] for r in rows])
    day = np.array([(datetime.strptime(r["t"], "%Y-%m-%dT%H") - datetime(2026, 1, 1)).days for r in rows])
    reps = []
    for c in range(6):
        v = [r["km"] for r in rows if r["cls"] == c]
        reps.append(round(float(np.median(v)), 2) if len(v) >= 5 else REP_DEF[c])
    # Rueckblick: blockweise Kreuzvalidierung (je 2 Tage am Stueck), Vorhersage nur aus Daten ausserhalb des Blocks
    fold = (day // 2) % 7
    P = np.zeros((len(rows), 6))
    for f in range(7):
        te = fold == f
        if te.sum() == 0 or (~te).sum() < 100:
            continue
        P[te] = predict_p(fit_softmax(X[~te], y[~te]), X[te])
    mc = np.array([vclass(r["model_km"]) if r["model_km"] is not None else -1 for r in rows])
    q = quality(rows, P, reps, mc)
    model = fit_softmax(X, y)
    cal = {"fit": iso(now), "nfeat": NFEAT, "klassen": CLASS_LAB, "rep_km": reps, "model": model, "qualitaet_cv14d": q,
           "hinweis": "multinomiale logistische Regression (numpy); Ziel = METAR-Sichtklasse, Prediktoren: Taupunktabstand, rel. Feuchte, Wind, cloud_cover_low, Strahlung, Stunde, Modellsicht (Open-Meteo)"}
    jsave(CAL_FILE, cal)
    cal["_rows"] = rows   # nur im Speicher (fuer Auswertung), nicht gespeichert
    cal["_P"] = P
    return cal


def get_calibration(now):
    cal = jload(CAL_FILE, {})
    try:
        if not cal.get("fit") or cal.get("nfeat") != NFEAT or (now - datetime.strptime(cal["fit"], "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc)) > timedelta(hours=23):
            log("fitte Sicht-Kalibrierung ...")
            cal = fit_calibration(now)
    except Exception as e:
        log("Kalibrierung fehlgeschlagen, nutze vorhandene:", e)
    return cal if cal.get("model") else None


def build_sicht(cal, obs, now):
    j = json.loads(get(f"https://api.open-meteo.com/v1/forecast?latitude={LAT}&longitude={LON}&hourly={OM_VARS}&forecast_days=5&timezone=UTC", 40).decode())
    om = om_rows(j)
    keys = sorted(om)
    P = predict_p(cal["model"], [om[k][0] for k in keys])
    reps = cal["rep_km"]
    cls = [pick_class(p) for p in P]
    calkm = [reps[c] for c in cls]
    obs_vis = agg_worst2([(o["vis"], o["km"]) for o in obs if o["vis"] is not None]) if obs else None
    nk = now.strftime("%Y-%m-%dT%H")
    i0 = keys.index(nk) if nk in keys else 0
    fin = list(calkm)
    guard = [False] * len(keys)
    if obs_vis is not None:
        for i in range(i0, len(keys)):
            w = max(0.0, 1 - (i - i0) / 6.0)       # Abklingen ueber 6 h
            fin[i] = w * obs_vis + (1 - w) * calkm[i]
        if obs_vis < 5.0:                          # Waechter: erst anheben, wenn kalibriert >= 5 km in 2 Stunden in Folge
            k = len(keys)
            for i in range(i0, len(keys) - 1):
                if calkm[i] >= 5.0 and calkm[i + 1] >= 5.0:
                    k = i
                    break
            for i in range(i0, k):
                if fin[i] > 4.9:
                    fin[i], guard[i] = 4.9, True
    out = []
    for i, k in enumerate(keys):
        out.append({"t": k + ":00Z", "vis_km": round(fin[i], 1), "vis_klasse": dclass(fin[i]), "vis_km_cal": calkm[i],
                    "vis_cal_klasse": CLASS_LAB[cls[i]], "p_lt5": round(float(P[i][:3].sum()), 2), "vis_guard": guard[i],
                    "model_vis_km": None if om[k][1] is None else round(om[k][1], 2)})
    info = {"obs_vis_km": None if obs_vis is None else round(obs_vis, 2), "guard_aktiv": bool(obs_vis is not None and obs_vis < 5.0),
            "kalibrierung": cal.get("fit"), "qualitaet": cal.get("qualitaet_cv14d")}
    return out, info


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
        fail(f"Modellabruf fehlgeschlagen, nutze Cache: {e!r}")
    if not cache.get("model"):
        fail("kein Modell verfuegbar")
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
            "basis_klasse": klasse(f), "modell": "ICON-D2",
            "ceil_ft": None if f >= 9000 else f,          # Alias fuer aeltere Kartenversionen
            "cl_low": None if model[s]["cl_low"] is None else round(model[s]["cl_low"]),
            "cl_tot": None if model[s]["cl_tot"] is None else round(model[s]["cl_tot"]),
        })

    eu_lauf = None
    try:
        eh, eu_lauf = eu_hours(t0 + timedelta(hours=STEPS[-1]))
        hours.extend(eh)
    except Exception as e:
        fail(f"ICON-EU-Teil fehlgeschlagen: {e!r}")

    # ---- 6. Verifikation: Log der naechsten 6 h, Vergleich aktueller METAR gegen frueher abgegebene Prognosen
    vis_fc = om_vis()
    sicht, sicht_info = None, {}
    try:
        cal = get_calibration(now)
        if cal:
            sicht, sicht_info = build_sicht(cal, obs, now)
    except Exception as e:
        log("Sichtprognose fehlgeschlagen (Fallback auf bisherige Logik):", e)
    if sicht:
        vis_fc = {x["t"]: x["vis_km"] for x in sicht}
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

    gen = datetime.now(timezone.utc)      # Zeitpunkt des Schreibens (nach dem Modelllauf-Rechnen)
    doc = {
        "quelle": "DWD ICON-D2 (opendata.dwd.de)",
        "generated_at": gen.strftime("%Y-%m-%dT%H:%M:%SZ"),   # UTC, von der Karte fuer "Stand/Alter" genutzt
        "lauf": iso(t0),
        "stand": iso(now),
        "eu_lauf": eu_lauf,
        "gitterpunkt": {"lat": LAT, "lon": LON, "hoehe_m": ELEV, "zellen": 9},
        "basis_hinweis": "Basis = unterste Modellschicht mit Bedeckung >= 50 % (ft ueber Grund), 3x3-Punkte 25. Perzentil, Median +-1 h; 9999 = keine bis 8000 ft",
        "basis_guard_aktiv": bool(guard_active),
        "metar_basis_ft": obs_base,
        "modellfehler_24h": (verif or {}).get("24h"),
        "sicht_stunden": sicht,
        "sicht_info": sicht_info,
        "stunden": hours,
    }
    jsave("icond2.json", doc)
    log("ok", iso(t0), "Stand", doc["generated_at"], "Waechter", guard_active, "METAR-Basis", obs_base)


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
        "sicht_median_km": round(statistics.median(se), 1) if se else None,
        "sicht_mae_km": round(statistics.mean(abs(x) for x in se), 1) if se else None,
    }
    out = {"stand": iso(now), "hinweis": "Fehler = Modell - Beobachtung (+ = Modell zu hoch bzw. zu optimistisch); Basis in ft (bei 5000 ft gekappt), Sicht in km (bei 10 km gekappt)",
           "24h": d24, "samples": samples}
    jsave("verification.json", out)
    return out


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        fail(f"unbehandelter Fehler im Lauf: {e!r}")
    # Die JSON-Dateien werden trotzdem geschrieben (soweit moeglich); der Workflow committet sie und
    # meldet den Lauf danach ueber den Exit-Code als fehlgeschlagen.
    if FAILS:
        for m in FAILS:
            print(f"::error::{m}", flush=True)
        sys.exit(1)
    sys.exit(0)
