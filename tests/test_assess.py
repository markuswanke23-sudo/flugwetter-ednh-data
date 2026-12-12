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


def test_nachbarn_aendern_die_stufe_nicht_sondern_geben_einen_hinweis():
    """Fall 08.12.: OVC002-005 + BR an vier Nachbarplaetzen, Modell am Platz sagt 'keine Basis'. Die Stufe folgt dem Modell am Platz;
    der Hinweis nennt die schlecht meldenden Plaetze (Wind ruhig: alle Richtungen)."""
    ctx = make_ctx(NOW)
    for k in ctx["om"]:
        ctx["om"][k]["wind_speed_10m"] = 2
        ctx["om"][k]["dew_point_2m"] = -8                   # trocken: kein Nebelrisiko am Platz
    res = assess.build(ctx)
    assert res["jetzt"]["level"] == 0
    assert res["umland_hinweis"]["text"].startswith("Umland meldet schlechter: ")
    assert set(res["umland_hinweis"]["plaetze"]) >= {"EDJA", "EDMA"}
    assert res["deckel"]["basis_ft"] is None and res["deckel"]["sicht_km"] is None

def test_meldung_am_platz_hat_vorrang_fuer_jetzt_und_naechste_stunde():
    now = datetime(2026, 12, 8, 10, 50, tzinfo=timezone.utc)
    cfg = {**CFG, "platz": {**CFG["platz"], "icao": "EDJA", "lat": 47.989, "lon": 10.239, "elev_m": 633}}
    nebel = [m("EDJA", "1050", 0.4, [("OVC", 200)], "FG", 1, 1)]
    ctx = make_ctx(now, nebel, n=6)
    ctx["cfg"] = cfg
    ctx["obs"] = ml.latest_per_station(nebel, cfg, now.timestamp())
    res = assess.build(ctx)
    assert res["jetzt"]["level"] == 2 and res["stunden"][1]["level"] == 2 and res["stunden"][2]["level"] == 0   # ab +2 h wieder das Modell
    assert res["deckel"]["basis_ft"] == 200

def test_meldungen_anderer_plaetze_veraendern_keinen_wert():
    """Basis, Sicht, Stufe und Chancen bleiben gleich, egal was die Nachbarn melden oder ihre TAF sagen. Nur der Hinweis aendert sich."""
    now = datetime(2026, 12, 8, 10, 50, tzinfo=timezone.utc)
    andere = ("EDJA", "ETSL", "EDMA", "ETHL")
    gut = [m(ic, "1050", 6.2, [], "", 3, 0) for ic in andere]
    schlecht = [m(ic, "1050", 0.4, [("OVC", 200)], "FG", 1, 1) for ic in andere]
    ts = now.timestamp()
    taf = {ic: {"validTimeFrom": ts - 3600, "validTimeTo": ts + 86400,
                "fcsts": [{"timeFrom": ts - 3600, "timeTo": ts + 86400, "visib": "0.3", "clouds": [{"cover": "OVC", "base": 100}]}]} for ic in andere}
    sat = lambda wolke: {"alter_min": 10, "pixel": {"EDNH": {"wolke": False}, "EDJA": {"wolke": wolke, "top_m": 900}}}
    cam = {"tag": True, "sicht_klasse": ">8", "konfidenz": "hoch", "ref_ok": True, "absolut": True, "ziel_km": 8, "alter_min": 4, "blauer_himmel": False}
    for basis_ft in (1800, 9999):
        a = assess.build(make_ctx(now, gut, base_ft=basis_ft, n=8, extra={"webcam": cam, "sat": sat(False)}))
        b = assess.build(make_ctx(now, schlecht, base_ft=basis_ft, n=8, taf=taf, extra={"webcam": cam, "sat": sat(True)}))
        for key in ("stunden", "tage", "deckel"):
            assert a[key] == b[key], key
        assert a["umland_hinweis"] is None and b["umland_hinweis"]["plaetze"]
        assert "umland_korrektur" not in b and not any("angepasst" in h for h in b["stunden"])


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


def test_ohne_nachbar_meldungen_zaehlt_das_modell():
    now = datetime(2026, 12, 8, 10, 50, tzinfo=timezone.utc)
    res = assess.build(make_ctx(now, [], n=4))
    assert res["jetzt"]["level"] == 0 and res["umland_hinweis"] is None

# ---- "Memmingen Nebel / Bad Woerishofen offen"
MEM_FOG = [
    m("EDJA", "1050", 0.5, [("VV", 100)], "FG", 1, 1, "EDJA 101050Z 22003KT 0800 FG VV001 01/01 Q1030"),
    m("ETSL", "1050", 6.2, [("FEW", 4000)], "", 3, 0), m("EDMA", "1050", 6.2, [("SCT", 4500)], "", 3, 0), m("ETHL", "1050", 6.2, [], "", 3, 0),
]


def test_ein_einzelner_schlechter_nachbar_gibt_keinen_hinweis():
    now = datetime(2026, 12, 8, 10, 50, tzinfo=timezone.utc)
    ctx = make_ctx(now, MEM_FOG, n=6)
    for k in ctx["om"]:
        ctx["om"][k]["dew_point_2m"] = -8
    res = assess.build(ctx)
    assert res["jetzt"]["level"] == 0 and res["umland_hinweis"] is None

def test_umgebung_nebel_mit_webcam_und_satellit_ist_gruen_mit_begruendung():
    now = datetime(2026, 12, 8, 10, 50, tzinfo=timezone.utc)
    webcam = {"tag": True, "sicht_klasse": ">8", "konfidenz": "hoch", "ref_ok": True, "absolut": True, "ziel_km": 8, "alter_min": 4, "blauer_himmel": False}
    sat = {"alter_min": 12, "pixel": {"EDNH": {"wolke": False}, "EDJA": {"wolke": True, "top_m": 900}}}
    res = assess.build(make_ctx(now, MEM_FOG, n=6, extra={"webcam": webcam, "sat": sat}))
    j = res["jetzt"]
    assert j["level"] == 0 and j["sicherheit"] in ("wahrscheinlich", "belegt")
    assert any("Webcam" in t for t in j["begruendung"]) and any("Satellit" in t for t in j["begruendung"])
    assert res["vergleich"]["zeile"].startswith("Memmingen: Nebel") and res["vergleich"]["zeile"].endswith("fliegbar")


def test_webcam_klar_belegt_nur_die_sicht_nicht_die_basis():
    now = datetime(2026, 12, 8, 10, 50, tzinfo=timezone.utc)
    webcam = {"tag": True, "sicht_klasse": ">8", "konfidenz": "mittel", "ref_ok": True, "absolut": True, "ziel_km": 8, "alter_min": 4, "blauer_himmel": False}
    res = assess.build(make_ctx(now, MEM_FOG, n=6, extra={"webcam": webcam}))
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
    assert not ev["lokal"]["sicht_besser"]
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
    assert not res["jetzt"]["lokal"]["fuer"]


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
    assert ohne["deckel"]["basis_ft"] is None                    # ohne eigene Meldung: kein Deckel aus den Nachbarn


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


def test_umland_hinweis_nur_aus_luv_oder_nachbarsektor_mit_ankunftszeit():
    import umland
    r = lambda name, km, peil, basis=800, sicht=10.0: {"ic": name, "name": name, "km": km, "peilung": peil, "basis": basis, "sicht": sicht, "dunst": False}
    refs = [r("West", 27, 270), r("Nordwest", 52, 315), r("Ost", 28, 90)]
    h = umland.hinweis(CFG, refs, 0, 270, 10)
    assert h["plaetze"] == ["West", "Nordwest"] and h["text"] == "Umland meldet schlechter: West (Luv, ca. 1,5 h), Nordwest"
    assert umland.hinweis(CFG, refs, 0, 90, 10) is None                          # nur ein Platz im Osten
    assert umland.hinweis(CFG, refs, 0, None, 1)["plaetze"] == ["West", "Ost", "Nordwest"]      # ohne Wind: alle Richtungen
    assert umland.hinweis(CFG, refs, 2, 270, 10) is None                          # Platz selbst schon rot
    assert umland.hinweis(CFG, [r("A", 20, 270, 5000, 4.0), r("B", 30, 260, 5000, 4.5)], 0, 270, 2)["plaetze"] == ["A", "B"]


def test_dunst_am_referenzplatz_zaehlt_nicht_mit():
    """Gewicht 0 in der Konfiguration: Dunst oder Nebel anderswo aendert die Stufe am Platz nicht."""
    now = datetime(2026, 12, 8, 10, 50, tzinfo=timezone.utc)
    ohne = assess.build(make_ctx(now, CLEAR_DAY, n=4))
    mit = assess.build(make_ctx(now, MEM_FOG, n=4))
    assert CFG["platzrunde"]["nebel"]["punkte"]["referenz"] == 0
    assert ohne["stunden"] == mit["stunden"] and ohne["jetzt"]["level"] == 0


def test_sieben_stunden_ausfall_macht_rot_nie_besser():
    ctx = make_ctx()
    erste = assess.build(ctx)
    rot = {h["t"] for h in erste["stunden"] if h["level"] == 2}
    ohne = assess.build({**ctx, "om": {}, "om_stand": None, "rot_vorher": rot})
    assert all(h["level"] in (2, 3, 4) for h in ohne["stunden"])                             # nichts wird gruen oder orange
    assert all(h["level"] == 2 for h in ohne["stunden"] if h["t"] in rot)
    assert any(h["level"] == 4 for h in ohne["stunden"]) and ohne["om_stand"] is None
    assert all(t["stufe"] in (2, 4) for t in ohne["tage"] if t["stunden_tag"])
