import copy
from datetime import datetime, timedelta, timezone

import assess
import pytest
import rating as rt
from fixtures import CFG, CAL_EDGES, NOW
from fwutil import floor_hour


def test_dist_p_ge_interpolates():
    d = rt.Dist([1, 2, 5, 8, 9.95], [0, 1.0, 0, 0, 0, 0])      # alles in Klasse 1-2 km
    assert d.p_ge(1.0) == pytest.approx(1.0)
    assert d.p_ge(1.5) == pytest.approx(0.5)
    assert d.p_ge(2.0) == pytest.approx(0.0)


def test_dist_cap_collapses_mass_to_cap():
    d = rt.Dist(CAL_EDGES, [0, 0, 0, 0, 0, 1.0])                # >10 km
    c = d.cap(2.2)
    assert c.p_ge(5.0) == 0.0
    assert c.p_ge(2.2) == pytest.approx(1.0)                    # Punktmasse genau bei 2,2
    assert c.p_ge(2.3) == 0.0
    assert c.total() == pytest.approx(1.0)


def test_dist_cap_never_raises():
    d = rt.Dist(CAL_EDGES, [1.0, 0, 0, 0, 0, 0])                # <1 km
    c = d.cap(8.0)
    assert c.p_ge(1.0) == 0.0


def test_dist_from_samples_and_quantile():
    d = rt.Dist.from_samples([300] * 5 + [9999] * 4, [500, 1000, 1500, 2000, 3000])
    assert d.p_ge(1500) == pytest.approx(4 / 9)
    assert d.quantile(0.25) < 500


def test_wind_probs_deterministic():
    pg, pn, lvl, xw, g, _ = rt.wind_probs(CFG, 5, 8, 260)
    assert (pg, pn, lvl) == (1.0, 1.0, 0)
    pg, pn, lvl, *_ = rt.wind_probs(CFG, 20, 30, 170)           # Boeen 30 kt > 22
    assert lvl == 2 and pn == 0.0


def _hour(lead, level_p=(1, 1), night="tag", **kw):
    t = datetime(2026, 12, 8, 10, tzinfo=timezone.utc) + timedelta(hours=lead)
    base = rt.Dist.from_samples([level_p[0]] * 9, CFG["klassen"]["basis_ft"])
    vis = rt.Dist(CAL_EDGES, [0, 0, 0, 0, 0, 1.0])
    return {"t": t, "lead": lead, "base": base, "vis": vis, "wind": (1.0, 1.0, 0, 3, 8), "pp": 0, "night": night, "konflikt": [], "blocker": [], **kw}


def test_green_only_with_high_probability():
    r = rt.rate_hour(CFG, _hour(0, (3500, 0)))
    assert r["level"] == 0 and r["sicherheit"] in ("wahrscheinlich", "belegt")


def test_night_is_never_green():
    assert rt.rate_hour(CFG, _hour(5, (3500, 0), night="dunkel"))["level"] == 3


def test_partial_hour_capped_at_yellow():
    r = rt.rate_hour(CFG, _hour(5, (3500, 0), night="teil"))
    assert r["level"] == 1


def test_missing_base_is_yellow_not_green():
    h = _hour(0, (3500, 0))
    h["base"] = None
    r = rt.rate_hour(CFG, h)
    assert r["level"] == 1 and any("Basis unbekannt" in g["text"] for g in r["grund"])


def test_conflict_is_never_green():
    r = rt.rate_hour(CFG, _hour(0, (3500, 0), konflikt=["Webcam widerspricht"]))
    assert r["level"] == 1 and r["sicherheit"] == "unklar"


def test_low_base_is_red():
    r = rt.rate_hour(CFG, _hour(0, (300, 0)))
    assert r["level"] == 2


def test_base_1000_to_1500_is_yellow():
    r = rt.rate_hour(CFG, _hour(0, (1200, 0)))
    assert r["level"] == 1


def test_probabilities_rounded_beyond_3h():
    r = rt.rate_hour(CFG, _hour(6, (3500, 0)))
    assert round(r["p_gruen"] * 10, 6) == round(r["p_gruen"] * 10)      # Zehnerschritte
    assert "basis_ft" not in r and "sicht_km" not in r                   # keine Einzelwerte ab +3 h


def test_windows_only_full_hours_inside_day():
    now = datetime(2026, 12, 8, 6, 0, tzinfo=timezone.utc)
    hs = []
    for lead in range(0, 14):
        h = rt.rate_hour(CFG, _hour(lead - 4, (3500, 0)))                # t ab 06:00Z
        t = datetime(2026, 12, 8, 6, tzinfo=timezone.utc) + timedelta(hours=lead)
        h["_t"] = t
        h["nacht"] = "dunkel" if t.hour < 6 or t.hour >= 16 else "teil" if t.hour in (6, 16) else "tag"
        if h["nacht"] == "teil":
            h["level"] = max(h["level"], 1)
        hs.append(h)
    w = rt.compute_windows(hs, now, CFG)[0]
    assert w["gruen"] and w["gruen"]["von"].endswith("07:00Z") and w["gruen"]["bis"].endswith("16:00Z")
    assert w["gruen"]["stunden"] == 9
    # die Teilstunde 06-07 zaehlt nur fuers Gelb (nicht rot), nie fuers Gruen
    assert w["n_gruen"] == 9


def test_basis_klassen_ueber_3000_ft():
    """Oberhalb 3000 ft gibt es Bereiche statt nur '>3000'; Einzelwert (gerundet) nur bis 3000 ft."""
    assert rt.base_klasse(2500, CFG) == "2000–3000"
    assert rt.base_klasse(3500, CFG) == "3000–4000"
    assert rt.base_klasse(4500, CFG) == "4000–5000"
    assert rt.base_klasse(6000, CFG) == ">5000"
    assert rt.base_klasse(9999, CFG) == ">5000"
    assert CFG["klassen"]["basis_genau_bis_ft"] == 5000


def _lauf(n_ueber, boe_ueber=27, richtung=263):
    """50 Ensemble-Laeufe, n_ueber davon mit boe_ueber Boeen aus richtung, der Rest ruhig entlang der Piste"""
    return [(boe_ueber - 6, boe_ueber, richtung)] * n_ueber + [(8, 12, 263)] * (50 - n_ueber)


def _stunde(wind, lead=20):
    base = rt.Dist.from_samples([3500] * 9, CFG["klassen"]["basis_ft"])
    vis = rt.Dist(CAL_EDGES, [0, 0, 0, 0, 0, 1.0])
    return rt.rate_hour(CFG, {"t": datetime(2026, 12, 12, 12, tzinfo=timezone.utc), "lead": lead, "base": base, "vis": vis,
                              "wind": wind, "pp": 0, "night": "tag", "konflikt": [], "blocker": []})


def test_ensemble_40_prozent_rot_senkt_nur_die_chance():
    w = rt.wind_probs(CFG, 10, 15, 263, _lauf(20))
    assert w[2] == 0 and w[1] == pytest.approx(0.6)                         # Chance x (1 - 1,0 * 0,4)
    r = _stunde(w)
    assert r["level"] == 0 and r["p_nicht_rot"] == pytest.approx(0.6) and r["chance_basis"] == 1.0
    assert (r["ens_p_gelb"], r["ens_p_rot"]) == (0.4, 0.4)
    assert not [g for g in r["grund"] if g["art"] == "ens"]                 # unter der Statusschwelle nur im Tooltip
    assert r["ens_text"] == "40 % der Ensemble-Mitglieder über der Rotgrenze (Seitenwind/Böen)"


def test_ensemble_status_ab_der_haelfte():
    assert rt.wind_probs(CFG, 10, 15, 263, _lauf(24))[2] == 0
    assert rt.wind_probs(CFG, 10, 15, 263, _lauf(25))[2] == 2
    w = rt.wind_probs(CFG, 10, 15, 263, _lauf(25, 22))                      # nur ueber "gut": gelb
    assert w[2] == 1 and w[1] == 1.0
    rot = _stunde(rt.wind_probs(CFG, 10, 15, 263, _lauf(30)))
    assert rot["level"] == 2 and rot["p_nicht_rot"] == pytest.approx(0.4)
    assert [g["text"] for g in rot["grund"]] == ["60 % der Ensemble-Mitglieder über der Rotgrenze (Seitenwind/Böen)"]
    gelb = _stunde(rt.wind_probs(CFG, 10, 15, 263, _lauf(30, 22)))         # nur ueber der Gut-Grenze
    assert [g["text"] for g in gelb["grund"]] == ["60 % der Ensemble-Mitglieder über der Gelbgrenze (Seitenwind/Böen)"]


def test_ensemble_unter_dem_hinweisanteil_wird_nicht_erwaehnt():
    r = _stunde(rt.wind_probs(CFG, 10, 15, 263, _lauf(9)))                  # 18 %
    assert not r["grund"] and "ens_text" not in r
    assert _stunde(rt.wind_probs(CFG, 10, 15, 263, _lauf(10)))["ens_text"] == "20 % der Ensemble-Mitglieder über der Rotgrenze (Seitenwind/Böen)"


def test_ensemble_seitenwind_je_lauf_aus_richtung_und_boeen():
    quer = rt.wind_probs(CFG, 10, 15, 263, _lauf(50, 17, 173))              # 17 kt Boeen quer: Seitenwind > 15
    assert quer[5]["p_rot"] == 1.0 and quer[2] == 2
    laengs = rt.wind_probs(CFG, 10, 15, 263, _lauf(50, 17, 263))
    assert laengs[5]["p_rot"] == 0.0 and laengs[2] == 0


def test_boeenspanne_zaehlt_im_ensemble_nicht():
    w = rt.wind_probs(CFG, 10, 15, 263, [(2, 19, 263)] * 50)                # Spanne 17 kt, Boeen unter 20
    assert w[2] == 0 and w[5]["p_gelb"] == 0.0 and w[5]["text"] is None
    assert rt.wind_probs(CFG, 2, 19, 263)[2] == 2                           # im Modell zaehlt die Spanne


def test_heute_aendert_das_ensemble_nichts():
    ohne = rt.wind_probs(CFG, 10, 15, 263, ens_zaehlt=False)
    mit = rt.wind_probs(CFG, 10, 15, 263, _lauf(50), ens_zaehlt=False)
    assert mit[:5] == ohne[:5] and mit[5]["text"] == "100 % der Ensemble-Mitglieder über der Rotgrenze (Seitenwind/Böen)"
    r = _stunde(mit)
    assert r["level"] == 0 and r["p_nicht_rot"] == 1.0 and r["sicherheit"] == _stunde(ohne)["sicherheit"]
    assert not r["grund"] and r["ens_text"]                                 # nur Hinweis fuer Tooltip/Info


def test_fehlendes_ensemble_wird_ignoriert():
    for ens in (None, [], _lauf(50)[:5]):
        w = rt.wind_probs(CFG, 10, 15, 263, ens)
        assert w[:3] == (1.0, 1.0, 0) and w[5]["p_rot"] is None
        assert "ens_p_rot" not in _stunde(w) and not _stunde(w)["grund"]


def test_modell_oder_beobachtung_ueber_der_grenze():
    assert rt.wind_probs(CFG, 9, 20, 263)[2] == 1 and rt.wind_probs(CFG, 15, 27, 263)[2] == 2
    ruhig = {"ic": "EDJA", "wspd": 8, "wgst": None, "wdir": 270}
    boeig = {"ic": "ETHA", "wspd": 14, "wgst": 21, "wdir": 270}
    assert rt.wind_probs(CFG, 10, 15, 263, obs=[boeig, ruhig, ruhig])[2] == 0           # nur ein Platz von drei
    w = rt.wind_probs(CFG, 10, 15, 263, obs=[boeig, boeig, ruhig])
    assert w[2] == 1
    grund = next(g for g in _stunde(w, lead=0)["grund"] if g["art"] == "wind")
    assert grund["text"] == "Wind/Böen grenzwertig (Seitenwind 0 kt, Böen 15 kt)"
    assert rt.wind_probs(CFG, 10, 15, 263, obs=[{"ic": "EDJA", "wspd": 11, "wdir": "VRB"}])[2] == 1  # VRB: voller Seitenwind


@pytest.mark.parametrize("w,g,richtung,stufe", [
    (10, 10, 173, 0), (11, 11, 173, 1), (15, 15, 173, 1), (16, 16, 173, 2),       # Seitenwind (quer zur Bahn 08)
    (14, 20, 263, 0), (15, 21, 263, 1), (17, 25, 263, 1), (18, 26, 263, 2),       # Boeen gesamt
    (6, 16, 263, 0), (6, 17, 263, 1), (6, 18, 263, 1), (6, 19, 263, 2),           # Boeenspanne
])
def test_windgrenzen_tabelle(w, g, richtung, stufe):
    assert rt.wind_probs(CFG, w, g, richtung)[2] == stufe


def test_windgrund_nennt_die_spanne_wenn_sie_der_anlass_ist():
    grund = next(x for x in _stunde(rt.wind_probs(CFG, 6, 19, 263))["grund"] if x["art"] == "wind")
    assert grund["text"] == "Wind/Böen über Grenze (Seitenwind 0 kt, Böen 19 kt, Böenspanne 13 kt)"


def test_rot_deckelt_die_chance_aus_jeder_quelle():
    assert CFG["anzeige"]["chance_deckel_rot"] == 40 and CFG["platzrunde"]["wind"]["abwertung_faktor"] == 1.0
    ens = _stunde(rt.wind_probs(CFG, 10, 15, 263, _lauf(25)))               # Ensemble: Basis-Chance x 0,5 = 50 % -> 40 %
    assert ens["level"] == 2 and ens["p_nicht_rot"] == pytest.approx(0.4) and ens["chance_basis"] == 1.0
    wind = _stunde(rt.wind_probs(CFG, 20, 30, 263))                         # Modellwind ueber der roten Grenze
    assert wind["level"] == 2 and wind["p_nicht_rot"] <= 0.4 and wind["p_gruen"] <= 0.4
    unter = _stunde(rt.wind_probs(CFG, 10, 15, 263, _lauf(45)))             # 10 % bleiben unter dem Deckel
    assert unter["p_nicht_rot"] == pytest.approx(0.1)
    gelb = _stunde(rt.wind_probs(CFG, 12, 22, 263))                         # eingeschraenkt: kein Deckel
    assert gelb["level"] == 1 and gelb["p_nicht_rot"] == 1.0



# ---------------------------------------------------------------- Niederschlag und Gewitter in der Vorhersage
def _nds(**werte):
    base = rt.Dist.point(5000, CFG["klassen"]["basis_ft"])
    sicht = rt.Dist.point(9.5, CFG["klassen"]["sicht_km"])
    return rt.rate_hour(CFG, {"t": NOW, "lead": 6, "base": base, "vis": sicht, "wind": rt.wind_probs(CFG, 5, 8, 263), "night": "tag",
                              "nds": werte, "konflikt": [], "blocker": [], "belegt_ok": False})


@pytest.mark.parametrize("pp, mm, level", [(0, 0.0, 0), (20, 0.0, 0), (35, 0.0, 0), (36, 0.0, 1), (21, 0.2, 1), (30, 0.2, 1), (60, 0.0, 1), (61, 0.0, 1), (90, 0.0, 1)])
def test_niederschlagswahrscheinlichkeit_in_drei_stufen(pp, mm, level):
    r = _nds(pp=pp, mm=mm, wc=3, cape=0)
    assert r["level"] == level
    if level:
        assert r["grund"][0]["art"] == "regen" and r["grund"][0]["text"] == f"Niederschlag {pp} %"


@pytest.mark.parametrize("werte", [dict(pp=61, mm=0.8, wc=61), dict(pp=90, mm=1.0, wc=80), dict(pp=61, mm=0.0, wc=71, art="Schneefall"),
                                   dict(pp=10, mm=0.6, wc=71, art="Schneefall"), dict(pp=10, mm=0.1, wc=66, art="gefrierender Regen"),
                                   dict(pp=10, mm=2.0, wc=61), dict(pp=10, mm=0.0, wc=95)])
def test_harte_rotregeln_sind_rot_und_deckeln_die_chance(werte):
    r = _nds(cape=0, **werte)
    assert r["level"] == 2 and r["max_nr"] == 0.35 and r["p_nicht_rot"] <= 0.35


@pytest.mark.parametrize("basis_ft, sicht_km", [(1400, 9.5), (5000, 4.0)])
def test_hohe_wahrscheinlichkeit_ist_rot_wenn_basis_oder_sicht_schon_eingeschraenkt_sind(basis_ft, sicht_km):
    def stunde(pp):
        return rt.rate_hour(CFG, {"t": NOW, "lead": 6, "base": rt.Dist.point(basis_ft, CFG["klassen"]["basis_ft"]),
                                  "vis": rt.Dist.point(sicht_km, CFG["klassen"]["sicht_km"]), "wind": rt.wind_probs(CFG, 5, 8, 263), "night": "tag",
                                  "nds": dict(pp=pp, mm=0.0, wc=3, cape=0), "konflikt": [], "blocker": [], "belegt_ok": False})
    assert stunde(0)["level"] == 1 and stunde(60)["level"] == 1
    assert stunde(61)["level"] == 2 and stunde(61)["p_nicht_rot"] <= 0.35


def test_grenzwerte_innerhalb_einer_klasse_behalten_den_abschlag():
    d = rt.Dist([1, 2, 5, 8, 9.95], [0, 0, 1, 0, 0, 0])                       # ganze Masse zwischen 2 und 5 km
    assert rt.p_ueber(d, 3.0, 0.1) == pytest.approx((2 / 3) * 0.9)
    assert rt.p_ueber(d, 2, 0.1) == pytest.approx(0.9) and rt.p_ueber(d, 5, 0.1) == 0.0


def test_schauertag_30_prozent_ist_eingeschraenkt_und_nennt_den_niederschlag():
    r = _nds(pp=30, mm=0.2, wc=80, cape=150)
    assert (r["level"], r["grund"][0]["text"]) == (1, "Niederschlag 30 %")
    assert r["p_gruen"] == 0.7 and r["p_nicht_rot"] == 0.9 and r["niederschlag_pct"] == 30      # stetig 1 - PoP bzw. 1 - 0,4 x PoP


def test_wind_ensemble_p_gruen_stetig_ohne_nullsprung():
    ens = [(5, 8, 263)] * 4 + [(15, 22, 263)] * 6                                               # 60 % ueber Gelbgrenze -> stufe 1, aber pg = 0,4
    pg, pn, stufe, *_ = rt.wind_probs(CFG, 5, 8, 263, ens=ens, ens_zaehlt=True)
    assert stufe == 1 and pg == pytest.approx(0.4) and pn == pytest.approx(1.0)


def test_menge_ab_1_mm_ist_rot_auch_bei_kleiner_wahrscheinlichkeit():
    r = _nds(pp=10, mm=2.0, wc=61, cape=0)
    assert r["level"] == 2 and r["grund"][0]["text"] == "Niederschlag 2,0 mm/h"
    assert r["p_nicht_rot"] == 0.0


def test_gewitter_ueber_wettercode_oder_cape_mit_niederschlag():
    for werte in (dict(wc=95), dict(wc=99, pp=0), dict(cape=500, pp=30), dict(ts="TSRA")):
        r = _nds(**werte)
        assert r["level"] == 2 and r["grund"][0]["art"] == "gewitter", werte
    assert _nds(cape=1500, pp=20)["level"] == 0                       # CAPE ohne Niederschlagsneigung: kein Signal
    assert _nds(cape=499, pp=30, mm=0.2)["level"] == 1
    assert _nds(cape=499, pp=36)["level"] == 1


def test_begrenzendes_kriterium_steht_vorn():
    base = rt.Dist.point(1200, CFG["klassen"]["basis_ft"])            # nur eingeschraenkt
    r = rt.rate_hour(CFG, {"t": NOW, "lead": 6, "base": base, "vis": rt.Dist.point(9.5, CFG["klassen"]["sicht_km"]),
                           "wind": rt.wind_probs(CFG, 5, 8, 263), "night": "tag", "nds": {"pp": 80}})
    assert r["level"] == 2 and [g["art"] for g in r["grund"]] == ["regen", "basis"]


def test_stundenwerte_fuer_niederschlag_nehmen_den_unguenstigeren_rand():
    om = {"2026-12-12T10:00Z": {"precipitation_probability": 10, "precipitation": 0.0, "weather_code": 3, "cape": 20},
          "2026-12-12T11:00Z": {"precipitation_probability": 40, "precipitation": 1.4, "weather_code": 80, "cape": 10}}
    t = datetime(2026, 12, 12, 10, tzinfo=timezone.utc)
    assert assess.niederschlag_stunde(CFG, om, t) == {"pp": 40, "mm": 1.4, "wc": 80, "cape": 20}
    om["2026-12-12T10:00Z"]["weather_code"] = 95                        # Gewitter geht vor, auch wenn der andere Code groesser waere
    om["2026-12-12T11:00Z"]["weather_code"] = 100
    assert assess.niederschlag_stunde(CFG, om, t)["wc"] == 95
    assert assess.niederschlag_stunde(CFG, {}, t) == {}


def test_tagesstufe_kurze_spitze_zaehlt_nicht():
    f = lambda g, y: {"gruen": {"stunden": g} if g else None, "gelb_oder_besser": {"stunden": y} if y else None}
    assert rt.day_level(f(2, 2), 2) == 0
    assert rt.day_level(f(1, 5), 2) == 1                    # eine gruene Stunde in einem laengeren gelben Abschnitt
    assert rt.day_level(f(1, 1), 2) == 2                    # nur eine Stunde: lohnt nicht
    assert rt.day_level(f(0, 1), 2) == 2 and rt.day_level(f(0, 0), 2) == 2
    assert rt.day_level(f(2, 6), 3) == 1                    # Mindestlaenge kommt aus der Konfiguration


def test_nebel_in_der_vorhersage_macht_die_stunde_nicht_fliegbar():
    assert rt.nebel_code(CFG, {"wc": 45}) == 45 and rt.nebel_code(CFG, {"wc": 48}) == 48
    assert rt.nebel_code(CFG, {"wc": 3}) is None and rt.nebel_code(CFG, {}) is None
    r = _stunde(rt.wind_probs(CFG, 5, 8, 263, None))
    assert r["level"] == 0
    base = rt.Dist.from_samples([3500] * 9, CFG["klassen"]["basis_ft"])
    vis = rt.Dist(CAL_EDGES, [0, 0, 0, 0, 0, 1.0])
    n = rt.rate_hour(CFG, {"t": datetime(2026, 12, 12, 12, tzinfo=timezone.utc), "lead": 20, "base": base, "vis": vis,
                           "wind": rt.wind_probs(CFG, 5, 8, 263, None), "nds": {"wc": 45}, "night": "tag", "konflikt": [], "blocker": []})
    assert n["level"] == 2 and n["p_gruen"] == 0 and n["p_nicht_rot"] <= 0.3
    assert any("Nebelrisiko hoch (Wettercode 45)" in (g["text"] if isinstance(g, dict) else g) for g in n["grund"])


def test_niederschlag_senkt_die_chance_stetig_und_harte_regeln_bleiben_hart():
    f = lambda **r: rt.niederschlag_faktor(CFG, r, rt.niederschlag(CFG, r)[1])
    assert f(pp=20) == 1.0 and f(pp=0) == 1.0 and f(pp=35) == 1.0
    assert abs(f(pp=25, mm=0.2) - 0.9) < 1e-9 and abs(f(pp=50) - 0.8) < 1e-9 and abs(f(pp=80) - 0.68) < 1e-9
    assert f(pp=10, mm=2.2) == 0.0 and f(pp=30, wc=95) == 0.0 and f(pp=40, cape=900) == 0.0 and f(ts="TSRA") == 0.0


def _std(tag, uhr, level, p):
    return {"t": f"2026-12-{tag:02d}T{uhr:02d}:00Z", "level": level, "p_gruen": p, "p_nicht_rot": p}


def test_zeitversatz_zieht_nur_ab_dem_folgetag_und_nur_die_chancen_ab():
    heute = [_std(12, 10, 0, 1.0), _std(12, 11, 2, 0.0)]
    morgen = [_std(13, 10, 0, 1.0), _std(13, 11, 2, 0.0), _std(13, 12, 0, 1.0), _std(13, 13, 0, 1.0)]
    spaet = [_std(15, 10, 0, 1.0), _std(15, 11, 0, 1.0), _std(15, 12, 2, 0.0)]
    hs = rt.zeitversatz(CFG, heute + morgen + spaet)
    p = {h["t"][8:13]: (h["level"], h["p_gruen"]) for h in hs}
    assert p["12T10"] == (0, 1.0)                                          # heute unveraendert
    assert p["13T10"] == (0, 0.7) and p["13T12"] == (0, 0.7)               # neben der schlechten Stunde: 30 % Abzug
    assert p["13T13"] == (0, 1.0)                                          # ab morgen nur eine Stunde breit
    assert p["15T11"] == (0, 0.7) and p["15T10"] == (0, 0.85)              # ab dem dritten Tag zwei Stunden breit
    assert p["13T11"] == (2, 0.0)


def _om(t=2.0, td=1.0, wind=2, t850=None, **mehr):
    return {"temperature_2m": t, "dew_point_2m": td, "wind_speed_10m": wind, "temperature_850hPa": t850, **mehr}


def test_nebelscore_klassen():
    import nebel
    k = lambda om, sicht=20.0, code=None, **kw: nebel.bewerte(CFG, om, sicht, code, **kw)[0]
    assert k(_om()) == 0                                                   # enger Spread und schwacher Wind allein reichen nicht
    assert k(_om(), nacht_klar=True, vormittag=True) == 0                  # ohne Sicht-/Code-/Umland-Indiz (20 km): bleibt Gruen (nur Hinweis)
    assert k(_om(t850=5.0), nacht_klar=True, vormittag=True) == 0          # auch mit Inversion bei 20 km Sicht: kein Orange ohne Nebel-Indiz
    assert k(_om(), nacht_klar=True, vormittag=True, referenz_dunst=True) == 1  # mit Umland-Dunst: erhoeht (Orange)
    assert k(_om(t850=5.0), sicht=1.0, nacht_klar=True, vormittag=True) == 2  # mit Sicht < 1,5 km: hoch (Rot)
    assert k(_om(), sicht=3.0) == 1                                        # Spread, Wind, Modellsicht 3 km (>= 1,5 km): erhoeht (Orange)
    assert k(_om(), sicht=1.2) == 2                                        # Spread, Wind, Modellsicht < 1,5 km: hoch (Rot)
    assert k(_om(t=10.0, td=1.0), sicht=20.0) == 0                         # trocken
    assert k(_om(), code=45) == 2
    assert k(_om(t=6.0, td=2.0), sicht=20.0, code=45) == 1                 # Code, aber gute Sicht und Spread ab 3 K: nur orange
    assert k(_om(t=6.0, td=2.0), sicht=3.0, code=48) == 2


def test_nebel_haelt_bis_mittag_bei_schwachem_wind():
    import nebel
    from datetime import datetime, timezone
    morgens, mittags = datetime(2026, 12, 13, 9, 0, tzinfo=timezone.utc), datetime(2026, 12, 13, 11, 0, tzinfo=timezone.utc)
    assert nebel.haelt_an(CFG, _om(), morgens, True)                       # 10 Uhr Ortszeit
    assert not nebel.haelt_an(CFG, _om(), mittags, True)                   # 12 Uhr
    assert not nebel.haelt_an(CFG, _om(wind=8), morgens, True) and not nebel.haelt_an(CFG, _om(), morgens, False)


def test_nebelklasse_wirkt_auf_stufe_und_chance():
    r = {k: _nds(pp=0)[k] for k in ("level", "p_gruen")}
    assert r == {"level": 0, "p_gruen": 1.0}
    e = _nds(pp=0)["e"]
    mittel, hoch = rt.bewerten(CFG, {**e, "f": 1, "ft": "Spread 1,0 K"}), rt.bewerten(CFG, {**e, "f": 2})
    assert (mittel["level"], mittel["p_gruen"]) == (1, 0.5) and mittel["grund"][0]["text"] == "Nebelrisiko erhöht (Spread 1,0 K)"
    assert hoch["level"] == 2 and hoch["p_nicht_rot"] <= 0.3


def test_klasse_direkt_ueber_der_grenze_ist_nie_hundert_prozent():
    d = rt.Dist.from_samples([1700] * 9, CFG["klassen"]["basis_ft"])
    assert d.p_ge(1500) == 1.0 and abs(rt.p_ueber(d, 1500, 0.1) - 0.9) < 1e-9
    assert rt.p_ueber(d, 1000, 0.1) == 1.0                                   # Grenze weiter unten: kein Abschlag


def test_basisfehler_zaehlt_nur_messungen_mit_wolkenschicht():
    import verify
    o = lambda ic, km, base: {"ic": ic, "in_filter": True, "age": 10, "base": base, "vis": 10.0, "km": km, "gewicht": 1.0, "temp": 1, "dew": 0, "wspd": 3}
    agg = {"fog": False, "vis_median": 10.0, "n": 3, "ids": []}
    ohne = verify.observe([o("A", 20, 9999), o("B", 30, 9999)], agg, CFG, None)
    mit = verify.observe([o("A", 20, 2400), o("B", 30, 9999), o("C", 40, 9999)], agg, CFG, None)
    assert ohne["base_schicht"] is None and mit["base_schicht"] == 2400 and mit["base"] > 2400


def test_zusatzhinweis_scherung():
    import hinweise
    om = lambda t, td, **w: {"temperature_2m": t, "dew_point_2m": td, **w}
    wind = dict(wind_speed_10m=5, wind_direction_10m=90, wind_speed_850hPa=18, wind_direction_850hPa=270,
                wind_speed_900hPa=8, wind_direction_900hPa=90)
    assert hinweise.niveau(CFG, wind) == 850                                  # EDNH: 620 m + 2000 ft = 1230 m
    assert hinweise.scherung(CFG, om(10, 2, **wind)) == "Windscherung möglich"  # Gegenwind in der Hoehe: 23 kt Unterschied
    assert hinweise.scherung(CFG, om(10, 2, **{**wind, "wind_direction_850hPa": 90})) is None


@pytest.mark.parametrize("werte,level,text", [
    (dict(wc=66, mm=0.0, pp=10), 2, "Gefrierender Regen"),
    (dict(wc=56, mm=0.1, pp=30), 2, "Gefrierender Niesel"),
    (dict(wc=71, mm=0.2, pp=10), 1, "Schneefall"),
    (dict(wc=85, mm=0.5, pp=10), 2, "Schneefall 0,5 mm/h"),
    (dict(wc=68, mm=0.1, pp=0), 1, "Schneeregen"),
])
def test_schnee_und_gefrierender_niederschlag(werte, level, text):
    art = rt.niederschlag_art(CFG, werte["wc"], 0.5, werte["mm"], None)
    r = _nds(art=art, **werte)
    assert (r["level"], r["grund"][0]["text"]) == (level, text)
    assert r["p_nicht_rot"] == 0.0 if level == 2 else r["p_nicht_rot"] > 0.5


def test_niederschlagsart_aus_schneefall_nur_bei_kaelte():
    a = lambda **k: rt.niederschlag_art(CFG, **{"wc": 61, "temp": 1.5, "mm": 0.7, "schnee_cm": 0.49, **k})
    assert a() == "Schneefall" and a(schnee_cm=0.14) == "Schneeregen" and a(schnee_cm=0.0) is None and a(temp=2.5) is None
    om = {"2026-12-12T10:00Z": {"temperature_2m": 0.5, "weather_code": 66, "precipitation": 0.0},
          "2026-12-12T11:00Z": {"temperature_2m": 1.0, "weather_code": 80, "precipitation": 0.3, "snowfall": 0.0}}
    got = assess.niederschlag_stunde(CFG, om, datetime(2026, 12, 12, 10, tzinfo=timezone.utc))
    assert (got["wc"], got["art"]) == (66, "gefrierender Regen")          # gefrierend geht vor dem groesseren Schauercode


def test_zeitversatz_und_niederschlag_zaehlen_dieselbe_front_nur_einmal():
    def std(h, level, p, f=None):
        return {**_std(13, h, level, p), "p_nicht_rot": p, **({"nds_f": f} if f else {})}
    heute = [_std(12, 10, 0, 1.0)]
    p = lambda hs: rt.zeitversatz(CFG, copy.deepcopy(heute + hs))[1]["p_nicht_rot"]
    # eigene Stunde 30 % Regen (Faktor 0,88), Nachbar mit Regen rot: p ohne Abzug 1,0 -> Zeitversatz 1 - 0,3 x 0,9 = 0,73
    assert p([std(8, 0, 0.88, 0.88), std(9, 2, 0.1, 0.7)]) == 0.73        # nacheinander waeren es 0,65
    assert p([std(8, 0, 0.88, 0.88), std(9, 2, 0.1)]) == 0.65             # andere Ursache: beide Abzuege
    # kleiner Zeitversatz: der Niederschlagsabzug allein ist schon groesser
    assert p([std(8, 0, 0.88, 0.88), std(9, 1, 0.9, 0.76)]) == 0.88


def test_kriterien_haengen_zusammen():
    k = CFG["stufen"]["korrelation_rho"] * CFG["stufen"]["korrelation_anteil"]
    assert 0 < k < 0.3
    assert rt.gemeinsam(CFG, 0.9, 0.8, None) == pytest.approx(0.72 + k * (0.8 - 0.72))
    assert rt.gemeinsam(CFG, 1.0, 0.6) == pytest.approx(0.6) and rt.gemeinsam(CFG, 0.0, 0.9) == 0.0 and rt.gemeinsam(CFG, None) == 1.0
    ohne = {**CFG, "stufen": {**CFG["stufen"], "korrelation_anteil": 0.0}}
    assert rt.gemeinsam(ohne, 0.9, 0.8) == pytest.approx(0.72)


def test_ohne_wind_oder_niederschlag_nie_besser_und_rot_bleibt():
    from datetime import datetime, timezone
    t = datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc)
    gut = {"t": t, "lead": 2, "base": rt.Dist.point(6000, CFG["klassen"]["basis_ft"]), "vis": rt.Dist.point(10, CFG["klassen"]["sicht_km"]),
           "wind_in": None, "nds": {}, "night": "tag", "konflikt": [], "blocker": []}
    ohne = rt.rate_hour(CFG, {**gut, "daten_fehlen": True})
    assert ohne["level"] == 4 and ohne["level_name"] == "unbekannt" and ohne["p_gruen"] is None and ohne["p_nicht_rot"] is None
    assert ohne["e"]["x"] and any(g["art"] == "daten" for g in ohne["grund"])
    vorher = rt.rate_hour(CFG, {**gut, "daten_fehlen": True, "rot_vorher": True})
    assert vorher["level"] == 2 and vorher["p_nicht_rot"] <= CFG["anzeige"]["chance_deckel_rot"] / 100
    tief = {**gut, "base": rt.Dist.point(200, CFG["klassen"]["basis_ft"])}
    assert rt.rate_hour(CFG, {**tief, "daten_fehlen": True})["level"] == 2                  # rot aus Basis bleibt rot
    nacht = rt.rate_hour(CFG, {**gut, "night": "dunkel", "daten_fehlen": True})
    assert nacht["level"] == 3


def test_tagesstufe_mit_unbekannten_stunden():
    block = {"stunden": 3}
    w = lambda **k: {"gruen": None, "gelb_oder_besser": None, **k}
    assert rt.day_level(w(gruen=block, gelb_oder_besser=block)) == 0
    assert rt.day_level(w(gruen=block, gelb_oder_besser=block, n_unbekannt=1)) == 1           # hoechstens eingeschraenkt
    assert rt.day_level(w(n_unbekannt=4, offen=True)) == 4                                    # nichts Belegtes: unbekannt
    assert rt.day_level(w(n_unbekannt=1, offen=False)) == 2                                   # Rot verschwindet nicht
