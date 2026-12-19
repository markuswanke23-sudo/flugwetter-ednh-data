"""Sicht-Kalibrierung: Modellwerte (Open-Meteo) -> Wahrscheinlichkeiten fuer METAR-Sichtklassen (multinomiale logistische Regression)."""
import json
import time
from datetime import datetime, timedelta, timezone

import numpy as np

import net
import rating as rt
from fwutil import iso, parse_iso

CLASS_EDGES = [1.0, 2.0, 5.0, 8.0, 9.95]                 # km; Klassen: <1, 1-2, 2-5, 5-8, 8-10, >10 (>10 = gedeckelt/zensiert)
CLASS_LAB = ["<1", "1-2", "2-5", "5-8", "8-10", ">10"]
REP_DEF = [0.6, 1.5, 3.5, 6.5, 9.0, 10.0]
CAL_VARS = "temperature_2m,dew_point_2m,relative_humidity_2m,wind_speed_10m,cloud_cover_low,shortwave_radiation,visibility,temperature_850hPa"
CAL_FILE = "calibration.json"
NFEAT = 10


def vclass(km):
    return int(np.searchsorted(CLASS_EDGES, km, side="right"))


def feats(t2, td, rh, ws, cl, rad, hour, vis_km, t850=None):
    sp = min(max(t2 - td, 0.0), 8.0)
    a = 2 * np.pi * hour / 24.0
    inv = float(np.clip((t850 - t2) / 10.0, -1.0, 1.5)) if t850 is not None else 0.0
    return [sp, sp * sp / 8.0, rh / 100.0, min(ws, 40.0) / 10.0, cl / 100.0, min(rad, 800.0) / 400.0, float(np.sin(a)), float(np.cos(a)),
            float(np.log(min(max(vis_km, 0.1), 30.0))) / 3.0, inv]


def om_rows(j):
    """Open-Meteo-Antwort -> {zeitschluessel(YYYY-MM-DDTHH): (features, modellsicht_km)}"""
    h = j["hourly"]
    t850s = h.get("temperature_850hPa")
    out = {}
    for i, t in enumerate(h["time"]):
        v = [h[k][i] for k in ("temperature_2m", "dew_point_2m", "relative_humidity_2m", "wind_speed_10m", "cloud_cover_low", "shortwave_radiation")]
        if any(x is None for x in v) or h["visibility"][i] is None:
            continue
        vis = h["visibility"][i]
        t850 = t850s[i] if t850s and i < len(t850s) else None
        out[t[:13]] = (feats(*v, int(t[11:13]), vis / 1000.0, t850=t850), vis / 1000.0)
    return out


def fetch_training(cfg, now):
    end = now.replace(hour=0, minute=0, second=0, microsecond=0)
    days = cfg["kalibrierung"]["trainings_tage"]
    st = {s["icao"]: s for s in cfg["stationen"]["metar"] if s["icao"] in cfg["kalibrierung"]["stationen"]}
    obs = {}
    wins = [(end - timedelta(days=k), 24) for k in range(days)] + [(now, max(2, int((now - end).total_seconds() // 3600) + 2))]
    ids = ",".join(st)
    for we, hrs in wins:
        try:
            data = net.get_json(f"https://aviationweather.gov/api/data/metar?ids={ids}&format=json&hours={hrs}&date={we:%Y-%m-%dT%H:%M:%SZ}", 40, retries=2)
        except Exception as e:  # noqa: BLE001
            net.log("METAR-Fenster fehlgeschlagen:", we, e)
            continue
        for m in data or []:
            ic, ot, v = m.get("icaoId"), m.get("obsTime"), m.get("visib")
            if ic not in st or not ot or v is None or v == "":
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
    sd, ed = (end - timedelta(days=days)).strftime("%Y-%m-%d"), now.strftime("%Y-%m-%d")
    for ic, s in st.items():
        try:
            j = net.get_json(f"https://historical-forecast-api.open-meteo.com/v1/forecast?latitude={s['lat']}&longitude={s['lon']}&start_date={sd}&end_date={ed}&hourly={CAL_VARS}&timezone=UTC", 60, retries=2)
            om = om_rows(j)
        except Exception as e:  # noqa: BLE001
            net.log("Open-Meteo-Historie fehlgeschlagen:", ic, e)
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


def fit_softmax(X, y, K=6, l2=0.02, iters=1500, weights=None):
    w = np.ones(len(X), dtype=float) if weights is None else np.asarray(weights, dtype=float)
    w_sum = float(w.sum()) or 1.0
    mu = (X * w[:, None]).sum(axis=0) / w_sum
    sd = np.sqrt(((X - mu) ** 2 * w[:, None]).sum(axis=0) / w_sum)
    sd[sd < 1e-6] = 1.0
    Xs = np.hstack([np.ones((len(X), 1)), (X - mu) / sd])
    W = np.zeros((Xs.shape[1], K))
    Y = np.eye(K)[y]
    m, v = np.zeros_like(W), np.zeros_like(W)
    for t in range(1, iters + 1):
        g = (Xs * w[:, None]).T @ (softmax(Xs @ W) - Y) / w_sum + l2 * np.r_[np.zeros((1, K)), W[1:]]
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
    return int(np.argmax(np.cumsum(p) >= q))


def quality(rows, P, reps, model_cls, q):
    y = np.array([r["cls"] for r in rows])
    pc = np.array([pick_class(p, q) for p in P])
    km = np.array([r["km"] for r in rows])
    disp = lambda a: np.array([0 if x < 2 else 1 if x < 5 else 2 if x < 8 else 3 for x in a])  # noqa: E731
    ykm = np.array(reps)[pc]
    mk = np.array([r["model_km"] if r["model_km"] is not None else np.nan for r in rows])
    ok = ~np.isnan(mk)
    res = {"n": int(len(rows)), "treffer_kalibriert": round(float((pc == y).mean()), 3),
           "treffer_modell": round(float((model_cls[ok] == y[ok]).mean()), 3) if ok.any() else None,
           "treffer_anzeige_kalibriert": round(float((disp(ykm) == disp(km)).mean()), 3),
           "treffer_anzeige_modell": round(float((disp(mk[ok]) == disp(km[ok])).mean()), 3) if ok.any() else None, "fehler_je_klasse_km": {}}
    for c in range(6):
        sel = y == c
        if sel.any():
            res["fehler_je_klasse_km"][CLASS_LAB[c]] = {"n": int(sel.sum()), "kalibriert": round(float(np.mean(ykm[sel] - km[sel])), 2),
                                                        "modell": round(float(np.nanmean(np.minimum(mk[sel], 10) - km[sel])), 2) if (sel & ok).any() else None}
    return res


def fit_calibration(cfg, now, out_dir):
    rows = fetch_training(cfg, now)
    if len(rows) < 200:
        raise RuntimeError(f"zu wenig Trainingsdaten ({len(rows)})")
    q = cfg["kalibrierung"]["q_konservativ"]
    X = np.array([r["x"] for r in rows])
    y = np.array([r["cls"] for r in rows])
    gew = cfg["kalibrierung"].get("gewichte") or {}
    w = np.array([float(gew.get(r["ic"], 1.0)) for r in rows])
    day = np.array([(datetime.strptime(r["t"], "%Y-%m-%dT%H") - datetime(2026, 1, 1)).days for r in rows])
    reps = []
    for c in range(6):
        v = [r["km"] for r in rows if r["cls"] == c]
        reps.append(round(float(np.median(v)), 2) if len(v) >= 5 else REP_DEF[c])
    fold = (day // 2) % 7
    P = np.zeros((len(rows), 6))
    for f in range(7):
        te = fold == f
        if te.sum() == 0 or (~te).sum() < 100:
            continue
        P[te] = predict_p(fit_softmax(X[~te], y[~te], weights=w[~te]), X[te])
    mc = np.array([vclass(r["model_km"]) if r["model_km"] is not None else -1 for r in rows])
    cal = {"fit": iso(now), "nfeat": NFEAT, "klassen": CLASS_LAB, "rep_km": reps, "model": fit_softmax(X, y, weights=w), "qualitaet_cv14d": quality(rows, P, reps, mc, q),
           "hinweis": "multinomiale logistische Regression (numpy, stationsgewichtet); Ziel = METAR-Sichtklasse, Prediktoren: Taupunktabstand, rel. Feuchte, Wind, cloud_cover_low, Strahlung, Stunde, Modellsicht (Open-Meteo), Inversionsstaerke (T850-T2m)"}
    with open(f"{out_dir}/{CAL_FILE}", "w", encoding="utf-8") as f:
        json.dump(cal, f, ensure_ascii=False, separators=(",", ":"))
    return cal


def get_calibration(cfg, now, out_dir):
    try:
        with open(f"{out_dir}/{CAL_FILE}", encoding="utf-8") as f:
            cal = json.load(f)
    except Exception:  # noqa: BLE001
        cal = {}
    try:
        if not cal.get("fit") or cal.get("nfeat") != NFEAT or (now - parse_iso(cal["fit"])) > timedelta(hours=23):
            net.log("fitte Sicht-Kalibrierung ...")
            cal = fit_calibration(cfg, now, out_dir)
    except Exception as e:  # noqa: BLE001
        net.log("Kalibrierung fehlgeschlagen, nutze vorhandene:", e)
    return cal if cal.get("model") else None


def shift_down(P, frac):
    """pessimistische Korrektur: Anteil frac der Masse jeder Klasse (ausser der untersten) eine Klasse tiefer"""
    P = list(P)
    out = [0.0] * len(P)
    for i, p in enumerate(P):
        if i == 0:
            out[0] += p
        else:
            out[i] += p * (1 - frac)
            out[i - 1] += p * frac
    return out


def vis_dists(cfg, cal, om_hourly_cal):
    """{iso_stunde: (Dist, model_vis_km, calkm, klassenindex, p_lt5)}; om_hourly_cal = Open-Meteo-Antwort (CAL_VARS)."""
    om = om_rows(om_hourly_cal)
    keys = sorted(om)
    P = predict_p(cal["model"], [om[k][0] for k in keys])
    reps = cal["rep_km"]
    q = cfg["kalibrierung"]["q_konservativ"]
    out = {}
    for i, k in enumerate(keys):
        p = shift_down(P[i], cfg["kalibrierung"]["pessimismus"])
        mv = om[k][1]
        d = rt.Dist(CLASS_EDGES, p)
        c = pick_class(P[i], q)
        out[k[:13] + ":00Z"] = (d, mv, reps[c], c, float(P[i][:3].sum()))
    return out
