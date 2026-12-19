"""1-km-Webcam-Landmarke (vis_gate >= 5 km) und Nebel-Entschaerfung am aktuellen Tag bei real freiem Platz."""
from datetime import datetime, timedelta, timezone

import assess
import fwconfig
import rating as rt
import webcam

CFG = fwconfig.load()


def test_webcam_1km_landmarke_aktiviert_vis_gate():
    wc_cfg = CFG["webcam"]
    # 0,635 km (Waldrand): reicht nicht fuer 5 km -> kein vis_gate
    nah = webcam._claim([(0.95, {"name": "Waldrand", "entfernung_km": 0.635, "bestaetigt": True})], wc_cfg)
    ev_nah = assess.local_evidence({"cfg": CFG, "now": datetime(2026, 12, 18, 8, 0, tzinfo=timezone.utc),
                                    "webcam": {"tag": True, "alter_min": 3, **nah}, "obs": []})
    assert nah["sicht_min_km"] < 5.0 and not ev_nah["vis_gate"]

    # 1,0 km (erstes Haus neben Wald): belegt >= 5 km -> vis_gate aktiv
    haus = webcam._claim([(0.95, {"name": "Erstes Haus neben Wald (1,0 km)", "entfernung_km": 1.0, "bestaetigt": True})], wc_cfg)
    ev_haus = assess.local_evidence({"cfg": CFG, "now": datetime(2026, 12, 18, 8, 0, tzinfo=timezone.utc),
                                     "webcam": {"tag": True, "alter_min": 3, **haus}, "obs": []})
    assert haus["sicht_min_km"] == 5.0 and haus["sicht_klasse"] == "5-8"
    assert ev_haus["vis_gate"] is True
    assert ev_haus["vis_floor"] == 5.0


def _ctx_nebel_modell(now, webcam_klar=True, umland_nebel=False):
    haus = webcam._claim([(0.95, {"name": "Erstes Haus neben Wald (1,0 km)", "entfernung_km": 1.0, "bestaetigt": True})], CFG["webcam"])
    om, vis, base = {}, {}, {}
    for h in range(-1, 8):
        t = now + timedelta(hours=h)
        k = t.strftime("%Y-%m-%dT%H:00Z")
        om[k] = {"temperature_2m": 0.0, "dew_point_2m": -0.5, "relative_humidity_2m": 96,
                 "wind_speed_10m": 2.0, "wind_gusts_10m": 3.0, "wind_direction_10m": 90,
                 "cloud_cover_low": 0, "cloud_cover": 20, "shortwave_radiation": 120,
                 "precipitation_probability": 0, "precipitation": 0.0, "snowfall": 0.0,
                 "weather_code": 45 if h <= 3 else 3, "cape": 0, "pressure_msl": 1020,
                 "freezing_level_height": 1500, "temperature_850hPa": 3.0}
        vis[k] = rt.Dist([1.0, 2.0, 5.0, 8.0, 9.95], [0.0, 0.0, 0.2, 0.6, 0.2, 0.0])
        base[k] = [9999] * 9
    obs = [{"ic": "EDJA", "name": "Memmingen", "in_filter": True, "age": 10, "km": 28, "gewicht": 1.0,
            "vis": 1.0 if umland_nebel else 10.0, "base": 9999, "base_agl": 9999, "fog": umland_nebel, "wx": "FG" if umland_nebel else "",
            "temp": 0.0, "dew": -0.5, "wspd": 3, "wdir": 90, "wgst": None, "level": 2 if umland_nebel else 0}]
    return {
        "cfg": CFG, "now": now, "obs": obs,
        "agg": {"vis_min": 1.0 if umland_nebel else 10.0, "base_min": 9999, "stufen": [2 if umland_nebel else 0],
                "anzahl": 1, "n_basis": 1, "n_sicht": 1},
        "model": {"base": base, "ring": {}, "alter_h": 1.0, "incomplete": False, "lauf": now.strftime("%Y-%m-%dT%H:00Z")},
        "vis": vis, "vis_quelle": "test", "om": om, "om_stand": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "webcam": {"tag": True, "alter_min": 3, **haus} if webcam_klar else None,
        "ens": {}, "taf": {}, "dwd": {}, "sat": None, "gelernt": None, "regeln": "test",
    }


def test_klarer_platz_entschaerft_modellnebel_auf_gelb():
    now = datetime(2026, 12, 18, 8, 0, tzinfo=timezone.utc)
    b = assess.build(_ctx_nebel_modell(now, webcam_klar=True, umland_nebel=False))
    by_t = {s["t"]: s for s in b["stunden"]}
    # Jetzt (+0h, +1h): Webcam klar schlaegt Modell-Nebel -> kein Nebel-Rot (level 0)
    assert by_t["2026-12-18T08:00Z"]["level"] == 0
    assert by_t["2026-12-18T09:00Z"]["level"] == 0
    # +2h, +3h: reiner Modell-Nebel wird bei klarem Platz + klarem Umland auf Gelb (level 1) gedeckelt
    assert by_t["2026-12-18T10:00Z"]["level"] == 1
    assert any("Platz aktuell frei" in g["text"] for g in by_t["2026-12-18T10:00Z"]["grund"])
    assert by_t["2026-12-18T11:00Z"]["level"] == 1


def test_umland_nebel_haelt_rotes_nebelrisiko_aktiv():
    now = datetime(2026, 12, 18, 8, 0, tzinfo=timezone.utc)
    b = assess.build(_ctx_nebel_modell(now, webcam_klar=True, umland_nebel=True))
    by_t = {s["t"]: s for s in b["stunden"]}
    # Wenn das Umland tatsaechlich FG meldet, bleibt +2h bei hohem Nebelrisiko (level 2 = Rot)
    assert by_t["2026-12-18T10:00Z"]["level"] == 2


def test_nebel_score_ohne_echtes_indiz_bleibt_orange():
    import nebel
    om = {"temperature_2m": 2.3, "dew_point_2m": 1.0, "wind_speed_10m": 2.0, "temperature_850hPa": 5.0}
    # 7 Punkte (Spread 1,3 K + schwacher Wind + Inversion + Modellsicht 3,5 km < 5 km), aber KEIN WW=45, KEIN Umland-Nebel, Sicht >= 1,5 km -> Orange (1)
    k, pts, _ = nebel.bewerte(CFG, om, sicht_km=3.5, code=None, referenz_dunst=False)
    assert pts >= 6 and k == 1
    # Mit Sicht < 1,5 km oder WW=45 -> weiterhin Rot (2); Umland-Dunst allein reicht nicht fuer Rot am Platz
    assert nebel.bewerte(CFG, om, sicht_km=1.2, code=None, referenz_dunst=False)[0] == 2
    assert nebel.bewerte(CFG, om, sicht_km=3.5, code=None, referenz_dunst=True)[0] == 1
    assert nebel.bewerte(CFG, om, sicht_km=3.5, code=45, referenz_dunst=False)[0] == 2


def test_klarer_wintermorgen_bleibt_gruen_mit_nebelhinweis():
    now = datetime(2026, 12, 19, 8, 0, tzinfo=timezone.utc)
    ctx = _ctx_nebel_modell(now, webcam_klar=False, umland_nebel=False)
    for k in ctx["om"]:
        ctx["om"][k]["weather_code"] = 3
        ctx["vis"][k] = rt.Dist([1.0, 2.0, 5.0, 8.0, 9.95], [0.0, 0.0, 0.0, 0.05, 0.05, 0.90])
    b = assess.build(ctx)
    h0 = b["stunden"][0]
    assert h0["level"] == 0
    assert "Nebelgefahr (enger Spread)" in (h0.get("hinweise") or [])


def test_webcam_reference_nutzt_nachbar_sonnenhoehen_bin():
    hist = [{"klarluft": True, "bin": 5, "kante_0": 0.10 + 0.01 * i} for i in range(5)]
    val, n = webcam.reference(hist, 0, 0, 90, 5)
    assert val is not None and n == 5


def test_webcam_1600m_landmarke_belegt_ueber_8_km():
    c = webcam._claim([(0.95, {"name": "Hoehenruecken (1,6 km)", "entfernung_km": 1.6, "bestaetigt": True})], CFG["webcam"])
    assert c["sicht_min_km"] == 8.0 and c["sicht_klasse"] == ">8"



