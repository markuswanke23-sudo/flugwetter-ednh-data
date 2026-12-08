#!/usr/bin/env python3
"""Liest ICON-D2-Punktwerte fuer EDNH (Bad Woerishofen) aus den DWD-Open-Data-GRIB2-Dateien
und schreibt sie als kleine JSON-Datei (icond2.json).

Quelle: https://opendata.dwd.de/weather/nwp/v1/m/icon-d2/p/<PARAMETER>/r/<LAUF>/s/PT<STUNDE>H00M.grib2
Es wird nichts geschaetzt: die Werte stehen so im DWD-Modell (CEILING = Wolkenuntergrenze, Hoehe ueber NN).

Aufruf:  python dwd_icond2.py [ausgabe.json]
Benoetigt: pip install ecmwflibs eccodes numpy
"""
import json
import sys
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import eccodes as ec
import numpy as np

LAT, LON = 48.01, 10.60           # Flugplatz Bad Woerishofen
BASE = "https://opendata.dwd.de/weather/nwp/v1/m/icon-d2/p/"
STEPS = range(0, 49)              # ICON-D2: 0..48 h (Laeufe 00/03/06/... UTC)
PARAMS = ["CEILING", "CLCL", "CLCM", "CLCH", "CLCT", "WW", "T_2M", "PS", "RELHUM_2M"]
# unterste Modellschicht (Level 65, ca. 10 m ueber Grund): Wolkenwasser/-eis, Regen, Schnee [kg/kg]
HYDRO = {"QC": "QC/lvt1/150/lv1/65", "QI": "QI/lvt1/150/lv1/65", "QR": "QR/lvt1/150/lv1/65", "QS": "QS/lvt1/150/lv1/65"}
NO_CEIL = 9000.0                  # m: darueber = keine Wolkenuntergrenze (Fehlwert 9999)
M2FT = 3.28084
UA = {"User-Agent": "flugwetter-ednh/1.0"}


def get(url, timeout=90):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def listing(url):
    html = get(url).decode("utf-8", "replace")
    out = []
    for part in html.split('href="')[1:]:
        out.append(part.split('"')[0])
    return out


def latest_run():
    """Neuester Lauf, bei dem der letzte CEILING-Schritt schon vorliegt."""
    runs = sorted(x for x in listing(BASE + "CEILING/r/") if x.startswith("20"))
    for run in reversed(runs):
        try:
            names = listing(f"{BASE}CEILING/r/{run}s/")
        except urllib.error.HTTPError:
            continue
        if "PT048H00M.grib2" in names:
            return run.rstrip("/")
    raise SystemExit("kein vollstaendiger ICON-D2-Lauf gefunden")


def grid_index():
    """Naechster ICON-D2-Gitterpunkt zu LAT/LON (CLAT/CLON liegen im Bogenmass vor)."""
    def one(p):
        run = sorted(x for x in listing(f"{BASE}{p}/r/") if x.startswith("20"))[-1]
        data = get(f"{BASE}{p}/r/{run}s/PT000H00M.grib2")
        g = ec.codes_new_from_message(data)
        v = ec.codes_get_values(g)
        ec.codes_release(g)
        return v
    la, lo = one("CLAT"), one("CLON")
    if np.abs(la).max() < 3:
        la, lo = np.degrees(la), np.degrees(lo)
    d = (la - LAT) ** 2 + ((lo - LON) * np.cos(np.radians(LAT))) ** 2
    i = int(d.argmin())
    return i, float(la[i]), float(lo[i])


def hsurf(run, i):
    g = ec.codes_new_from_message(get(f"{BASE}HSURF/r/{run}/s/PT000H00M.grib2"))
    v = float(ec.codes_get_values(g)[i])
    ec.codes_release(g)
    return v


def point(param, run, step, i):
    url = f"{BASE}{HYDRO.get(param, param)}/r/{run}/s/PT{step:03d}H00M.grib2"
    for _ in range(3):
        try:
            g = ec.codes_new_from_message(get(url))
            v = float(ec.codes_get_values(g)[i])
            ec.codes_release(g)
            return v
        except Exception:
            pass
    return None


def visibility(val, s):
    """Sicht aus den Hydrometeoren der untersten ICON-D2-Schicht (Kunkel 1984, Extinktion aus
    Wolkenwasser, Eis, Regen, Schnee; Sicht = 3,912 / Extinktion). Ohne Hydrometeore: null = >= 20 km."""
    t, ps = val.get(("T_2M", s)), val.get(("PS", s))
    q = {k: val.get((k, s)) for k in HYDRO}
    if t is None or ps is None or any(v is None for v in q.values()):
        return None
    rho = ps / (287.05 * t)                      # Luftdichte kg/m3
    g = {k: max(0.0, v) * rho * 1000.0 for k, v in q.items()}   # g/m3
    beta = (144.7 * g["QC"] ** 0.88 + 163.9 * g["QI"] + 2.24 * g["QR"] ** 0.75 + 10.4 * g["QS"] ** 0.78)
    if beta <= 0:
        return None
    v = 3.912 / beta
    return None if v >= 20 else round(v, 2)


def main():
    out_path = sys.argv[1] if len(sys.argv) > 1 else "icond2.json"
    run = latest_run()
    i, glat, glon = grid_index()
    hs = hsurf(run, i)
    run_iso = run.replace("%3A", ":")
    t0 = datetime.strptime(run_iso, "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc)

    jobs = [(p, s) for p in PARAMS + list(HYDRO) for s in STEPS]
    with ThreadPoolExecutor(max_workers=8) as ex:
        res = list(ex.map(lambda ps: point(ps[0], run, ps[1], i), jobs))
    val = {(p, s): v for (p, s), v in zip(jobs, res)}

    hours = []
    for s in STEPS:
        c = val[("CEILING", s)]
        row = {"t": (t0 + timedelta(hours=s)).strftime("%Y-%m-%dT%H:%MZ")}
        if c is None:
            row["ceil_ft"] = None
        elif c >= NO_CEIL:
            row["ceil_ft"] = None          # keine Wolkenuntergrenze (nichts >= 5/8)
        else:
            row["ceil_ft"] = max(0, int(round((c - hs) * M2FT / 100.0)) * 100)
        for k, p in (("cl_low", "CLCL"), ("cl_mid", "CLCM"), ("cl_high", "CLCH"), ("cl_tot", "CLCT")):
            v = val[(p, s)]
            row[k] = None if v is None else round(v)
        row["vis_km"] = visibility(val, s)
        w = val[("WW", s)]
        rh = val.get(("RELHUM_2M", s)); row["rh"] = None if rh is None else round(rh)
        row["ww"] = None if w is None else int(round(w))
        hours.append(row)

    doc = {
        "quelle": "DWD ICON-D2 (opendata.dwd.de)",
        "lauf": t0.strftime("%Y-%m-%dT%H:%MZ"),
        "gitterpunkt": {"lat": round(glat, 4), "lon": round(glon, 4), "hoehe_m": round(hs, 1)},
        "ceil_ft": "Wolkenuntergrenze (CEILING) in ft ueber Grund = (CEILING - Gelaendehoehe) umgerechnet, auf 100 ft gerundet; null = keine",
        "stunden": hours,
    }
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, separators=(",", ":"))
    print("ok", run_iso, out_path, len(hours), "Stunden")


if __name__ == "__main__":
    main()
