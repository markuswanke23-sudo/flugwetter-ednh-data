"""Faelle fuer den Paritaetstest (tests/paritaet.test.mjs): dieselben Stunden, von der Pipeline bewertet, als JSON.

Jede Stunde traegt ihre Eingaben "e"; der Browser (public/regeln.js) muss daraus dasselbe Ergebnis rechnen,
mit den Standardgrenzen und mit eigenen Minima.
"""
import copy
import json
import os
import random
import sys
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "pipeline"))
sys.path.insert(0, HERE)

import assess  # noqa: E402
import rating as rt  # noqa: E402
from fixtures import CFG, CLEAR_DAY, FOG_DAY, make_ctx  # noqa: E402

START = datetime(2026, 12, 12, 6, 0, tzinfo=timezone.utc)
MINIMA = [  # eigene Minima: strenger, lockerer, gemischt
    {"ceil": 2500, "ceilY": 1800, "vis": 8, "visY": 5, "xwG": 6, "xw": 10, "gustG": 14, "gust": 20, "spanG": 6, "span": 9},
    {"ceil": 1000, "ceilY": 600, "vis": 2, "visY": 1, "xwG": 15, "xw": 20, "gustG": 28, "gust": 35, "spanG": 12, "span": 18},
    {"ceil": 1700, "ceilY": 1000, "vis": 5, "visY": 1.5, "xwG": 10, "xw": 12, "gustG": 20, "gust": 25, "spanG": 8, "span": 12},
]


def mit_minima(cfg, m, rwy):
    c = copy.deepcopy(cfg)
    c["platz"] = {"rwy_kurs": rwy[0] if rwy else None, "rwy_kurs2": rwy[1] if len(rwy) > 1 else None}
    p = c["platzrunde"]
    p["gruen"] = {"basis_agl_ft": m["ceil"], "sicht_km": m["vis"]}
    p["gelb"] = {"basis_agl_ft": m["ceilY"], "sicht_km": m["visY"]}
    p["wind"].update(seitenwind_gut_kt=m["xwG"], seitenwind_kt=m["xw"], boeen_gut_kt=m["gustG"], boeen_kt=m["gust"], spanne_gut_kt=m["spanG"], spanne_kt=m["span"])
    return c


def dist(r, edges, hoch):
    art = r.random()
    if art < 0.08:
        return None
    if art < 0.3:
        return rt.Dist.point(round(r.uniform(0, hoch), r.choice([0, 1, 2])), edges)
    p = [r.random() ** 3 if r.random() < 0.6 else 0.0 for _ in range(len(edges) + 1)]
    p[-1] += 0.001 if r.random() < 0.6 else 5
    d = rt.Dist(edges, [x / sum(p) for x in p])
    return d.cap(round(r.uniform(0, edges[-1]), 1)) if art > 0.85 else d


def stunde(r, i, rwy):
    lead = r.choice([0, 1, 2, 3, 8, 30])
    w = r.choice([0, 2.5, 4, 7.5, 10, 12.5, 14, 18, 24])
    wind = None
    if r.random() > 0.08:
        richtung = lambda: r.choice([None, "VRB", rwy[0], rwy[0] + 30, rwy[0] + 90, r.randrange(0, 360)])  # noqa: E731
        ens = [(w * r.uniform(0.5, 1.8), w * r.uniform(1, 2.6), richtung()) for _ in range(r.choice([0, 9, 10, 51]))]
        obs = [{"wspd": r.choice([None, 3, 12, 18]), "wgst": r.choice([None, 22, 27]), "wdir": richtung()} for _ in range(r.choice([0, 0, 1, 3]))]
        wind = {"w": w, "g": r.choice([None, w, w + 2.5, w + 9.5, w * 2]), "d": richtung(), "ens": ens, "obs": obs, "zaehlt": r.random() < 0.6}
    nds = {}
    if r.random() < 0.8:
        nds["pp"] = r.choice([0, 10, 20, 20.5, 21, 30, 55, 60, 61, 90])
        nds["mm"] = r.choice([0, 0, 0.05, 0.29, 0.3, 0.4, 0.95, 1.0, 2.45])
        nds["wc"] = r.choice([0, 3, 45, 48, 61, 80, 95, 96])
        nds["cape"] = r.choice([0, 100, 499.5, 500, 1200])
    if r.random() < 0.03:
        nds["ts"] = "+TSRA"
    if r.random() < 0.25:
        nds["art"] = r.choice(["Schneefall", "Schneeregen", "gefrierender Regen", "gefrierender Niesel"])
    return {"t": START + timedelta(hours=i), "lead": lead, "base": dist(r, CFG["klassen"]["basis_ft"], 7000), "vis": dist(r, CFG["klassen"]["sicht_km"], 14),
            "wind_in": wind, "nds": nds, "night": r.choice(["tag"] * 10 + ["teil", "dunkel"]),
            "konflikt": ["Quellen uneinig"] if r.random() < 0.05 else [], "blocker": ["TAF sagt Nebel"] if r.random() < 0.05 else [],
            "belegt_ok": r.random() < 0.5, "os": r.choice([None, 0, 1, 2]), "og": r.random() < 0.3, "kr": r.random() < 0.2,
            "daten_fehlen": r.random() < 0.08, "rot_vorher": r.random() < 0.3}


def fenster(cfg, stunden, jetzt):
    hs = [{**h, "_t": datetime.fromisoformat(h["t"].replace("Z", "+00:00"))} for h in stunden]
    tage = rt.compute_windows(hs, jetzt, cfg)
    for w in tage:
        w["stufe"] = rt.day_level(w, cfg["fenster"]["mindestlaenge_h"])
    return tage


def fall(name, cfg, stunden, rwy, jetzt):
    """stunden: Ergebnisse von rate_hour() (mit 'e'). Dazu dieselben Eingaben mit jedem Satz eigener Minima."""
    eigene = []
    for m in MINIMA:
        c = mit_minima(cfg, m, rwy)
        neu = [rt.bewerten(c, h["e"]) if "e" in h else None for h in stunden]
        eigene.append({"m": m, "stunden": neu, "tage": fenster(c, rt.zeitversatz(c, [{**h, **(n or {})} for h, n in zip(stunden, neu)]), jetzt)})
    return {"name": name, "schwellen": cfg, "rwy": rwy, "jetzt": jetzt.strftime("%Y-%m-%dT%H:%MZ"), "stunden": stunden,
            "tage": fenster(cfg, stunden, jetzt), "eigene": eigene}


def main():
    faelle = []
    for seed, rwy in ((1, [83]), (2, [70, 160]), (3, []), (4, [59])):
        r = random.Random(seed)
        cfg = copy.deepcopy(CFG)
        cfg["platz"] = {**CFG["platz"], "rwy_kurs": rwy[0] if rwy else None, "rwy_kurs2": rwy[1] if len(rwy) > 1 else None}
        stunden = rt.zeitversatz(cfg, [rt.rate_hour(cfg, stunde(r, i, rwy or [83])) for i in range(400)])
        faelle.append(fall(f"Zufall {seed} (Pisten {rwy})", cfg, stunden, rwy, START + timedelta(hours=5)))
    # komplette Pipeline (assess.build) mit Nebel- und Schoenwettertag, Schauern und Wind
    for name, metars, pp in (("Nebeltag", FOG_DAY, 0), ("Schauertag 30 %", CLEAR_DAY, 30), ("Regentag 80 %", CLEAR_DAY, 80)):
        ctx = make_ctx(metars=metars, n=40)
        for i, k in enumerate(sorted(ctx["om"])):
            ctx["om"][k] = {**ctx["om"][k], "precipitation_probability": pp, "precipitation": 0.2 if pp else 0, "weather_code": 80 if pp else 0,
                            "cape": 0, "wind_speed_10m": 4 + i % 14, "wind_gusts_10m": 8 + i % 22, "wind_direction_10m": (i * 37) % 360}
        res = assess.build(ctx)
        faelle.append(fall(name, ctx["cfg"], res["stunden"], res["rwy"], ctx["now"]))
    json.dump(faelle, sys.stdout, ensure_ascii=False)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
