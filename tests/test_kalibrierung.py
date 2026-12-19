import pytest
import json
import os
import sys
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "pipeline"), os.path.join(ROOT, "tools")]

import pytest  # noqa: E402
import fwconfig  # noqa: E402
import kalibrierbericht as kb  # noqa: E402
import verify  # noqa: E402

CFG = fwconfig.load()                                     # im Daten-Repo liegt die Konfig im Wurzelverzeichnis


def eintrag(stunde, p, ref):
    return {"issued": f"2026-12-11T{stunde:02d}:07Z", "ref": ref,
            "hours": [{"t": f"2026-12-11T{stunde + k:02d}:00Z", "level": 1, "p_nicht_rot": p} for k in range(3)]}


def ref(stunde, vis=10.0, basis=5000, wdir=260, wspd=5, boe=None):
    return {"t": f"2026-12-11T{stunde - 1:02d}:50Z", "vis_km": vis, "basis_ft": basis, "wdir": wdir, "wspd_kt": wspd, "boe_kt": boe, "quelle": ["EDNH"]}


def cfg_min(n):
    return {**CFG, "verifikation": {**CFG["verifikation"], "min_stunden_je_bucket": n}}


def test_wahrheit_mit_den_schwellen_der_bewertung():
    assert kb.stufe(ref(9), CFG) == 0 and kb.fliegbar(ref(9), CFG) is True
    assert kb.fliegbar(ref(9, vis=1.0), CFG) is False
    assert kb.fliegbar(ref(9, basis=500), CFG) is False
    assert kb.stufe(ref(9, basis=1200), CFG) == 1                                   # eingeschraenkt
    assert kb.fliegbar(ref(9, wdir=350, wspd=20), CFG) is False                     # Seitenwind
    assert kb.fliegbar(ref(9, wdir="VRB", wspd=5, boe=30), CFG) is False            # Boeen
    assert kb.stufe(ref(9, wdir="VRB", wspd=5, boe=22), CFG) == 1
    assert kb.fliegbar({"vis_km": None, "basis_ft": None}, CFG) is None


def test_buckets_und_brier_ohne_vorlauf_0():
    flog = [eintrag(8, 0.9, ref(8)), eintrag(9, 0.3, ref(9)), eintrag(10, 0.3, ref(10, vis=1.0))]
    r = kb.auswerten(flog, {}, cfg_min(1))
    t = r["tabellen"][("heute", "nicht_rot", "platz")]
    # 08-Uhr-Ausgabe: Stunden 09 (fliegbar) und 10 (nicht); 09-Uhr-Ausgabe: nur Stunde 10 (nicht); Vorlauf 0 zaehlt nie
    assert t["n"] == 3 and t["stunden"] == 2 and r["stunden"] == 2
    z = {x["bucket"]: x for x in t["zeilen"]}
    assert z["80-100"]["n"] == 2 and z["80-100"]["treffer"] == 0.5
    assert z["20-40"]["n"] == 1 and z["20-40"]["treffer"] == 0.0
    assert t["brier"] == pytest.approx((0.01 + 0.81 + 0.09) / 3)
    assert r["tabellen"][("heute", "nicht_rot", "nachbarn")]["n"] == 0 and r["fehlende_felder"] == []
    assert "Brier-Score 0.303" in kb.bericht(r)


def test_zu_wenige_stunden_ergeben_keine_trefferquote():
    r = kb.auswerten([eintrag(8, 0.9, ref(8)), eintrag(9, 0.9, ref(9))], {}, cfg_min(2))
    z = {x["bucket"]: x for x in r["tabellen"][("heute", "nicht_rot", "platz")]["zeilen"]}
    assert z["80-100"]["n"] == 1 and z["80-100"]["treffer"] is None
    text = kb.bericht(r)
    assert "zu wenig" in text and "noch nicht belegt" in text


def test_folgetage_getrennt_und_nachbarn_getrennt_vom_platz():
    nachbar = {**ref(9), "quelle": ["EDJA"]}
    morgen = {"issued": "2026-12-10T12:00Z", "hours": [{"t": "2026-12-11T09:00Z", "level": 0, "p_nicht_rot": 0.7, "p_gruen": 0.5, "ens_p_rot": 0.4, "chance_basis": 0.9}]}
    r = kb.auswerten([morgen, {"issued": "2026-12-11T09:05Z", "hours": [], "ref": nachbar}], {}, cfg_min(1))
    assert r["tabellen"][("folgetage", "nicht_rot", "nachbarn")]["n"] == 1
    assert r["tabellen"][("folgetage", "gruen", "nachbarn")]["n"] == 1
    assert r["tabellen"][("heute", "nicht_rot", "nachbarn")]["n"] == 0
    assert r["ensemble"]["n"] == 1 and r["ensemble"]["stunden"] == 1
    assert "Folgetage" in kb.bericht(r) and "Nachbar-METAR" in kb.bericht(r)


def test_ohne_referenz_ersatz_aus_verification_und_meldung():
    flog = [{k: v for k, v in eintrag(8, 0.9, None).items() if k != "ref"}]
    verif = {"stunden": {"2026-12-11T09:00Z": {"obs": {"vis": 8.0, "base": 3000}, "wahr": None},
                         "2026-12-11T10:00Z": {"obs": {"vis": 8.0, "base": 3000}, "wahr": "zu"}}}
    r = kb.auswerten(flog, verif, cfg_min(1))
    assert r["herkunft"] == {"ersatz": 1, "webcam": 1}
    assert r["tabellen"][("heute", "nicht_rot", "nachbarn")]["n"] == 1 and r["tabellen"][("heute", "nicht_rot", "platz")]["n"] == 1
    assert "ref.vis_km" in kb.bericht(r)


def test_bericht_wird_hoechstens_woechentlich_geschrieben(tmp_path):
    heute = datetime(2026, 12, 12).date()
    assert kb.schreiben(str(tmp_path), CFG, heute) is None                          # ohne Log keine Datei
    (tmp_path / "forecast_log.json").write_text(json.dumps([eintrag(8, 0.9, ref(8))]), encoding="utf-8")
    assert kb.faellig(str(tmp_path), heute)
    pfad = kb.schreiben(str(tmp_path), CFG, heute)
    assert pfad.endswith("kalibrierung-2026-12-12.md") and "Trefferquote" in open(pfad, encoding="utf-8").read()
    assert not kb.faellig(str(tmp_path), datetime(2026, 12, 18).date()) and kb.faellig(str(tmp_path), datetime(2026, 12, 19).date())
    import validate_output
    assert "kalibrierung/kalibrierung-2026-12-12.md" in validate_output.validate(str(tmp_path))[0]


def test_folgestunden_nur_einzelne_stunden_der_naechsten_tage():
    import dwd_icond2 as dwd
    now = datetime(2026, 12, 11, 9, 0, tzinfo=timezone.utc)
    hs = [{"t": (now + timedelta(hours=i)).strftime("%Y-%m-%dT%H:00Z"), "level": 0} for i in range(96)]
    t = [h["t"] for h in dwd.folgestunden(hs, now, CFG["verifikation"])]
    assert t == [f"2026-12-{d}T{h:02d}:00Z" for d in (12, 13) for h in (7, 10, 13, 16)]        # 08/11/14/17 Uhr Ortszeit


def test_referenz_nimmt_den_platz_vor_den_nachbarn():
    t = datetime(2026, 12, 11, 8, 50, tzinfo=timezone.utc)
    o = lambda ic, **k: {"ic": ic, "t": t, "age": 10, "in_filter": True, "km": 20, "gewicht": 1.0, "vis": 9.0, "base": 4000, "wdir": 270, "wspd": 6, "wgst": None, **k}
    nur_nachbarn = verify.referenz([o("ETSA", vis=2.0, wspd=8, wgst=18), o("EDJA", km=30, wspd=4)], CFG)
    assert nur_nachbarn["quelle"] == ["EDJA", "ETSA"] and nur_nachbarn["boe_kt"] == 18 and nur_nachbarn["wspd_kt"] == 6
    platz = verify.referenz([o("ETSA", vis=2.0), o("EDNH", km=0.1)], CFG)
    assert platz["quelle"] == ["EDNH"] and platz["vis_km"] == 9.0
    assert verify.referenz([o("EDNH", age=90)], CFG) is None


def test_ensemble_faktor_wird_nur_aus_vortages_vorhersagen_bewertet():
    r = kb.faktoren([(1.0, 0.4, True), (1.0, 0.8, False), (1.0, 0.0, True)])
    assert r["n"] == 2 and r["brier"][0.0] == pytest.approx(0.5) and r["brier"][0.5] == pytest.approx(0.2)   # p_rot 0 zaehlt nicht


def test_regen_wahrscheinlichkeit_gegen_metar_wetter():
    assert verify.regnet("-RA BR") and verify.regnet("SHSN") and verify.regnet("+TSRA") and verify.regnet("FZDZ")
    assert not verify.regnet("BR") and not verify.regnet("VCSH") and not verify.regnet("RERA") and not verify.regnet("")
    flog = [{"issued": "2026-12-11T08:00Z", "hours": [{"t": "2026-12-11T09:00Z", "niederschlag_pct": 30}, {"t": "2026-12-11T10:00Z", "niederschlag_pct": 90}]},
            {"issued": "2026-12-11T09:55Z", "hours": [{"t": "2026-12-11T09:00Z", "niederschlag_pct": 100}], "ref": {"t": "2026-12-11T08:50Z", "n_wx": 4, "n_regen": 1}},
            {"issued": "2026-12-11T10:55Z", "hours": [], "ref": {"t": "2026-12-11T09:50Z", "n_wx": 2, "n_regen": 2}}]
    r = kb.regen_auswerten(flog, 1)
    z = {x["bucket"]: x for x in r["zeilen"]}
    assert r["n"] == 2 and z["21-40"]["gemeldet"] == 25 and z["81-100"]["gemeldet"] == 100       # Vorlauf 0 zaehlt nicht
    assert kb.regen_auswerten(flog, 2)["zeilen"][1]["gemeldet"] is None


def test_sicht_kalibrierung_inversion_und_gewichte():
    import numpy as np
    import visibility as vis
    f1 = vis.feats(2.0, 1.0, 90, 5, 20, 100, 9, 8.0, t850=5.0)
    f2 = vis.feats(2.0, 1.0, 90, 5, 20, 100, 9, 8.0, t850=None)
    assert len(f1) == vis.NFEAT == 10 and f1[-1] == pytest.approx(0.3) and f2[-1] == 0.0
    # Staerker gewichtete Klasse dominiert die Vorhersage
    X = np.array([f1] * 10 + [f1] * 10)
    y = np.array([5] * 10 + [0] * 10)
    m = vis.fit_softmax(X, y, weights=[1.0] * 10 + [0.2] * 10, iters=300)
    p = vis.predict_p(m, [f1])[0]
    assert p[5] > p[0]

