"""Quellenmodule: Webcam-Merkmale, Koschmieder, Satelliten-Pixel, DWD-SYNOP-Parser."""
import io
import json
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

import dwdobs
import fixtures as fx
import satellite
import webcam
from fixtures import CFG


def _img(contrast, bright=170):
    """Testbild 1920x1080: Himmel hell/blau, Fernband mit Streifen (Kantenanteil = contrast)."""
    a = np.full((1080, 1920, 3), bright, np.uint8)
    a[40:380, 900:, :] = (120, 160, 220)                 # blauer Himmel
    band = np.tile(np.array([0, 1], np.uint8), (140, 510))[:, :1020]
    a[400:540, 900:1920, :] = (bright + (band[..., None].astype(int) * 2 - 1) * int(contrast)).clip(0, 255).astype(np.uint8)
    return a


def test_kantendichte_sinkt_mit_kontrast():
    lm = webcam.DEFAULT_LANDMARKS
    klar, dunst = webcam.features(_img(40), lm), webcam.features(_img(8), lm)
    assert klar["kante_0"] > 3 * dunst["kante_0"]
    assert webcam.blue_sky(klar)


def test_koschmieder():
    v, vmin = webcam.vis_from_ratio(0.5, 8.0)          # T=0.5 in 8 km -> V = 3.912*8/0.693 = 45 km
    assert round(v) == 45
    v, vmin = webcam.vis_from_ratio(0.05, 8.0)         # T=0.05 -> V = 10.4 km
    assert 10 < v < 11
    v, vmin = webcam.vis_from_ratio(0.01, 4.0)         # sehr truebe -> ~3.4 km
    assert v < 4
    assert webcam.klass(0.5) == "<1" and webcam.klass(3) == "2-5" and webcam.klass(12) == ">8"


def _evaluate(tmp_path, now, bright_fn, landmark_ok, ref_vals):
    lm = json.loads(json.dumps(webcam.DEFAULT_LANDMARKS))
    lm["fern"][0].update({"bestaetigt": landmark_ok, "entfernung_km": 6.0 if landmark_ok else None})
    (tmp_path / CFG["webcam"]["landmarken_datei"]).write_text(json.dumps(lm), encoding="utf-8")
    el = webcam.sun_elevation(now, CFG["platz"]["lat"], CFG["platz"]["lon"])
    hist = [{"t": "2026-12-01T10:00Z", "bin": webcam.sun_bin(el), "sha": f"x{i}", "klarluft": True, "kante_0": v} for i, v in enumerate(ref_vals)]
    (tmp_path / "webcam_features.json").write_text(json.dumps(hist), encoding="utf-8")
    from PIL import Image
    buf = io.BytesIO()
    Image.fromarray(bright_fn()).save(buf, "JPEG", quality=95)
    return webcam.evaluate(CFG, now, str(tmp_path), klarluft=False, fetch_image=lambda wc: (buf.getvalue(), now))


NOON = datetime(2026, 12, 8, 11, 0, tzinfo=timezone.utc)


def test_webcam_nachts_keine_auswertung(tmp_path):
    r = webcam.evaluate(CFG, datetime(2026, 12, 8, 21, 0, tzinfo=timezone.utc), str(tmp_path), False, fetch_image=lambda wc: (_ for _ in ()).throw(AssertionError("kein Abruf")))
    assert r["tag"] is False and "Dunkelheit" in r["hinweis"]


def test_webcam_ohne_referenz_nur_merkmale(tmp_path):
    r = _evaluate(tmp_path, NOON, lambda: _img(30), True, ref_vals=[0.2] * 3)
    assert r["ref_ok"] is False and "sicht_klasse" not in r and r["ref_n"] == 3


def test_webcam_bestaetigte_landmarke_dunst_gibt_klasse(tmp_path):
    klar = webcam.features(_img(40), webcam.DEFAULT_LANDMARKS)["kante_0"]
    r = _evaluate(tmp_path, NOON, lambda: _img(2), True, ref_vals=[klar] * 12)     # Ziel 6 km, Kontrast auf ~5 % -> V ~ 8 km
    assert r["ref_ok"] and r["absolut"] and r["sicht_klasse"] in ("2-5", "5-8")
    r2 = _evaluate(tmp_path, NOON, lambda: _img(8), True, ref_vals=[klar] * 12)    # Kontrast auf 20 % -> V ~ 15 km
    assert r2["sicht_klasse"] == ">8"


def test_webcam_unbestaetigte_landmarke_ist_nie_absolut(tmp_path):
    klar = webcam.features(_img(40), webcam.DEFAULT_LANDMARKS)["kante_0"]
    r = _evaluate(tmp_path, NOON, lambda: _img(40), False, ref_vals=[klar] * 12)
    assert r["ref_ok"] and r["absolut"] is False and "sicht_klasse" not in r


def test_webcam_eingefrorenes_bild(tmp_path):
    klar = webcam.features(_img(40), webcam.DEFAULT_LANDMARKS)["kante_0"]
    _evaluate(tmp_path, NOON, lambda: _img(40), True, ref_vals=[klar] * 12)
    from PIL import Image
    buf = io.BytesIO(); Image.fromarray(_img(40)).save(buf, "JPEG", quality=95)
    import hashlib
    hist = json.loads((tmp_path / "webcam_features.json").read_text())
    hist[-1]["sha"] = hashlib.sha1(buf.getvalue()).hexdigest()[:12]
    (tmp_path / "webcam_features.json").write_text(json.dumps(hist))
    jetzt = NOON + timedelta(minutes=5)                     # zwei Laeufe kurz hintereinander: dasselbe Bild ist normal
    r = webcam.evaluate(CFG, jetzt, str(tmp_path), False, fetch_image=lambda wc: (buf.getvalue(), jetzt))
    assert "unveraendert" not in r.get("hinweis", "") and r["alter_min"] == 0
    assert len(json.loads((tmp_path / "webcam_features.json").read_text())) == len(hist)          # nicht doppelt gemerkt
    spaet = NOON + timedelta(minutes=45)                    # seit 45 min unveraendert: Kamera haengt
    r = webcam.evaluate(CFG, spaet, str(tmp_path), False, fetch_image=lambda wc: (buf.getvalue(), spaet))
    assert "unveraendert" in r["hinweis"]


def test_satellit_pixel():
    lat = np.arange(47.0, 49.0, 0.03)
    lon = np.arange(9.5, 11.5, 0.03)
    cth = np.full((lat.size, lon.size), np.nan)
    opa = np.full_like(cth, np.nan)
    cth[:, lon < 10.4] = 900.0                           # Nebel-/Stratusdecke westlich von 10.4 E (z. B. Memmingen)
    opa[:, lon < 10.4] = 90.0
    mem = satellite.sample(lat, lon, cth, opa, 47.99, 10.24, 1, 20)
    ednh = satellite.sample(lat, lon, cth, opa, 48.01, 10.60, 1, 20)
    assert mem["wolke"] and mem["top_m"] == 900 and not ednh["wolke"] and ednh["top_m"] is None


def test_dwd_parser_nimmt_nur_beobachtungen():
    now = datetime(2026, 12, 8, 18, 50, tzinfo=timezone.utc)
    resp = {"sources": [{"id": 1, "observation_type": "current"}, {"id": 2, "observation_type": "forecast"}],
            "weather": [{"source_id": 1, "timestamp": "2026-12-08T18:00:00+00:00", "temperature": 0.0, "dew_point": -1.0, "visibility": 4000, "wind_speed": 9.0, "cloud_cover": 100},
                        {"source_id": 2, "timestamp": "2026-12-08T19:00:00+00:00", "temperature": 5.0, "dew_point": 0.0, "visibility": 9000},
                        {"source_id": 1, "timestamp": "2026-12-08T19:00:00+00:00", "temperature": None}]}
    st = {"id": "03244", "name": "Memmingen", "rolle": "dup", "elev_m": 614.0}
    o = dwdobs.parse(resp, st, now)
    assert o["vis"] == 4.0 and o["age"] == 50 and o["spread"] == 1.0
    only_fc = {"sources": [{"id": 2, "observation_type": "forecast"}], "weather": resp["weather"]}
    assert dwdobs.parse(only_fc, st, now) is None            # Buchloe/Mindelheim: nur MOSMIX -> kein Messpunkt


def test_dwd_extra_vis_filter():
    d = {"02559": {"vis": 2.0, "age": 40, "km": 38.0, "elev_m": 705.2, "name": "Kempten"},
         "02290": {"vis": 50.0, "age": 40, "km": 39.0, "elev_m": 977.0, "name": "Hohenpeißenberg"}}
    ex = dwdobs.extra_vis(CFG, d)
    assert len(ex) == 1 and ex[0][0] == 2.0 and ex[0][3] == "Kempten"      # Bergstation fliesst nicht ein
    d["02559"]["age"] = 200
    assert dwdobs.extra_vis(CFG, d) == []


def test_feedback_titel():
    import feedback
    assert feedback.parse_title("FB platzrunde=moeglich sicht=>8 basis=>3000") == {"platzrunde": "moeglich", "sicht": ">8", "basis": ">3000"}
    assert feedback.parse_title("FB platzrunde=kaputt") is None
    assert feedback.parse_title("Irgendwas anderes") is None
    assert feedback.parse_title("FB platzrunde=nicht_moeglich sicht=unsinn") == {"platzrunde": "nicht_moeglich"}


# ------------------------------------------------------------------ Lernen
def _agg(n_rot=1, n_gelb=0, vis_cap=0.8, fog=("EDJA",)):
    return {"n": 4, "n_rot": n_rot, "n_gelb": n_gelb, "vis_cap": vis_cap, "fog": list(fog)}


def test_lernen_ohne_wahrheit_bleibt_leer(tmp_path):
    import learn
    now = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)
    g, st = learn.update(CFG, str(tmp_path), now, _agg(), [], True)
    assert g is None and st["mit_wahrheit"] == 0 and st["schnappschuesse"] == 1


def test_lernen_belastbar_erst_ab_min_n_und_anteil(tmp_path):
    import learn
    from datetime import timedelta
    base = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
    fb = []
    g = None
    for i in range(6):                                       # 6 Tage, Umgebung Nebel; EDNH laut Pilot in 5 von 6 offen
        t = base + timedelta(days=i)
        fb.append({"t": webcam.iso(t), "platzrunde": "moeglich" if i != 3 else "nicht_moeglich"})
        g, st = learn.update(CFG, str(tmp_path), t, _agg(), fb, True)
        if i < 4:
            assert g is None                                  # noch n < 5
    assert g and g["ok"] and (g["k"], g["n"]) == (5, 6) and "5 von 6" in g["text"]


def test_lernen_schwacher_anteil_gibt_nichts(tmp_path):
    import learn
    from datetime import timedelta
    base = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
    fb = []
    for i in range(8):
        t = base + timedelta(days=i)
        fb.append({"t": webcam.iso(t), "platzrunde": "moeglich" if i % 2 else "nicht_moeglich"})
        g, st = learn.update(CFG, str(tmp_path), t, _agg(), fb, True)
    assert g is None and st["lagen"]


def test_wahrheit_prioritaet_und_fenster():
    import learn
    t = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)
    fb = [{"t": "2026-12-08T09:30Z", "platzrunde": "nicht_moeglich"}]
    wh = [{"t": "2026-12-08T09:05Z", "sicht_klasse": ">8"}]
    assert learn.truth_at(t, fb, wh, CFG) == "zu"            # Rueckmeldung vor Webcam
    assert learn.truth_at(t, [], wh, CFG) == "offen"
    assert learn.truth_at(t, [{"t": "2026-12-08T11:00Z", "platzrunde": "moeglich"}], [], CFG) is None   # zu weit weg


# ------------------------------------------------------------------ nahes Ziel (Waldrand 635 m)
def test_nahes_ziel_klar_gibt_nur_untergrenze_keine_klasse_ueber_5km():
    r = webcam._claim([(0.95, {"entfernung_km": 0.635, "name": "Waldrand"})], CFG["webcam"])
    assert r["absolut"] and r["nur_untergrenze"] and r["sicht_min_km"] == 3.2
    assert "sicht_klasse" not in r                         # kein Beleg fuer >= 5 km


def test_nahes_ziel_stark_geschwaecht_gibt_schlechte_klasse():
    r = webcam._claim([(0.05, {"entfernung_km": 0.635})], CFG["webcam"])       # T=0.05 -> V ~ 0.83 km
    assert r["sicht_klasse"] == "<1" and not r["nur_untergrenze"]
    r = webcam._claim([(0.3, {"entfernung_km": 0.635})], CFG["webcam"])        # V ~ 2.1 km
    assert r["sicht_klasse"] == "2-5" and r["sicht_min_km"] < 3.2


def test_fernes_ziel_darf_hohe_klasse_belegen():
    r = webcam._claim([(0.95, {"entfernung_km": 6.0})], CFG["webcam"])
    assert r["nur_untergrenze"] and r["sicht_klasse"] == ">8"                  # v_rel = 30 km


def test_untergrenze_hebt_deckel_nur_bis_zur_untergrenze():
    import assess
    from datetime import datetime, timezone
    now = datetime(2026, 12, 8, 10, 50, tzinfo=timezone.utc)
    allfog = [fx.m(ic, "1050", 0.4, [("OVC", 100)], "FG", 1, 1) for ic in ("EDJA", "ETSL", "EDMA", "ETHL")]
    modellnebel = (1.0, 0, 0, 0, 0, 0)                                          # Modell am Platz: Sicht unter 1 km
    base = assess.build(fx.make_ctx(now, allfog, n=4, vis_p=modellnebel))
    wc = {"tag": True, "ref_ok": True, "absolut": True, "nur_untergrenze": True, "sicht_min_km": 3.2, "ziel_km": 0.635, "ziel_name": "Waldrand", "alter_min": 3}
    mit = assess.build(fx.make_ctx(now, allfog, n=4, vis_p=modellnebel, extra={"webcam": wc}))
    assert base["jetzt"]["level"] == 2
    assert mit["jetzt"]["level"] != 0                                           # nie Gruen durch die Untergrenze allein


def test_metar_ohne_wolkenangabe_ist_nicht_wolkenlos():
    import learn
    import metarlib as ml
    import rating as rt
    from fwconfig import NONE_FT
    cfg = CFG
    now = 1_800_000_000
    def roh(ic, raw, clouds=(), alt_min=10, **kw):
        return {"icaoId": ic, "obsTime": now - alt_min * 60, "rawOb": raw, "visib": "6+", "clouds": list(clouds), **kw}
    def obs(*a, **kw):
        return ml.normalize_metar(roh(*a, **kw), cfg, now)
    kopf = "METAR {} 120720Z AUTO 26010KT 9999 "
    ohne = obs("ETSL", kopf.format("ETSL") + "// ////// 01/M02 Q1019 ///")
    hoehe_fehlt = obs("ETHA", kopf.format("ETHA") + "BKN/// 01/M02 Q1019", [{"cover": "BKN", "base": None}])
    teil = obs("EDMA", kopf.format("EDMA") + "//////CB OVC008 01/M02 Q1019", [{"cover": "OVC", "base": 800}])
    assert ohne["base"] is None and ohne["base_agl"] is None and hoehe_fehlt["base"] is None
    assert teil["base_agl"] == 800
    for angabe in ("NCD", "NSC", "SKC"):                                      # gueltige Angaben: keine Wolkenuntergrenze
        assert obs("EDJA", kopf.format("EDJA") + angabe + " 01/M02 Q1019")["base"] == NONE_FT
    leer = obs("EDJA", kopf.format("EDJA") + "NCD 01/M02 Q1019")

    # Umgebung: Wolken neutral (weder gut noch schlecht), Sicht zaehlt weiter
    agg = ml.aggregate([ohne, leer], cfg)
    assert agg["base_min"] == 5000 and agg["n"] == 2 and list(agg["stufen"]) == ["EDJA"] and agg["vis_min"] is not None
    nur = ml.aggregate([ohne, hoehe_fehlt], cfg)
    assert nur["base_min"] is None and nur["base_median"] is None and nur["base_worst2"] is None and not nur["stufen"]
    assert nur["vis_median"] is not None and learn.umgebung_zustand(nur, cfg) is None
    assert learn.umgebung_zustand(agg, cfg) == "gut"
    trueb = ml.normalize_metar({**roh("ETSL", kopf.format("ETSL") + "////// 01/M02 Q1019"), "visib": 0.5}, cfg, now)
    assert list(ml.aggregate([trueb], cfg)["stufen"].values()) == [2]          # schlechte Sicht zaehlt auch ohne Wolken

    # Trend: eine fehlende Wolkenangabe ist keine Besserung
    tief = roh("ETSL", kopf.format("ETSL") + "OVC003 01/M02 Q1019", [{"cover": "OVC", "base": 300}], alt_min=130)
    jetzt = roh("ETSL", kopf.format("ETSL") + "////// 01/M02 Q1019", alt_min=10)
    assert ml.obs_trend([tief, jetzt], cfg, now) == 0

    # Wind zaehlt weiter
    boeig = obs("ETSL", "METAR ETSL 120720Z AUTO 35020G30KT 9999 // ////// 01/M02 Q1019", wdir=350, wspd=20, wgst=30)
    assert rt.wind_probs(cfg, 5, 8, 260)[2] == 0
    assert rt.wind_probs(cfg, 5, 8, 260, obs=[boeig])[2] == 2
