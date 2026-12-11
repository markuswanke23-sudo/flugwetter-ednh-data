import pytest
import json
import os
import sys
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "pipeline"), os.path.join(ROOT, "tools")]

import pytest  # noqa: E402
import verify  # noqa: E402

kalibrierung = pytest.importorskip("kalibrierung")          # tools/ liegt nur im Hauptprojekt, nicht im Daten-Repo

with open(os.path.join(ROOT, "pipeline", "flugwetter_config.json"), encoding="utf-8") as f:
    CFG = json.load(f)


def eintrag(stunde, p, ref):
    return {"issued": f"2026-12-11T{stunde:02d}:07Z", "ref": ref,
            "hours": [{"t": f"2026-12-11T{stunde + k:02d}:00Z", "level": 1, "p_nicht_rot": p} for k in range(3)]}


def ref(stunde, vis=10.0, basis=5000, wdir=260, wspd=5, boe=None):
    return {"t": f"2026-12-11T{stunde - 1:02d}:50Z", "vis_km": vis, "basis_ft": basis, "wdir": wdir, "wspd_kt": wspd, "boe_kt": boe, "quelle": ["EDNH"]}


def test_wahrheit_mit_den_schwellen_der_bewertung():
    assert kalibrierung.fliegbar(ref(9), CFG) is True
    assert kalibrierung.fliegbar(ref(9, vis=1.0), CFG) is False
    assert kalibrierung.fliegbar(ref(9, basis=500), CFG) is False
    assert kalibrierung.fliegbar(ref(9, wdir=350, wspd=20), CFG) is False          # Seitenwind
    assert kalibrierung.fliegbar(ref(9, wdir="VRB", wspd=5, boe=30), CFG) is False  # Boeen
    assert kalibrierung.fliegbar({"vis_km": None, "basis_ft": None}, CFG) is None


def test_buckets_und_brier_ohne_vorlauf_0():
    flog = [eintrag(8, 0.9, ref(8)), eintrag(9, 0.3, ref(9)), eintrag(10, 0.3, ref(10, vis=1.0))]
    r = kalibrierung.auswerten(flog, {}, CFG)
    # 08-Uhr-Ausgabe: Stunden 09 (fliegbar) und 10 (nicht); 09-Uhr-Ausgabe: nur Stunde 10 (nicht); Vorlauf 0 zaehlt nie
    assert r["n"] == 3 and r["stunden"] == 2
    z = {x["bucket"]: x for x in r["zeilen"]}
    assert z["80-100"]["n"] == 2 and z["80-100"]["treffer"] == 0.5
    assert z["20-40"]["n"] == 1 and z["20-40"]["treffer"] == 0.0
    assert r["brier"] == pytest.approx((0.01 + 0.81 + 0.09) / 3)
    assert r["fehlende_felder"] == []
    assert "Brier-Score: 0.303" in kalibrierung.bericht(r)


def test_ohne_referenz_ersatz_aus_verification_und_meldung():
    flog = [{k: v for k, v in eintrag(8, 0.9, None).items() if k != "ref"}]
    verif = {"stunden": {"2026-12-11T09:00Z": {"obs": {"vis": 8.0, "base": 3000}, "wahr": None},
                         "2026-12-11T10:00Z": {"obs": {"vis": 8.0, "base": 3000}, "wahr": "zu"}}}
    r = kalibrierung.auswerten(flog, verif, CFG)
    assert r["herkunft"] == {"ersatz": 1, "pilot": 1} and r["n"] == 2
    assert "ref.vis_km" in kalibrierung.bericht(r)


def test_referenz_nimmt_den_platz_vor_den_nachbarn():
    t = datetime(2026, 12, 11, 8, 50, tzinfo=timezone.utc)
    o = lambda ic, **k: {"ic": ic, "t": t, "age": 10, "in_filter": True, "km": 20, "gewicht": 1.0, "vis": 9.0, "base": 4000, "wdir": 270, "wspd": 6, "wgst": None, **k}
    nur_nachbarn = verify.referenz([o("ETSA", vis=2.0, wspd=8, wgst=18), o("EDJA", km=30, wspd=4)], CFG)
    assert nur_nachbarn["quelle"] == ["EDJA", "ETSA"] and nur_nachbarn["boe_kt"] == 18 and nur_nachbarn["wspd_kt"] == 6
    platz = verify.referenz([o("ETSA", vis=2.0), o("EDNH", km=0.1)], CFG)
    assert platz["quelle"] == ["EDNH"] and platz["vis_km"] == 9.0
    assert verify.referenz([o("EDNH", age=90)], CFG) is None


def test_ensemble_faktor_wird_nur_aus_vortages_vorhersagen_bewertet():
    r = kalibrierung.faktoren([(1.0, 0.4, True), (1.0, 0.8, False), (1.0, 0.0, True)])
    assert r["n"] == 2 and r["brier"][0.0] == pytest.approx(0.5) and r["brier"][0.5] == pytest.approx(0.2)   # p_rot 0 zaehlt nicht
