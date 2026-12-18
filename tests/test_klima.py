"""Klimatologie (tools/klima.py): unvollstaendige Meldungen zaehlen nicht als gruen, Mittel der zwei naechsten brauchbaren Stationen."""
import os
import sys

import pytest

WERKZEUGE = os.path.join(os.path.dirname(__file__), "..", "tools")
if not os.path.exists(os.path.join(WERKZEUGE, "klima.py")):          # im Datenrepo gibt es die Werkzeuge nicht
    pytest.skip("tools/klima.py fehlt", allow_module_level=True)
sys.path.insert(0, WERKZEUGE)

import fwconfig  # noqa: E402
import klima as kl  # noqa: E402
import plaetze  # noqa: E402

CFG, PLAETZE = fwconfig.load(), plaetze.load()
EDNH = next(p for p in PLAETZE if p["icao"] == "EDNH")
CFG_P = plaetze.config_for(CFG, EDNH, plaetze.station_pool(CFG, PLAETZE))


def meldung(metar, sicht="6.21", wx="M", wind="5", richtung="80"):
    return kl.meldung({"valid": "2020-11-05 10:50", "metar": metar, "vsby": sicht, "wxcodes": wx, "sknt": wind, "gust": "M", "drct": richtung})[1]


def stufe(o):
    return kl.stufe_meldung(CFG_P, 634, o)


def test_unvollstaendige_meldung_entfaellt():
    assert stufe(meldung("EDJA 051050Z 08005KT 9999 SCT040 05/01 Q1020")) == 0
    assert stufe(meldung("EDJA 051050Z 08005KT CAVOK 05/01 Q1020")) == 0
    for unvollstaendig in (meldung("EDJA 051050Z 08005KT 9999 05/01 Q1020"),                          # keine Wolkengruppe
                           meldung("EDJA 051050Z AUTO 08005KT 9999 ////// 05/01 Q1020"),
                           meldung("EDJA 051050Z AUTO 08005KT 9999 BKN/// 05/01 Q1020"),
                           meldung("EDJA 051050Z 08005KT 9999 SCT040 05/01 Q1020", sicht="M"),
                           meldung("EDJA 051050Z /////KT 9999 SCT040 05/01 Q1020", wind="M")):
        assert stufe(unvollstaendig) is None


def test_basis_sicht_und_wetter():
    gut = "EDJA 051050Z 08005KT 9999 SCT040 05/01 Q1020"
    assert stufe(meldung("EDJA 051050Z 08005KT 9999 BKN008 05/01 Q1020")) == 2
    assert stufe(meldung(gut, sicht="2.49")) == 1                  # 4 km (orange: 1,5..5 km)
    assert stufe(meldung(gut, sicht="1.24")) == 1                  # 2 km (orange: 1,5..5 km)
    assert stufe(meldung(gut, sicht="0.80")) == 2                  # ~1,3 km (< 1,5 km: rot)
    assert stufe(meldung(gut, wx="BR")) == 1
    assert stufe(meldung(gut, wx="FG")) == 2
    assert stufe(meldung(gut, wx="-RA")) == 1
    assert stufe(meldung(gut, wx="RA")) == 2
    assert stufe(meldung(gut, wx="-FZDZ")) == 2
    assert stufe(meldung(gut, wx="-RA", sicht="2.49")) == 2        # Niederschlag bei schon eingeschraenkter Sicht
    assert stufe(meldung(gut, wx="VCSH")) == 0


def test_mittel_der_zwei_naechsten_brauchbaren_stationen():
    je = {s: {"1": {"n": n, "gruen": g, "nicht_rot": g + 0.1}} for s, n, g in (("AAAA", 100, 0.2), ("BBBB", 20, 0.9), ("CCCC", 80, 0.4), ("DDDD", 90, 0.6))}
    guete = {"AAAA": {"1": (0.01, 0.01)}, "BBBB": {"1": (0.01, 0.01)}, "CCCC": {"1": (0.5, 0.0)}, "DDDD": {"1": (0.0, 0.05)}}
    m = kl.mitteln(["AAAA", "BBBB", "CCCC", "DDDD"], je, guete)["1"]       # BBBB zu wenige Tage, CCCC meist ohne Wolkenangabe
    assert m == {"n": 90, "gruen": 0.4, "nicht_rot": 0.5, "s": ["AAAA", "DDDD"]}


def test_feste_stationen_stehen_vorn():
    stn = kl.stationen(CFG, PLAETZE)
    reihe = kl.reihenfolge(EDNH, stn)
    assert reihe[:2] == ["EDJA", "EDMA"] and len(reihe) == len(set(reihe))
    assert set(reihe[2:]) <= set(kl.nachbarn(EDNH, stn))


def test_klimadatei():
    k = fwconfig.klima("EDNH")
    assert k["quelle"] == "Iowa Environmental Mesonet" and k["zeitraum"] == "2016-01-01 bis 2025-12-31"
    assert {s["icao"] for s in k["stationen"]} >= {"EDJA", "EDMA"}
    for block in (k["monate"], k["monate_nvfr"]):
        assert set(block) == {str(m) for m in range(1, 13)}
        assert all(m["n"] >= kl.MIN_TAGE and 0 <= m["gruen"] <= m["nicht_rot"] <= 1 for m in block.values())
