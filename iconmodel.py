"""ICON-D2 / ICON-EU: Wolkenbasis (unterste Modellschicht mit Bedeckung >= 50 %) an den 9 Gitterpunkten um EDNH.

Fehlende Felder werden NICHT uebersprungen (das waere optimistisch): Fehlt eine Schicht unterhalb der gefundenen Basis,
ist der Wert fuer diesen Punkt/Zeitschritt 'unbekannt' (None). Unvollstaendige Modelle werden nicht gecacht.

Laufzeit (Ergebnis identisch zum frueheren Verfahren, siehe tests/test_iconmodel_equiv.py):
- Gittergeometrie (CLAT, CLON -> Zellindizes) und HHL (Schichthoehen) sind statisch: grid_cache.json (7 Tage, Gittergroessen-Pruefung).
- Je Zeitschritt werden die Schichten von unten nach oben geladen; sobald alle Zellen eine Basis haben, werden hoehere Schichten nicht mehr geholt.
- Nach dem Hauptdurchgang werden fehlende Felder gezielt nachgeladen (kurze Pause), nicht der ganze Lauf wiederholt.
- Teil-Checkpoint (model_partial.json): bei Abbruch/Timeout setzt der naechste Lauf desselben Modelllaufs dort fort.
- Zeitgrenze (FRIST): danach werden keine neuen Felder mehr geholt; der Lauf veroeffentlicht mit dem frueheren Modelllauf.
"""
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import eccodes as ec
import numpy as np

import net
from fwconfig import M2FT, NONE_FT
from fwutil import floor_hour, iso

BASE = "https://opendata.dwd.de/weather/nwp/v1/m/icon-d2/p/"
BASE_RUC = "https://opendata.dwd.de/weather/nwp/v1/m/icon-d2-ruc/p/"
BASE_EU = "https://opendata.dwd.de/weather/nwp/v1/m/icon-eu/p/"
EU_LEVELS = list(range(74, 54, -1))                                  # Schichten 74 (unten) .. 55 (~8500 ft ueber Grund)
EU_STEPS = list(range(36, 79)) + list(range(81, 121, 3))             # stuendlich bis +78 h, danach 3-stuendlich
STEPS = list(range(0, 49))
RUC_STEPS = list(range(0, 28))                                       # ICON-D2-RUC: stuendlich 0..27 h
LEVELS = list(range(65, 39, -1))                                     # Schichten 65 (unten) .. 40 (~8100 ft ueber Grund)
LAT, LON = 48.01, 10.60
HOEHEN = None               # Platzhoehen (m) je Platz in der Reihenfolge Hauptplatz + EXTRA; None = Basis ueber Modellgelaende
EXTRA = []                  # weitere Plaetze [(icao, lat, lon)]: ihre Gitterzellen werden aus denselben GRIB-Dateien mitgelesen
OUTDIR = "."
GRID_FILE = "grid_cache.json"
PARTIAL_FILE = "model_partial.json"
GRID_TTL_DAYS = 7
RETRY_PAUSE_S = 5
THREADS = 8
GRID_VERSION = 1
_sleep = time.sleep         # fuer Tests ersetzbar
FRIST = None                # time.time(), bis zu dem neue Felder geholt werden; None = ohne Grenze


class Zeitbudget(Exception):
    """Die Frist ist abgelaufen, bevor der Modelllauf vollstaendig war; das Geholte liegt im Teil-Checkpoint."""


def _abgelaufen():
    return FRIST is not None and time.time() >= FRIST


def configure(cfg, outdir=None, extra=()):
    global LAT, LON, EXTRA, OUTDIR, GRID_TTL_DAYS, RETRY_PAUSE_S, THREADS, HOEHEN
    LAT, LON = cfg["platz"]["lat"], cfg["platz"]["lon"]
    EXTRA = [(p["icao"], p["lat"], p["lon"]) for p in extra]
    # Wolkenbasis in ft ueber der Platzhoehe (nicht ueber dem Modellgelaende der Gitterzelle)
    HOEHEN = [p.get("elev_m") for p in [cfg["platz"], *extra]] if cfg.get("modell", {}).get("basis_bezug") == "platz" else None
    if outdir is not None:
        OUTDIR = outdir
    m = cfg.get("modell", {})
    GRID_TTL_DAYS = m.get("grid_cache_tage", GRID_TTL_DAYS)
    RETRY_PAUSE_S = m.get("nachlade_pause_s", RETRY_PAUSE_S)
    THREADS = m.get("threads", THREADS)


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


_ec_lock = threading.Lock()
_ec_ready = False           # eccodes laedt seine Definitionen beim ersten Dekodieren; das ist nicht thread-sicher ("flex scanner internal error")


def _decode(data):
    g = ec.codes_new_from_message(data)
    try:
        return ec.codes_get_values(g)
    finally:
        ec.codes_release(g)


def grib_values(path, base=None):
    """Ganzes GRIB-Feld holen (3 Versuche) -> Wertefeld; wirft bei Fehlschlag. Der Abruf laeuft parallel, nur das ERSTE Dekodieren ist serialisiert."""
    global _ec_ready
    data = net.get((base or BASE) + path, 90, retries=3)
    if not _ec_ready:
        with _ec_lock:
            v = _decode(data)
            _ec_ready = True
            return v
    return _decode(data)


def field(path, idx, base=None):
    """GRIB-Feld holen (3 Versuche), Werte an den Indizes idx. None bei Fehlschlag."""
    try:
        return grib_values(path, base)[idx]
    except Exception:  # noqa: BLE001
        return None


class GridChanged(Exception):
    """Das Gitter des DWD hat eine andere Groesse als im grid_cache.json: Zellindizes/HHL sind ungueltig."""


def cells_at(path, idx, base, n):
    """Wie field(), aber mit Gittergroessen-Pruefung gegen den Cache (n Punkte). None bei Abruffehler, GridChanged bei anderer Groesse."""
    try:
        v = grib_values(path, base)
    except Exception:  # noqa: BLE001
        return None
    if n is not None and len(v) != n:
        raise GridChanged(f"{path}: {len(v)} Punkte statt {n}")
    return v[idx]


def _latlon(base):
    """Breiten-/Laengengrad (Grad) aller Gitterpunkte (CLAT/CLON, statisch)."""

    def one(p):
        run = sorted(x for x in hrefs(f"{base}{p}/r/") if x.startswith("20"))[-1]
        g = ec.codes_new_from_message(get(f"{base}{p}/r/{run}s/PT000H00M.grib2"))
        v = ec.codes_get_values(g)
        ec.codes_release(g)
        return v

    la, lo = one("CLAT"), one("CLON")
    if np.abs(la).max() < 3:
        la, lo = np.degrees(la), np.degrees(lo)
    return la, lo


RING_KM = 10.0
RING_NAMES = ("N", "O", "S", "W")


def _core(la, lo, lat=None, lon=None):
    lat, lon = LAT if lat is None else lat, LON if lon is None else lon
    d = (la - lat) ** 2 + ((lo - lon) * np.cos(np.radians(lat))) ** 2
    return np.argsort(d)[:9]


def _ring(la, lo, lat=None, lon=None):
    lat0, lon0 = LAT if lat is None else lat, LON if lon is None else lon
    kx = np.cos(np.radians(lat0))

    def nearest(lat, lon):
        return int(np.argmin((la - lat) ** 2 + ((lo - lon) * kx) ** 2))

    dlat, dlon = RING_KM / 111.2, RING_KM / (111.2 * kx)
    return np.array([nearest(lat0 + dlat, lon0), nearest(lat0, lon0 + dlon), nearest(lat0 - dlat, lon0), nearest(lat0, lon0 - dlon)])


def _geometry_d2(la, lo):
    """13 Zellen je Platz (9 Kern + 4 Ring); EDNH zuerst, danach EXTRA in Listenreihenfolge."""
    return np.concatenate([f(la, lo, *p) for p in [(None, None)] + [(a, o) for _, a, o in EXTRA] for f in (_core, _ring)])


def _geometry_eu(la, lo):
    return np.concatenate([_core(la, lo, *p) for p in [(None, None)] + [(a, o) for _, a, o in EXTRA]])


def boden(hh_ground, c, je_platz):
    """Bezugshoehe (m) der Zelle c: Platzhoehe des zugehoerigen Platzes, sonst das Modellgelaende. je_platz = Zellen je Platz."""
    k = c // je_platz
    if HOEHEN and k < len(HOEHEN) and HOEHEN[k] is not None:
        return HOEHEN[k]
    return hh_ground[c]


def gelaende_text(hh_ground, je_platz):
    """Unterschied Modellgelaende (Median der 9 Kernzellen) zur Platzhoehe des Hauptplatzes, fuers Laufprotokoll."""
    if not HOEHEN or HOEHEN[0] is None:
        return None
    g = sorted(float(hh_ground[c]) for c in range(9))[4]
    return f"Modellgelaende {g:.0f} m, Platzhoehe {HOEHEN[0]} m ({g - HOEHEN[0]:+.0f} m); Basis gilt ueber der Platzhoehe"


def has_points(model):
    """True, wenn der (zwischengespeicherte) Modellstand alle weiteren Plaetze enthaelt."""
    return not EXTRA or bool(model and all(ic in model[0].get("plaetze", {}) for ic, _, _ in EXTRA))


def point_model(model, icao, eu=False):
    """Modellstand eines weiteren Platzes in der Form des EDNH-Stands (fuer samples_d2 / ring_d2 / samples_eu)."""
    out = []
    for m in model:
        c = m["plaetze"][icao]
        e = {"cells": c[:9], "cl_low": None, "cl_tot": None}
        if eu:
            e["s"] = m["s"]
        else:
            e["ring"] = c[9:]
        out.append(e)
    return out


def nine_cells(base=None):
    la, lo = _latlon(base or BASE)
    return _core(la, lo)


def grid_cells(base=None):
    """(9 Kernpunkte um EDNH, 4 Ringpunkte N/O/S/W in ~10 km). Der Ring kostet keinen zusaetzlichen Download (gleiche GRIB-Dateien)."""
    la, lo = _latlon(base or BASE)
    return _core(la, lo), _ring(la, lo)


def _scan(levels, step, clc, hh, hh_ground, c, je_platz=13):
    """Basis (ft AGL) am Punkt c; NONE_FT = keine Schicht >= 50 %; None = unbekannt (Schicht fehlt unterhalb der Basis)."""
    for l in levels:                        # von unten nach oben
        v = clc[(l, step)]
        if v is None:
            return None
        if v[c] >= 50.0:
            return max(0, int(round((hh[l + 1][c] - boden(hh_ground, c, je_platz)) * M2FT / 100.0)) * 100)
    return NONE_FT


# ------------------------------------------------------------------ statische Gitterdaten (grid_cache.json)
def _jload(name, default):
    try:
        with open(os.path.join(OUTDIR, name), encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return default


def _jsave(name, obj):
    tmp = os.path.join(OUTDIR, name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, separators=(",", ":"))
    os.replace(tmp, os.path.join(OUTDIR, name))


def _static(kind, base, run, hhl_levels, geometry):
    """Statische Daten eines Modells: {'cells': [Indizes], 'hhl': {Schicht: [Werte je Zelle]}, 'n': Gitterpunkte, 'cached': bool}.
    Aus grid_cache.json, wenn juenger als GRID_TTL_DAYS und Platz/Ring/Schichten unveraendert; sonst neu geholt und gespeichert.
    geometry(la, lo) -> Zellindizes (Kern + ggf. Ring)."""
    key = {"lat": LAT, "lon": LON, "ring_km": RING_KM, "hhl": list(hhl_levels), "version": GRID_VERSION}
    if EXTRA:
        key["plaetze"] = [list(p) for p in EXTRA]
    gc = _jload(GRID_FILE, {})
    e = gc.get(kind)
    if e and e.get("key") == key and time.time() - e.get("saved", 0) < GRID_TTL_DAYS * 86400 and e.get("cells") and e.get("hhl"):
        return {"cells": np.array(e["cells"]), "hhl": {int(l): np.array(v) for l, v in e["hhl"].items()}, "n": e["n"], "cached": True}
    la, lo = _latlon(base)
    cells = np.array(geometry(la, lo))
    with ThreadPoolExecutor(max_workers=THREADS) as ex:
        paths = {l: f"HHL/lvt1/150/lv1/{l}/r/{run}/s/PT000H00M.grib2" for l in hhl_levels}
        got = dict(zip(hhl_levels, ex.map(lambda l: field(paths[l], cells, base), hhl_levels)))
        miss = [l for l in hhl_levels if got[l] is None]
        if miss:                                       # gezielter Nachlauf der fehlenden Schichten
            _sleep(RETRY_PAUSE_S)
            got.update(zip(miss, ex.map(lambda l: field(paths[l], cells, base), miss)))
    if any(v is None for v in got.values()):
        raise RuntimeError("HHL unvollstaendig" if kind == "d2" else "HHL (EU) unvollstaendig")
    gc[kind] = {"key": key, "saved": time.time(), "n": int(len(la)), "cells": [int(c) for c in cells],
                "hhl": {str(l): [float(x) for x in v] for l, v in got.items()}}
    _jsave(GRID_FILE, gc)
    return {"cells": cells, "hhl": got, "n": int(len(la)), "cached": False}


def _drop_static(kind):
    gc = _jload(GRID_FILE, {})
    if gc.pop(kind, None) is not None:
        _jsave(GRID_FILE, gc)


# ------------------------------------------------------------------ Teil-Checkpoint (model_partial.json)
class Partial:
    """Bereits geholte Felder eines Modelllaufs. Wird beim Abbruch (Timeout/Fehler) vom naechsten Lauf desselben Modelllaufs fortgesetzt."""

    def __init__(self, kind, run, cells):
        self.kind, self.run, self.cells = kind, run, [int(c) for c in cells]
        self.clc, self.extra = {}, {}
        self._lock = threading.Lock()
        self._dirty = 0
        e = _jload(PARTIAL_FILE, {}).get(kind) or {}
        if e.get("run") == run and e.get("cells") == self.cells:
            self.clc = {tuple(int(x) for x in k.split(",")): v for k, v in e.get("clc", {}).items()}
            self.extra = {tuple(k.split(",")[:1]) + (int(k.split(",")[1]),): v for k, v in e.get("extra", {}).items()}

    def put_clc(self, key, v):
        with self._lock:
            self.clc[key] = [float(x) for x in v]
            self._dirty += 1

    def put_extra(self, key, v):
        with self._lock:
            self.extra[key] = float(v)
            self._dirty += 1

    def save(self, force=False):
        with self._lock:
            if not self._dirty and not force:
                return
            allp = _jload(PARTIAL_FILE, {})
            allp[self.kind] = {"run": self.run, "cells": self.cells, "clc": {f"{l},{s}": v for (l, s), v in self.clc.items()},
                               "extra": {f"{p},{s}": v for (p, s), v in self.extra.items()}}
            _jsave(PARTIAL_FILE, allp)
            self._dirty = 0

    def clear(self):
        """Modell komplett: Checkpoint dieses Modells entfernen."""
        with self._lock:
            _clear_partial(self.kind)


def _load_fields(kind, base, run, levels, steps, hhl_levels, geometry):
    """Holt alle Felder eines Modelllaufs. -> (cells, hh, clc, extra).
    clc[(Schicht, Schritt)] = Werte je Zelle oder None (fehlt); Schichten ueber der Basis aller Zellen werden nicht geholt."""
    st = _static(kind, base, run, hhl_levels, geometry)
    for attempt in (1, 2):
        try:
            return _fetch_fields(kind, base, run, levels, steps, st)
        except GridChanged as e:
            if attempt == 2:
                raise
            net.log(f"Gitter von {kind} hat sich geaendert ({e}) - statische Daten neu holen")
            _drop_static(kind)
            _clear_partial(kind)
            st = _static(kind, base, run, hhl_levels, geometry)


def _clear_partial(kind):
    allp = _jload(PARTIAL_FILE, {})
    if allp.pop(kind, None) is not None:
        if allp:
            _jsave(PARTIAL_FILE, allp)
        else:
            try:
                os.remove(os.path.join(OUTDIR, PARTIAL_FILE))
            except OSError:
                pass


def _fetch_fields(kind, base, run, levels, steps, st):
    cells, n = st["cells"], st["n"]
    part = Partial(kind, run, cells)
    clc, tried = {}, set()
    extra = dict(part.extra)

    def get_clc(l, s):
        k = (l, s)
        if k in part.clc:
            return part.clc[k]
        if _abgelaufen():
            return None
        v = cells_at(f"CLC/lvt1/150/lv1/{l}/r/{run}/s/PT{s:03d}H00M.grib2", cells, base, n)
        tried.add(k)
        if v is not None:
            part.put_clc(k, v)
        return v

    def load_step(s):
        """Schichten von unten nach oben; Ende, sobald alle Zellen eine Basis (>= 50 %) haben."""
        found = np.zeros(len(cells), dtype=bool)
        for l in levels:
            v = get_clc(l, s)
            clc[(l, s)] = v
            if v is not None:
                found |= np.asarray(v) >= 50.0
                if found.all():
                    break
        part.save()

    def get_extra(p, s):
        if _abgelaufen():
            return
        v = cells_at(f"{p}/r/{run}/s/PT{s:03d}H00M.grib2", cells[:1], base, n)
        if v is not None:
            part.put_extra((p, s), v[0])
            extra[(p, s)] = float(v[0])

    with ThreadPoolExecutor(max_workers=THREADS) as ex:
        list(ex.map(load_step, steps))
        todo = [(p, s) for p in ("CLCL", "CLCT") for s in steps if (p, s) not in extra]
        list(ex.map(lambda ps: get_extra(*ps), todo))
        # gezielter Nachlade-Durchgang: nur Felder, die im Hauptdurchgang fehlten
        miss_clc = [k for k, v in clc.items() if v is None]
        miss_extra = [(p, s) for p in ("CLCL", "CLCT") for s in steps if (p, s) not in extra]
        if (miss_clc or miss_extra) and not _abgelaufen():
            net.log(f"{kind}: {len(miss_clc) + len(miss_extra)} Felder fehlen - Nachladen nach {RETRY_PAUSE_S} s")
            _sleep(RETRY_PAUSE_S)

            def redo(k):
                v = cells_at(f"CLC/lvt1/150/lv1/{k[0]}/r/{run}/s/PT{k[1]:03d}H00M.grib2", cells, base, n)
                if v is not None:
                    part.put_clc(k, v)
                    clc[k] = v
            list(ex.map(redo, miss_clc))
            list(ex.map(lambda ps: get_extra(*ps), miss_extra))
    part.save(force=True)
    complete = all(v is not None for v in clc.values()) and all((p, s) in extra for p in ("CLCL", "CLCT") for s in steps)
    if complete:
        part.clear()
    elif _abgelaufen():
        raise Zeitbudget(f"{len(part.clc) + len(part.extra)} Felder geholt")
    return cells, st["hhl"], clc, extra


def compute_model(run):
    cells, hh, clc, extra = _load_fields("d2", BASE, run, LEVELS, STEPS, list(range(66, LEVELS[-1] - 1, -1)), _geometry_d2)
    out = []
    for s in STEPS:
        sc = [_scan(LEVELS, s, clc, hh, hh[66], c, 13) for c in range(13 * (1 + len(EXTRA)))]
        e = {"cells": sc[:9], "ring": sc[9:13], "cl_low": extra.get(("CLCL", s)), "cl_tot": extra.get(("CLCT", s))}
        if EXTRA:
            e["plaetze"] = {ic: sc[13 * (k + 1):13 * (k + 2)] for k, (ic, _, _) in enumerate(EXTRA)}
        out.append(e)
    if gelaende_text(hh[66], 13):
        net.log("ICON-D2:", gelaende_text(hh[66], 13))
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
    cells, hh, clc, extra = _load_fields("eu", BASE_EU, run, EU_LEVELS, EU_STEPS, list(range(75, EU_LEVELS[-1] - 1, -1)), _geometry_eu)
    out = []
    for s in EU_STEPS:
        sc = [_scan(EU_LEVELS, s, clc, hh, hh[75], c, 9) for c in range(9 * (1 + len(EXTRA)))]
        e = {"s": s, "cells": sc[:9], "cl_low": extra.get(("CLCL", s)), "cl_tot": extra.get(("CLCT", s))}
        if EXTRA:
            e["plaetze"] = {ic: sc[9 * (k + 1):9 * (k + 2)] for k, (ic, _, _) in enumerate(EXTRA)}
        out.append(e)
    return out


# ------------------------------------------------------------------ Schattenvergleich: DWD-Feld CEILING (NICHT in der Bewertung)
CEILING_CAP_FT = 8100        # hoeher als die oberste ausgewertete Schicht (~8100 ft AGL): wie 'keine Wolke' (9999) behandeln


def ceiling_ft_agl(ceiling_m_msl, ground_m):
    """CEILING (m ueber Meer) -> ft ueber Grund wie in _scan (auf 100 ft gerundet); NONE_FT, wenn hoeher als CEILING_CAP_FT."""
    ft = max(0, int(round((float(ceiling_m_msl) - float(ground_m)) * M2FT / 100.0)) * 100)
    return NONE_FT if ft > CEILING_CAP_FT else ft


def _stat(vals):
    v = sorted(x for x in vals if x is not None)
    return (v[0], v[len(v) // 2]) if v else (None, None)


def ceiling_shadow(run, model, steps=STEPS):
    """Vergleich 'CLC >= 50 %-Basis' (unser Verfahren, model[s]['cells']) gegen das DWD-2D-Feld CEILING an den 9 Kernpunkten.
    Nur zur spaeteren Auswertung (ceiling_compare.json); fliesst NICHT in die Bewertung ein.
    -> {'run', 'steps': [{'s', 'clc_min', 'clc_med', 'ceil_min', 'ceil_med'}]} oder None (kein Gitter-Cache / alles fehlgeschlagen)."""
    e = _jload(GRID_FILE, {}).get("d2")
    if not e or not e.get("cells") or "66" not in e.get("hhl", {}):
        return None
    cells = np.array(e["cells"][:9])
    ground = [boden(e["hhl"]["66"], c, 13) for c in range(9)]
    n = e["n"]

    def one(s):
        v = cells_at(f"CEILING/r/{run}/s/PT{s:03d}H00M.grib2", cells, BASE, n)
        return None if v is None else [ceiling_ft_agl(x, ground[c]) for c, x in enumerate(v)]

    with ThreadPoolExecutor(max_workers=THREADS) as ex:
        got = list(ex.map(one, steps))
    out = []
    for s, ceil in zip(steps, got):
        if ceil is None:
            continue
        cmin, cmed = _stat(model[s]["cells"][:9])
        kmin, kmed = _stat(ceil)
        out.append({"s": s, "clc_min": cmin, "clc_med": cmed, "ceil_min": kmin, "ceil_med": kmed})
    return {"run": run, "steps": out} if out else None


# ------------------------------------------------------------------ Schattenvergleich: ICON-D2-RUC (NICHT in der Bewertung)
def latest_run_ruc():
    p = BASE_RUC + "CLC/lvt1/150/lv1/65/r/"
    for run in reversed(sorted(x for x in hrefs(p) if x.startswith("20"))):
        try:
            if "PT027H00M.grib2" in hrefs(f"{p}{run}s/"):
                return run.rstrip("/")
        except Exception:  # noqa: BLE001
            continue
    raise RuntimeError("kein vollstaendiger ICON-D2-RUC-Lauf")


def ruc_shadow(run_ruc, d2_run, d2_model, steps=RUC_STEPS, frist=None):
    """Schattenvergleich: ICON-D2-RUC-Basis (CLC >= 50 % an den 9 EDNH-Kernpunkten) neben ICON-D2.
    Nutzt den bestehenden d2-Gitter-Cache (identisches 542.040-Punkte-Gitter); fliesst NICHT in die Bewertung ein.
    -> {'run', 'd2_run', 'steps': [{'t', 's', 'd2_s', 'ruc_min', 'ruc_med', 'd2_min', 'd2_med'}]} oder None."""
    e = _jload(GRID_FILE, {}).get("d2")
    if not e or not e.get("cells") or "66" not in e.get("hhl", {}):
        return None
    cells = np.array(e["cells"][:9])
    hh = {int(l): np.array(v[:9]) for l, v in e["hhl"].items()}
    hh_ground = hh[66]
    n = e["n"]
    aborted = threading.Event()

    def load_step(s):
        if aborted.is_set() or (frist is not None and time.time() >= frist):
            aborted.set()
            return s, None
        found = np.zeros(9, dtype=bool)
        clc = {}
        for l in LEVELS:
            if aborted.is_set() or (frist is not None and time.time() >= frist):
                aborted.set()
                return s, None
            v = cells_at(f"CLC/lvt1/150/lv1/{l}/r/{run_ruc}/s/PT{s:03d}H00M.grib2", cells, BASE_RUC, n)
            clc[(l, s)] = v
            if v is None:
                return s, None
            found |= np.asarray(v) >= 50.0
            if found.all():
                break
        return s, [_scan(LEVELS, s, clc, hh, hh_ground, c, 9) for c in range(9)]

    with ThreadPoolExecutor(max_workers=THREADS) as ex:
        got = dict(ex.map(load_step, steps))
    if aborted.is_set():
        return None
    t_ruc = run_time(run_ruc)
    t_d2 = run_time(d2_run) if d2_run else None
    out = []
    for s in steps:
        rc = got.get(s)
        if not rc or any(v is None for v in rc):
            continue
        t = t_ruc + timedelta(hours=s)
        rmin, rmed = _stat(rc)
        d2_s, dmin, dmed = None, None, None
        if t_d2 is not None and d2_model:
            idx = int(round((t - t_d2).total_seconds() / 3600))
            if 0 <= idx < len(d2_model):
                d2_s = idx
                dmin, dmed = _stat(d2_model[idx]["cells"][:9])
        out.append({"t": iso(t), "s": s, "d2_s": d2_s, "ruc_min": rmin, "ruc_med": rmed, "d2_min": dmin, "d2_med": dmed})
    return {"run": run_ruc, "d2_run": d2_run, "steps": out} if out else None


def compute_model_ruc(run):
    """ICON-D2-RUC (stuendlich, 0..27 h): gleiches Gitter und Format wie compute_model(run)."""
    cells, hh, clc, extra = _load_fields("ruc", BASE_RUC, run, LEVELS, RUC_STEPS, list(range(66, LEVELS[-1] - 1, -1)), _geometry_d2)
    out = []
    for s in RUC_STEPS:
        sc = [_scan(LEVELS, s, clc, hh, hh[66], c, 13) for c in range(13 * (1 + len(EXTRA)))]
        e = {"cells": sc[:9], "ring": sc[9:13], "cl_low": extra.get(("CLCL", s)), "cl_tot": extra.get(("CLCT", s))}
        if EXTRA:
            e["plaetze"] = {ic: sc[13 * (k + 1):13 * (k + 2)] for k, (ic, _, _) in enumerate(EXTRA)}
        out.append(e)
    return out


def ruc_compare_entry(run_ruc, ruc_model, d2_run, d2_model):
    """Vergleichseintrag fuer ruc_compare.json aus bereits geladenen Modellen (ohne zusaetzlichen Download)."""
    t_ruc = run_time(run_ruc)
    t_d2 = run_time(d2_run) if d2_run else None
    out = []
    for s, m in enumerate(ruc_model):
        rc = m.get("cells")
        if not rc or any(v is None for v in rc[:9]):
            continue
        t = t_ruc + timedelta(hours=s)
        rmin, rmed = _stat(rc[:9])
        d2_s, dmin, dmed = None, None, None
        if t_d2 is not None and d2_model:
            idx = int(round((t - t_d2).total_seconds() / 3600))
            if 0 <= idx < len(d2_model):
                d2_s = idx
                dmin, dmed = _stat(d2_model[idx]["cells"][:9])
        out.append({"t": iso(t), "s": s, "d2_s": d2_s, "ruc_min": rmin, "ruc_med": rmed, "d2_min": dmin, "d2_med": dmed})
    return {"run": run_ruc, "d2_run": d2_run, "steps": out} if out else None


def merge_ruc(base_samples, ring, ruc_model, t0r, max_h=24):
    """Ueberschreibt die ersten max_h Stunden ab t0r in base_samples und ring mit ICON-D2-RUC; spaetere Stunden bleiben ICON-D2/EU."""
    limit = iso(t0r + timedelta(hours=max_h))
    for k, v in samples_d2(ruc_model, t0r).items():
        if k <= limit and any(x is not None for x in v):
            base_samples[k] = v
    for k, v in ring_d2(ruc_model, t0r).items():
        if k <= limit and any(x is not None for x in v):
            ring[k] = v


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
