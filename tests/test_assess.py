"""Nowcast und Gesamtbewertung: der Fall vom 08.12.2026, 'Umgebung Nebel / EDNH offen', Nacht, Modell-Wächter-Faelle."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import assess
import metarlib as ml
import fixtures as fx
from fixtures import CFG, CLEAR_DAY, NOW, make_ctx, m
from fwutil import floor_hour, iso


def levels(res, n=8):
    return [h["level"] for h in res["stunden"][:n]]


def test_heute_alle_vier_plaetze_ovc_br_nicht_gruen():
    """OVC002-005 + BR an allen vier Nachbarplaetzen; Modell sagt faelschlich 'keine Basis' und Sicht >10 km (heutiger Fall)."""
    res = assess.build(make_ctx(NOW))
    assert res["jetzt"]["level"] != 0
    assert res["jetzt"]["level"] == 2                       # alle Plaetze rot -> rot, nicht nur gelb
    # Deckel haelt mehrere Stunden, ein Sprung auf Gruen in der ersten Stunde ist ausgeschlossen
    assert all(h["level"] != 0 for h in res["stunden"][:4])
    assert res["deckel"]["basis_ft"] is not None and res["deckel"]["basis_ft"] < 500


def test_deckel_steigt_nur_allmaehlich():
    res = assess.build(make_ctx(NOW, n=16))
    p = [h["p_gruen"] for h in res["stunden"][:12] if h["nacht"] == "tag"]
    assert p == sorted(p)                                   # nie sprunghaft fallend, steigt monoton
    first_green = next((h["lead_h"] for h in res["stunden"] if h["level"] == 0), None)
    assert first_green is None or first_green >= 4          # nicht vor Haltezeit + Rampe


def test_wuechter_greift_auch_wenn_modell_jetzt_schon_zu_gut_ist():
    """Review Nr. 1/2: Modell jetzt ueber 1000 ft -> der alte Waechter deckelte nichts. Jetzt: Deckel immer aktiv."""
    ctx = make_ctx(NOW, base_ft=2500)
    res = assess.build(ctx)
    assert res["jetzt"]["level"] == 2
    assert res["stunden"][1]["level"] == 2


def test_beobachtung_gut_modell_nebel_setzt_ein_bleibt_rot():
    """Review Nr. 8: Abendnebel setzt ein (Modell <1 km in +1 h), Beobachtung jetzt 10 km: nie 'zu gut' mischen."""
    now = datetime(2026, 12, 8, 15, 30, tzinfo=timezone.utc)
    good = [m(ic, "1520", 6.2, [("FEW", 4000)], "", 2, 0) for ic in ("EDJA", "ETSL", "EDMA", "ETHL")]
    ctx = make_ctx(now, good, base_ft=9999, vis_p=lambda i: (0, 0, 0, 0, 0, 1.0) if i == 0 else (1.0, 0, 0, 0, 0, 0), n=6)
    res = assess.build(ctx)
    assert res["stunden"][1]["level"] == 2
    assert res["stunden"][1]["p_gruen"] <= 0.05


def test_offen_belegt_wenn_alle_gut():
    now = datetime(2026, 12, 8, 10, 50, tzinfo=timezone.utc)
    ctx = make_ctx(now, CLEAR_DAY, n=4)
    res = assess.build(ctx)
    assert res["jetzt"]["level"] == 0
    assert res["jetzt"]["sicherheit"] in ("belegt", "wahrscheinlich")


def test_nacht_ist_nie_gruen():
    now = datetime(2026, 12, 8, 19, 30, tzinfo=timezone.utc)
    ctx = make_ctx(now, [m(ic, "1920", 6.2, [], "", 1, 0) for ic in ("EDJA", "ETSL", "EDMA", "ETHL")], n=6)
    res = assess.build(ctx)
    assert res["jetzt"]["level"] == 3 and all(h["level"] == 3 for h in res["stunden"])


def test_ecet_stunde_wird_nicht_als_tag_gezaehlt():
    """Review Nr. 11: ECET 16:01Z, die Stunde 16-17Z ist Teilstunde (max. gelb), 15-16Z noch Tag."""
    now = datetime(2026, 12, 8, 14, 10, tzinfo=timezone.utc)
    ctx = make_ctx(now, [m(ic, "1350", 6.2, [("FEW", 4000)], "", 4, 0) for ic in ("EDJA", "ETSL", "EDMA", "ETHL")], n=5)
    res = assess.build(ctx)
    by = {h["t"][11:13]: h for h in res["stunden"]}
    assert by["15"]["nacht"] == "tag" and by["16"]["nacht"] == "teil" and by["17"]["nacht"] == "dunkel"
    assert by["16"]["level"] == 1 and by["17"]["level"] == 3


def test_fehlende_modelldaten_gelb_nie_gruen():
    """Review Nr. 5/10: kein ICON-D2 -> 'Basis unbekannt' = gelb"""
    now = datetime(2026, 12, 8, 10, 50, tzinfo=timezone.utc)
    ctx = make_ctx(now, CLEAR_DAY, n=4)
    ctx["model"]["base"] = {k: None for k in ctx["model"]["base"]}
    res = assess.build(ctx) if ctx["model"]["base"] else None
    assert res["jetzt"]["level"] == 1
    assert any("Basis unbekannt" in g["text"] for g in res["jetzt"]["grund"])


def test_veraltete_modelldaten_nie_gruen():
    now = datetime(2026, 12, 8, 10, 50, tzinfo=timezone.utc)
    res = assess.build(make_ctx(now, CLEAR_DAY, n=4, age_model_h=9))
    assert res["jetzt"]["level"] == 1 and res["jetzt"]["sicherheit"] == "unklar"


def test_keine_metar_nie_gruen_in_den_ersten_stunden():
    now = datetime(2026, 12, 8, 10, 50, tzinfo=timezone.utc)
    res = assess.build(make_ctx(now, [], n=4))
    assert res["jetzt"]["level"] == 1


# ---- "Memmingen Nebel / Bad Woerishofen offen"
MEM_FOG = [
    m("EDJA", "1050", 0.5, [("VV", 100)], "FG", 1, 1, "EDJA 101050Z 22003KT 0800 FG VV001 01/01 Q1030"),
    m("ETSL", "1050", 6.2, [("FEW", 4000)], "", 3, 0), m("EDMA", "1050", 6.2, [("SCT", 4500)], "", 3, 0), m("ETHL", "1050", 6.2, [], "", 3, 0),
]


def test_umgebung_nebel_ohne_evidenz_ist_nie_gruen_sondern_gelb_unklar():
    now = datetime(2026, 12, 8, 10, 50, tzinfo=timezone.utc)
    res = assess.build(make_ctx(now, MEM_FOG, n=6))
    assert res["jetzt"]["level"] == 1
    assert res["jetzt"]["sicherheit"] in ("unklar", "wahrscheinlich")
    assert "eingeschränkt fliegbar (unsicher)" in res["vergleich"]["zeile"] and "Memmingen" in res["vergleich"]["zeile"]


def test_umgebung_nebel_mit_webcam_und_satellit_ist_gruen_mit_begruendung():
    now = datetime(2026, 12, 8, 10, 50, tzinfo=timezone.utc)
    webcam = {"tag": True, "sicht_klasse": ">8", "konfidenz": "hoch", "ref_ok": True, "absolut": True, "ziel_km": 8, "alter_min": 4, "blauer_himmel": False}
    sat = {"alter_min": 12, "pixel": {"EDNH": {"wolke": False}, "EDJA": {"wolke": True, "top_m": 900}}}
    res = assess.build(make_ctx(now, MEM_FOG, n=6, extra={"webcam": webcam, "sat": sat}))
    j = res["jetzt"]
    assert j["level"] == 0 and j["sicherheit"] in ("wahrscheinlich", "belegt")
    assert any("Webcam" in t for t in j["begruendung"]) and any("Satellit" in t for t in j["begruendung"])
    assert res["vergleich"]["zeile"].startswith("Memmingen: Nebel") and res["vergleich"]["zeile"].endswith("fliegbar")


def test_nur_webcam_klar_reicht_nicht_fuer_die_basis():
    """Webcam allein hebt den Sichtdeckel, aber nicht den Basisdeckel (Hochnebel unter 1000 ft waere denkbar)."""
    now = datetime(2026, 12, 8, 10, 50, tzinfo=timezone.utc)
    fog = [m("EDJA", "1050", 0.5, [("OVC", 100)], "FG", 1, 1), m("ETSL", "1050", 6.2, [("FEW", 4000)]), m("EDMA", "1050", 6.2, []), m("ETHL", "1050", 6.2, [])]
    webcam = {"tag": True, "sicht_klasse": ">8", "konfidenz": "mittel", "ref_ok": True, "absolut": True, "ziel_km": 8, "alter_min": 4, "blauer_himmel": False}
    res = assess.build(make_ctx(now, fog, n=6, extra={"webcam": webcam}))
    assert res["jetzt"]["level"] != 0
    assert res["deckel"]["sicht_aufgehoben"] and not res["deckel"]["basis_aufgehoben"]


def test_webcam_sagt_nebel_obwohl_nachbarn_gut_kein_gruen():
    now = datetime(2026, 12, 8, 10, 50, tzinfo=timezone.utc)
    webcam = {"tag": True, "sicht_klasse": "<1", "konfidenz": "hoch", "ref_ok": True, "absolut": True, "ziel_km": 8, "alter_min": 3}
    res = assess.build(make_ctx(now, CLEAR_DAY, n=4, extra={"webcam": webcam}))
    assert res["jetzt"]["level"] == 2


def test_widerspruch_lokaler_quellen_gelb():
    now = datetime(2026, 12, 8, 10, 50, tzinfo=timezone.utc)
    webcam = {"tag": True, "sicht_klasse": ">8", "konfidenz": "hoch", "ref_ok": True, "absolut": True, "ziel_km": 8, "alter_min": 3}
    sat = {"alter_min": 10, "pixel": {"EDNH": {"wolke": True, "top_m": 1200}}}
    res = assess.build(make_ctx(now, CLEAR_DAY, n=4, extra={"webcam": webcam, "sat": sat}))
    assert res["jetzt"]["level"] in (1, 2)


def test_feedback_nicht_moeglich_gewinnt():
    now = datetime(2026, 12, 8, 10, 50, tzinfo=timezone.utc)
    fb = [{"t": iso(now - timedelta(minutes=20)), "platzrunde": "nicht_moeglich"}]
    res = assess.build(make_ctx(now, CLEAR_DAY, n=4, extra={"feedback": fb}))
    assert res["jetzt"]["level"] == 2


def test_fenster_bleibt_zwischen_bcmt_und_ecet():
    now = datetime(2026, 12, 9, 5, 0, tzinfo=timezone.utc)
    good = [m(ic, "0450", 6.2, [("FEW", 4000)], "", 1, -3, day=9) for ic in ("EDJA", "ETSL", "EDMA", "ETHL")]
    res = assess.build(make_ctx(now, good, n=14))
    w = res["tage"][0]["gruen"]
    assert w is not None
    # BCMT ~06:20Z, ECET ~16:01Z: das Fenster beginnt fruehestens 07:00Z und endet spaetestens 16:00Z
    assert w["von"][11:16] >= "07:00" and w["bis"][11:16] <= "16:00"


def test_hoehenumrechnung_zaehlt():
    """EDMA OVC005 (500 ft AGL, 157 m tiefer): EDNH liegt in der Wolke (Basis 0), nicht 500 ft."""
    import metarlib as ml
    o = ml.latest_per_station([m("EDMA", "0750", 4.97, [("OVC", 500)])], CFG, NOW.timestamp())[0]
    assert o["base"] == 0
    o2 = ml.latest_per_station([m("ETSL", "0720", 3.73, [("OVC", 400)])], CFG, NOW.timestamp())[0]
    assert 150 <= o2["base"] <= 220


def test_webcam_relativ_ohne_landmarke_zaehlt_nie_als_beleg():
    now = datetime(2026, 12, 8, 10, 50, tzinfo=timezone.utc)
    webcam = {"tag": True, "ref_ok": True, "absolut": False, "verhaeltnis": 0.95, "alter_min": 3, "blauer_himmel": False}
    res = assess.build(make_ctx(now, MEM_FOG, n=6, extra={"webcam": webcam}))
    ev = res["jetzt"]
    assert ev["level"] != 0
    assert any("Landmarke unbestätigt" in n for n in ev["begruendung"] + ev.get("begruendung_gegen", []) + res["vergleich"].get("hinweise", []))


def test_webcam_relativ_sehr_kontrastarm_deckelt_sicht():
    now = datetime(2026, 12, 8, 10, 50, tzinfo=timezone.utc)
    webcam = {"tag": True, "ref_ok": True, "absolut": False, "verhaeltnis": 0.1, "sicht_klasse": "<2", "konfidenz": "niedrig", "alter_min": 3}
    res = assess.build(make_ctx(now, CLEAR_DAY, n=4, extra={"webcam": webcam}))
    assert res["jetzt"]["level"] != 0
    assert res["jetzt"]["deckel_sicht_km"] <= 2.0


def test_webcam_bild_zu_alt_wird_nicht_benutzt():
    now = datetime(2026, 12, 8, 10, 50, tzinfo=timezone.utc)
    webcam = {"tag": True, "sicht_klasse": ">8", "absolut": True, "ziel_km": 8, "ref_ok": True, "alter_min": 120, "blauer_himmel": True}
    res = assess.build(make_ctx(now, MEM_FOG, n=6, extra={"webcam": webcam}))
    assert res["jetzt"]["level"] != 0


def test_stunde_hat_einzelwahrscheinlichkeiten():
    now = datetime(2026, 12, 8, 10, 50, tzinfo=timezone.utc)
    res = assess.build(make_ctx(now, CLEAR_DAY, n=4))
    tag = [h for h in res["stunden"] if h["nacht"] == "tag"][0]
    for k in ("p_basis_ok", "p_sicht_ok", "p_wind_ok", "p_gruen", "basis_klasse", "sicht_klasse"):
        assert k in tag and tag[k] is not None
    assert tag["p_gruen"] <= min(tag["p_basis_ok"], tag["p_sicht_ok"], tag["p_wind_ok"]) + 0.051     # Rundung ab +3 h: 10-%-Schritte


# ------------------------------------------------------------------ Nahbereich-Ring (10 km)
def test_ring_luv_tief_ist_konflikt():
    r = assess.ring_check([9999, 9999, 9999, 400], 270, 6, CFG)          # Wind aus W, Westpunkt tief
    assert "Luv (W" in r["konflikt"] and r["uebungsraum"] == "eingeschränkt"
    r = assess.ring_check([400, 9999, 9999, 9999], 270, 6, CFG)          # tief im Norden, Wind aus W: kein Luv-Konflikt
    assert r["konflikt"] is None and r["luv"] == "W"


def test_ring_zwei_tiefe_punkte_sind_fragil_und_uebungsraum_nicht_frei():
    r = assess.ring_check([400, 600, 9999, 9999], None, None, CFG)
    assert "fragil" in r["konflikt"] and r["uebungsraum"] == "nicht frei"


def test_ring_frei():
    r = assess.ring_check([9999, 3000, 9999, 2500], 90, 5, CFG)
    assert r["konflikt"] is None and r["uebungsraum"] == "frei"


def test_ring_macht_gruene_stunde_unklar():
    now = datetime(2026, 12, 8, 10, 50, tzinfo=timezone.utc)
    ctx = make_ctx(now, CLEAR_DAY, n=4)
    ohne = assess.build(ctx)
    tag = [h for h in ohne["stunden"] if h["nacht"] == "tag" and h["lead_h"] <= 4]
    assert tag, "Testannahme: Tagesstunden vorhanden"
    ctx2 = make_ctx(now, CLEAR_DAY, n=4)
    ctx2["model"]["ring"] = {h["t"]: [400, 500, 9999, 9999] for h in ohne["stunden"]}
    mit = assess.build(ctx2)
    for a, b in zip(ohne["stunden"][:5], mit["stunden"][:5]):
        if b["nacht"] == "tag":
            assert b["level"] >= a["level"]
            assert b["level"] >= 1 and b["sicherheit"] == "unklar" or b["level"] == 2


def test_modus_nvfr_bewertet_abend_bis_23_uhr_und_edja():
    """NVFR (EDJA): Stunden nach ECET bis 23 Uhr Ortszeit sind aktiv ('nvfr'), ab 23 Uhr Nachtflugverbot."""
    now = datetime(2026, 12, 9, 15, 0, tzinfo=timezone.utc)  # 16:00 Berlin (vor ECET ~17:01 Berlin)
    good = [m(ic, "1450", 6.2, [("FEW", 4000)], "", 2, -1, day=9) for ic in ("EDJA", "ETSL", "EDMA", "ETHL")]
    ctx = make_ctx(now, good, base_ft=5000, n=10)
    nvfr = assess.build_mode(ctx, "nvfr")
    by_hr = {int(h["t"][11:13]): h for h in nvfr["stunden"]}  # UTC; +1 = Berlin im Dez
    assert by_hr[15]["nacht"] == "tag_ausserhalb" and by_hr[15]["level"] == 3
    assert by_hr[18]["nacht"] == "nvfr" and by_hr[18]["level"] == 0   # 19:00 Berlin: fliegbar
    assert by_hr[22]["nacht"] == "nachtflugverbot" and by_hr[22]["level"] == 3  # 23:00 Berlin: Nachtflugverbot
    assert nvfr["tage"][0]["gruen"] is not None


def test_modus_nvfr_nutzt_das_eigene_metar_des_nvfr_platzes():
    """Rueckfall (ohne Plaetze-Lauf): Hauptplatz EDNH, NVFR in EDJA -> die Meldung aus EDJA zaehlt, nicht die Nachbarn."""
    now = datetime(2026, 12, 9, 17, 0, tzinfo=timezone.utc)
    tief = [m(ic, "1650", 6.2, [("OVC", 700)], "", 2, -1, day=9) for ic in ("ETSL", "EDMA", "ETHL")]
    frei = m("EDJA", "1650", 6.2, [("BKN", 4000)], "", 2, -1, day=9)
    mit = assess.build_mode(make_ctx(now, tief + [frei], base_ft=5000, n=6), "nvfr")
    assert mit["deckel"]["basis_ft"] == 4000                     # AGL in EDJA, unveraendert
    ohne = assess.build_mode(make_ctx(now, tief, base_ft=5000, n=6), "nvfr")
    assert ohne["deckel"]["basis_ft"] < 1500                     # ohne eigene Meldung: Nachbarn


def test_abgelaufenes_taf_zaehlt_nicht():
    """Kommt kein neues TAF, liefert der Dienst noch das alte: ausserhalb der Gueltigkeit darf es nichts mehr bewirken."""
    import metarlib as ml
    taf = {"validTimeFrom": 1000, "validTimeTo": 5000, "fcsts": [{"timeFrom": 1000, "timeTo": 5000, "visib": "1", "clouds": [{"cover": "OVC", "base": 300}]}]}
    assert ml.taf_state(taf, 2000)["base"] < 1000
    assert ml.taf_state(taf, 5000) is None and ml.taf_state(taf, 90000) is None and ml.taf_state(taf, 500) is None
    assert ml.taf_abgelaufen(taf, 5000) and not ml.taf_abgelaufen(taf, 4999)
    ohne = {"fcsts": taf["fcsts"]}
    assert ml.taf_state(ohne, 2000) is not None and ml.taf_state(ohne, 6000) is None


def test_ensemble_zaehlt_erst_ab_morgen():
    """Alle Laeufe weit ueber der Grenze: heute aendert das nichts, ab morgen wird die Stunde rot."""
    ruhig = make_ctx(NOW, CLEAR_DAY, n=48)
    mit = make_ctx(NOW, CLEAR_DAY, n=48)
    mit["ens"] = {k: [(25, 35, 260)] * 20 for k in mit["om"]}
    a, b = assess.build(ruhig), assess.build(mit)
    assert a["ensemble"] == {"ok": False} and b["ensemble"] == {"ok": True}
    heute = NOW.astimezone(ZoneInfo("Europe/Berlin")).date()
    morgen_geprueft = 0
    for x, y in zip(a["stunden"], b["stunden"]):
        if datetime.fromisoformat(x["t"].replace("Z", "+00:00")).astimezone(ZoneInfo("Europe/Berlin")).date() == heute:
            assert (x["level"], x["p_nicht_rot"], x["sicherheit"]) == (y["level"], y["p_nicht_rot"], y["sicherheit"])
        elif y["level"] < 3:
            assert y["level"] == 2 and y["p_nicht_rot"] < (x["p_nicht_rot"] or 1)
            morgen_geprueft += 1
    assert morgen_geprueft


def test_deckel_einzelner_ferner_platz_zieht_nicht_allein_herunter():
    d = ml.basis_deckel
    nah, fern = 27.0, 53.0
    assert d([(1000, fern, 1), (5000, nah, 1), (2000, fern, 1)], 40) == 2000      # Augsburg allein tief: zaehlt nicht
    assert d([(1000, fern, 1), (1200, fern, 1), (5000, nah, 1)], 40) == 1200      # zwei Plaetze melden tief: gilt
    assert d([(1000, nah, 1), (5000, fern, 1)], 40) == 1000                       # naher Platz: gilt allein
    assert d([(800, fern, 1)], 40) == 800 and d([], 40) is None                   # einzige Meldung zaehlt
    assert d([(1000, fern, 1), (5000, nah, 1)], None) == 1000


def test_deckel_fuer_ednh_nur_aus_etsl_und_etha():
    o = lambda ic, km, base, vis=10.0: {"ic": ic, "km": km, "base": base, "vis": vis, "gewicht": 1.0, "in_filter": True, "fog": False}
    cfg = {**CFG, "platz": {"icao": "EDNH"}, "nowcast": {**CFG["nowcast"], "deckel_plaetze": {"EDNH": ["ETSL", "ETHA"]}}}
    a = ml.aggregate([o("EDJA", 27, 600, 1.0), o("EDMA", 52, 800), o("ETSL", 28, None), o("ETHA", 28, None)], cfg)
    assert a["base_cap"] is None and a["vis_cap"] == 10.0             # ETSL/ETHA ohne Wolken: Modell gilt
    a = ml.aggregate([o("EDJA", 27, 5000), o("ETHA", 28, 900, 3.0)], cfg)
    assert a["base_cap"] == 900 and a["vis_cap"] == 3.0


def test_ortsregel_ednh_steht_in_der_konfiguration():
    import fwconfig
    assert fwconfig.load()["nowcast"]["deckel_plaetze"] == {"EDNH": ["ETSL", "ETHA"]}
