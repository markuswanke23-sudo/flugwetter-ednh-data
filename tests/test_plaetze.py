"""Weitere Plaetze: Zellauswahl, Konfiguration je Platz, eigener METAR, zweite Piste."""
import numpy as np

import fwconfig
import iconmodel as im
import metarlib as ml
import plaetze
import rating as rt

CFG = fwconfig.load()
PLACES = plaetze.load()


def test_liste_vollstaendig_und_edmk_mit_zwei_pisten():
    ids = [p["icao"] for p in PLACES]
    assert len(ids) == len(set(ids)) >= 23 and ids[0] == "EDNH"
    assert "EDNH" not in [p["icao"] for p in plaetze.points(CFG, PLACES)]
    assert next(p for p in PLACES if p["icao"] == "EDMK")["rwy_kurs2"] == 160


def test_konfiguration_je_platz_mit_eigenem_metar_ohne_division_durch_null():
    pool = plaetze.station_pool(CFG, PLACES)
    edja = next(p for p in PLACES if p["icao"] == "EDJA")
    c = plaetze.config_for(CFG, edja, pool)
    assert c["platz"]["icao"] == "EDJA" and c["modi"]["nvfr"]["platz"]["icao"] == "EDJA"
    assert CFG["platz"]["icao"] == "EDNH" and CFG["modi"]["nvfr"]["platz"]["icao"] == "EDJA"      # Original unveraendert
    obs = ml.latest_per_station([{"icaoId": "EDJA", "obsTime": 1_800_000_000, "visib": "6+", "clouds": [], "rawOb": "EDJA"}], c, 1_800_000_000)
    assert obs[0]["km"] > 0 and obs[0]["in_filter"]
    agg = ml.aggregate(obs, c)
    assert agg["n"] == 1 and agg["vis_worst2"] > 9


def test_zweite_piste_zaehlt_die_guenstigere():
    c = plaetze.config_for(CFG, next(p for p in PLACES if p["icao"] == "EDMK"), [])
    eine = {**c, "platz": {k: v for k, v in c["platz"].items() if k != "rwy_kurs2"}}
    # Wind aus 160 Grad mit 16 kt: quer zur Piste 07/25, genau auf der Piste 16/34
    assert rt.wind_probs(eine, 16, 16, 160)[2] == 2
    assert rt.wind_probs(c, 16, 16, 160)[2] == 0


def test_zellen_und_modellstand_je_platz():
    alt = (im.LAT, im.LON, im.EXTRA)
    try:
        im.configure(CFG, extra=[{"icao": "AAAA", "lat": 47.7, "lon": 10.3}])
        la, lo = np.meshgrid(np.linspace(47.0, 49.0, 101), np.linspace(10.0, 11.0, 51), indexing="ij")
        la, lo = la.ravel(), lo.ravel()
        cells = im._geometry_d2(la, lo)
        assert len(cells) == 26 and len(im._geometry_eu(la, lo)) == 18
        assert abs(la[cells[13]] - 47.7) < 0.1 and abs(la[cells[0]] - 48.01) < 0.1
        alt_stand = [{"cells": [100] * 9, "ring": [100] * 4, "cl_low": 1, "cl_tot": 1}]
        assert not im.has_points(alt_stand)
        stand = [{**alt_stand[0], "plaetze": {"AAAA": list(range(13))}}]
        assert im.has_points(stand)
        pt = im.point_model(stand, "AAAA")[0]
        assert pt["cells"] == list(range(9)) and pt["ring"] == [9, 10, 11, 12] and pt["cl_low"] is None
    finally:
        im.LAT, im.LON, im.EXTRA = alt

def test_eigener_metar_hebt_modellnebel_nur_am_eigenen_platz():
    from datetime import datetime, timezone
    import assess
    now = datetime(2026, 12, 11, 9, 0, tzinfo=timezone.utc)
    pool = plaetze.station_pool(CFG, PLACES)
    keys = [f"2026-12-11T{h:02d}:00Z" for h in range(9, 14)]
    model = {"ring": {}, "base": {k: [300] * 9 for k in keys}, "alter_h": 1, "incomplete": False, "lauf": keys[0]}

    def jetzt(ic):
        c = plaetze.config_for(CFG, next(p for p in PLACES if p["icao"] == "EDDM"), pool)
        obs = ml.latest_per_station([{"icaoId": ic, "obsTime": int(now.timestamp()), "visib": "6+", "clouds": [], "rawOb": ic}], c, now.timestamp())
        ctx = {"cfg": c, "now": now, "obs": obs, "agg": ml.aggregate(obs, c), "obs_trend": None, "model": model, "vis": {}, "om": {}, "ens": {},
               "taf": {}, "dwd": {}, "sat": None, "webcam": None, "feedback": [], "gelernt": None}
        return assess.build(ctx)["stunden"][0]["p_basis_ok"]

    assert jetzt("EDDM") >= 0.85          # eigener METAR: wolkenlos -> Modellnebel wird angehoben
    assert jetzt("EDMO") < 0.2            # ein einzelner Nachbar reicht dafuer nicht


def test_umland_nur_modellstunden_der_metar_stationen():
    from datetime import datetime, timezone
    now = datetime(2026, 12, 11, 9, 20, tzinfo=timezone.utc)
    stunden = [{"t": f"2026-12-11T{h:02d}:00Z", "basis_ft": 500, "basis_roh_ft": None if h == 11 else 2000} for h in range(7, 13)]
    sicht = [{"t": f"2026-12-11T{h:02d}:00Z", "vis_km": 1.0, "vis_km_cal": 8.5} for h in range(7, 13)]
    orte = {ic: {"stunden": stunden, "sicht_stunden": sicht} for ic in ("ETHL", "EDNY", "EDDM")}
    u = plaetze.umland(CFG, orte, now)
    assert sorted(u) == ["EDNY", "ETHL"]                                   # nur METAR-Stationen der Karte
    assert u["ETHL"][0] == ["2026-12-11T09:00Z", 2000, 8.5]                # ab der laufenden Stunde, reine Modellwerte
    assert [r[0][11:13] for r in u["ETHL"]] == ["09", "10", "12"]          # fehlende Modelldaten werden nicht als wolkenlos gezeigt
    assert next(p for p in PLACES if p["icao"] == "ETHL")["nur_modell"]
    assert sorted(plaetze.umland(CFG, orte, now, places=PLACES)) == ["EDDM", "EDNY", "ETHL"]   # Auswahlplaetze mit METAR zusaetzlich


def test_streckenmitten_nur_fuer_weite_ziele_und_ohne_piste():
    m = {x["ziel"]: x for x in plaetze.mitten(CFG, PLACES)}
    assert "EDNL" in m and "EDDM" in m and "EDJA" not in m and "EDMK" not in m and "ETHL" not in m and "EDNH" not in m
    assert all("rwy_kurs" not in x for x in m.values())
    assert {x["icao"] for x in m.values()} <= {p["icao"] for p in plaetze.points(CFG, PLACES)}
    c = plaetze.config_for(CFG, m["EDDM"], [])
    assert plaetze.assess.rt.runways(c) == []
    assert plaetze.assess.rt.wind_probs(c, 18, 24, 200)[3] == 0        # ohne Piste zaehlt kein Seitenwind


def test_modellwerte_an_den_referenzplaetzen(monkeypatch):
    """Grundlage der Korrektur 0-3 h: je METAR-Platz Basis und Sicht des Modells zur laufenden Stunde."""
    from datetime import datetime, timezone
    now = datetime(2026, 12, 12, 14, 20, tzinfo=timezone.utc)
    monkeypatch.setattr(im, "point_model", lambda model, icao: icao)
    monkeypatch.setattr(im, "samples_d2", lambda m, t0: {"2026-12-12T14:00Z": [1500, 2000, 2500, 3000]})
    monkeypatch.setattr(plaetze, "_vis", lambda cfg, cal, omc: ({"2026-12-12T14:00Z": rt.Dist.point(8.0, cfg["klassen"]["sicht_km"])}, {}))
    d2 = {"model": [{"plaetze": {"EDJA": 1, "ETSL": 1}}]}
    out = plaetze.referenz_modell(CFG, PLACES, d2, now, now, {}, omc={"EDJA": {}, "ETSL": {}})
    assert out == {"EDJA": {"basis": 2000, "sicht": 8.0}, "ETSL": {"basis": 2000, "sicht": 8.0}}
