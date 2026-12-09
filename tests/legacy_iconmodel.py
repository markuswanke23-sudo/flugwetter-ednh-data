"""EINGEFROREN: Modellabruf wie vor Block D (Referenz fuer tests/test_iconmodel_equiv.py - nicht aendern, nicht produktiv verwenden).

ICON-D2 / ICON-EU: Wolkenbasis (unterste Modellschicht mit Bedeckung >= 50 %) an den 9 Gitterpunkten um EDNH.

Fehlende Felder werden NICHT uebersprungen (das waere optimistisch): Fehlt eine Schicht unterhalb der gefundenen Basis,
ist der Wert fuer diesen Punkt/Zeitschritt 'unbekannt' (None). Unvollstaendige Modelle werden nicht gecacht.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import eccodes as ec
import numpy as np

import net
from fwconfig import M2FT, NONE_FT
from fwutil import floor_hour, iso

BASE = "https://opendata.dwd.de/weather/nwp/v1/m/icon-d2/p/"
BASE_EU = "https://opendata.dwd.de/weather/nwp/v1/m/icon-eu/p/"
EU_LEVELS = list(range(74, 54, -1))                                  # Schichten 74 (unten) .. 55 (~8500 ft ueber Grund)
EU_STEPS = list(range(36, 79)) + list(range(81, 121, 3))             # stuendlich bis +78 h, danach 3-stuendlich
STEPS = list(range(0, 49))
LEVELS = list(range(65, 39, -1))                                     # Schichten 65 (unten) .. 40 (~8100 ft ueber Grund)
LAT, LON = 48.01, 10.60


def configure(cfg):
    global LAT, LON
    LAT, LON = cfg["platz"]["lat"], cfg["platz"]["lon"]


def get(url, timeout=90):
    return net.get(url, timeout, retries=3)


def hrefs(url):
    return [p.split('"')[0] for p in get(url).decode("utf-8", "replace").split('href="')[1:]]


def latest_run():
    p = BASE + "CLC/lvt1/150/lv1/65/r/"
    for run in reversed(sorted(x for x in hrefs(p) if x.startswith("20"))):
        try:
            if "PT048H00M.grib2" in hrefs(f"{p}{run}s/"):
                return run.rstrip("/")
        except Exception:  # noqa: BLE001
            continue
    raise RuntimeError("kein vollstaendiger ICON-D2-Lauf")


def field(path, idx, base=None):
    """GRIB-Feld holen (3 Versuche), Werte an den Indizes idx. None bei Fehlschlag."""
    try:
        g = ec.codes_new_from_message(net.get((base or BASE) + path, 90, retries=3))
        v = ec.codes_get_values(g)
        ec.codes_release(g)
        return v[idx]
    except Exception:  # noqa: BLE001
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


RING_KM = 10.0
RING_NAMES = ("N", "O", "S", "W")


def grid_cells(base=None):
    """(9 Kernpunkte um EDNH, 4 Ringpunkte N/O/S/W in ~10 km). Der Ring kostet keinen zusaetzlichen Download (gleiche GRIB-Dateien)."""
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
    kx = np.cos(np.radians(LAT))

    def nearest(lat, lon):
        return int(np.argmin((la - lat) ** 2 + ((lo - lon) * kx) ** 2))

    core = np.argsort((la - LAT) ** 2 + ((lo - LON) * kx) ** 2)[:9]
    dlat, dlon = RING_KM / 111.2, RING_KM / (111.2 * kx)
    ring = [nearest(LAT + dlat, LON), nearest(LAT, LON + dlon), nearest(LAT - dlat, LON), nearest(LAT, LON - dlon)]
    return core, np.array(ring)


def _scan(levels, step, clc, hh, hh_ground, c):
    """Basis (ft AGL) am Punkt c; NONE_FT = keine Schicht >= 50 %; None = unbekannt (Schicht fehlt unterhalb der Basis)."""
    for l in levels:                        # von unten nach oben
        v = clc[(l, step)]
        if v is None:
            return None
        if v[c] >= 50.0:
            return max(0, int(round((hh[l + 1][c] - hh_ground[c]) * M2FT / 100.0)) * 100)
    return NONE_FT


def compute_model(run):
    core, ring = grid_cells()
    cells = np.concatenate([core, ring])
    with ThreadPoolExecutor(max_workers=8) as ex:
        hl = list(range(66, LEVELS[-1] - 1, -1))
        hh = dict(zip(hl, ex.map(lambda l: field(f"HHL/lvt1/150/lv1/{l}/r/{run}/s/PT000H00M.grib2", cells), hl)))
        if any(v is None for v in hh.values()):
            raise RuntimeError("HHL unvollstaendig")
        jobs = [(l, s) for l in LEVELS for s in STEPS]
        clc = dict(zip(jobs, ex.map(lambda ls: field(f"CLC/lvt1/150/lv1/{ls[0]}/r/{run}/s/PT{ls[1]:03d}H00M.grib2", cells), jobs)))
        extra = {}
        for p in ("CLCL", "CLCT"):
            vals = list(ex.map(lambda s: field(f"{p}/r/{run}/s/PT{s:03d}H00M.grib2", cells[:1]), STEPS))
            extra[p] = [None if v is None else float(v[0]) for v in vals]
    out = []
    for s in STEPS:
        sc = [_scan(LEVELS, s, clc, hh, hh[66], c) for c in range(13)]
        out.append({"cells": sc[:9], "ring": sc[9:], "cl_low": extra["CLCL"][s], "cl_tot": extra["CLCT"][s]})
    return out


def latest_run_eu():
    p = BASE_EU + "CLC/lvt1/150/lv1/74/r/"
    for run in reversed(sorted(x for x in hrefs(p) if x.startswith("20"))):
        try:
            if "PT120H00M.grib2" in hrefs(f"{p}{run}s/"):       # nur Laeufe 00/06/12/18 reichen bis +120 h
                return run.rstrip("/")
        except Exception:  # noqa: BLE001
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
    return [{"s": s, "cells": [_scan(EU_LEVELS, s, clc, hh, hh[75], c) for c in range(9)], "cl_low": extra["CLCL"][k], "cl_tot": extra["CLCT"][k]}
            for k, s in enumerate(EU_STEPS)]


def is_complete(model):
    return all(v is not None for m in model for v in m["cells"]) and all(m["cl_low"] is not None for m in model)


# ------------------------------------------------------------------ Stichproben fuer die Bewertung
def samples_d2(model, t0):
    """{iso_stunde: [Stichprobe ft AGL | None]}: 9 Punkte; dazu je Nachbarstunde min(Nachbar, Stunde) -> glaettet nur nach UNTEN
    (eine kurze tiefe Phase bleibt erhalten, ein kurzer Ausreisser nach oben wird nicht uebernommen)."""
    out = {}
    for s, m in enumerate(model):
        sm = []
        for c in range(9):
            v = m["cells"][c]
            if v is None:
                sm.append(None)
                continue
            sm.append(v)
            for nb in (s - 1, s + 1):
                if 0 <= nb < len(model) and model[nb]["cells"][c] is not None:
                    sm.append(min(model[nb]["cells"][c], v))
        out[iso(t0 + timedelta(hours=s))] = sm
    return out


def ring_d2(model, t0):
    """{iso_stunde: [N, O, S, W] ft AGL (NONE_FT = keine Wolke, None = unbekannt)}; Glaettung nur nach UNTEN (min mit Nachbarstunden)."""
    out = {}
    for s, m in enumerate(model):
        r = m.get("ring")
        if not r:
            continue
        row = []
        for c in range(4):
            v = r[c]
            if v is None:
                row.append(None)
                continue
            for nb in (s - 1, s + 1):
                w = (model[nb].get("ring") or [None] * 4)[c] if 0 <= nb < len(model) else None
                if w is not None:
                    v = min(v, w)
            row.append(v)
        out[iso(t0 + timedelta(hours=s))] = row
    return out


def samples_eu(model, t0e, first):
    """Stunden ab 'first' (UTC) aus ICON-EU (naechster Zeitschritt, max. 1,5 h entfernt)."""
    out = {}
    steps = [x["s"] for x in model]
    T = first
    while T <= t0e + timedelta(hours=steps[-1]):
        h = (T - t0e).total_seconds() / 3600
        k = min(range(len(steps)), key=lambda i: (abs(steps[i] - h), steps[i]))
        if abs(steps[k] - h) <= 1.5:
            out[iso(T)] = list(model[k]["cells"])
        T += timedelta(hours=1)
    return out


def cloud_cover(model, t0, key):
    return {iso(t0 + timedelta(hours=s)): m[key] for s, m in enumerate(model)}


def run_time(run):
    return datetime.strptime(run.replace("%3A", ":"), "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc)


def q25(cells):
    vals = [v for v in cells if v is not None]
    return int(np.percentile(vals, 25, method="lower")) if vals else None
