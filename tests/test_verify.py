"""Verifikation: Prognoselog gegen Beobachtung/Wahrheit, Kennzahlen, Modellvergleich."""
import json
from datetime import datetime, timedelta, timezone

import fixtures as fx
import metarlib as ml
import verify
from fixtures import CFG, m, make_ctx
from fwutil import iso

BAD = [m("EDJA", "1050", 0.5, [("OVC", 100)], "FG", 1, 1), m("ETSL", "1050", 0.8, [("OVC", 200)], "BR", 1, 1),
       m("EDMA", "1050", 1.2, [("OVC", 300)], "BR", 1, 1), m("ETHL", "1050", 0.9, [("OVC", 200)], "FG", 1, 1)]
NOW = datetime(2026, 12, 8, 10, 50, tzinfo=timezone.utc)
T = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)


def _flog(level, basis=3000, vis=9.0, leads=(1, 2, 3), p=0.9):
    return [{"issued": iso(T - timedelta(hours=L)), "run": "x",
             "hours": [{"t": iso(T), "basis_ft": basis, "vis_km": vis, "level": level, "p_gruen": p, "p_nicht_rot": 0.95}]} for L in leads]


def _run(tmp_path, ctx, flog, webcam=None, now=NOW):
    (tmp_path / "webcam_features.json").write_text(json.dumps(webcam or []), encoding="utf-8")
    return verify.run(str(tmp_path), CFG, ctx["obs"], flog, now, {}, agg=ctx["agg"], cmp_now=None)


def test_falsch_gruen_ersatz_wird_gezaehlt_aber_nicht_bewertet(tmp_path):
    ctx = make_ctx(NOW, BAD, n=4)
    v = _run(tmp_path, ctx, _flog(0))
    kz = v["kennzahlen"]
    assert kz["n_bewertet"] == 3
    assert kz["falsch_gruen_umgebung_ersatz"] == {"n": 3, "rate": 1.0, "hinweis": kz["falsch_gruen_umgebung_ersatz"]["hinweis"]}
    assert kz["falsch_gruen_rate"] is None and "zu wenig" in kz["aussage"]            # n < 20: kein Urteil


def test_ednh_wahrheit_hat_vorrang_vor_umgebungsersatz(tmp_path):
    ctx = make_ctx(NOW, BAD, n=4)
    wh = [{"t": "2026-12-08T10:10Z", "sicht_klasse": ">8"}]                          # Webcam: EDNH offen, obwohl Umgebung Nebel
    v = _run(tmp_path, ctx, _flog(0), wh)
    kz = v["kennzahlen"]
    assert kz["falsch_gruen_ednh"] == {"n": 3, "rate": 0.0} and kz["falsch_gruen_umgebung_ersatz"]["n"] == 0
    f = kz["umgebung_schlecht_ednh_offen"]
    assert f["n"] == 3 and f["n_ednh_offen"] == 3 and f["trefferquote"] is None       # n < 10: keine Quote


def test_falsch_rot_nur_bei_sicht_basis_gruenden(tmp_path):
    ctx = make_ctx(NOW, fx.CLEAR_DAY, n=4)
    v = _run(tmp_path, ctx, _flog(2, basis=300, vis=0.8))
    kz = v["kennzahlen"]
    assert kz["falsch_rot_umgebung_ersatz"]["n"] == 3 and kz["falsch_rot_umgebung_ersatz"]["rate"] == 1.0      # Prognose rot, Umgebung klar
    v2 = _run(tmp_path, ctx, _flog(2, basis=3000, vis=9.0))                          # rot wegen Wind o. a. -> nicht Teil dieser Kennzahl
    assert v2["kennzahlen"]["falsch_rot_umgebung_ersatz"]["n"] == 0


def test_nachtstunden_und_stufe3_werden_nicht_bewertet(tmp_path):
    ctx = make_ctx(NOW, BAD, n=4)
    v = _run(tmp_path, ctx, _flog(3))
    assert v["kennzahlen"]["n_bewertet"] == 0


def test_je_vorlauf_fehler(tmp_path):
    ctx = make_ctx(NOW, fx.CLEAR_DAY, n=4)
    v = _run(tmp_path, ctx, _flog(0, basis=4000, vis=9.0, leads=(1, 6)))
    jl = v["kennzahlen"]["je_vorlauf_h"]
    assert set(jl) == {"1", "6"} and jl["1"]["n"] == 1 and jl["1"]["basis_mae_ft"] is not None


def test_zweiter_lauf_zaehlt_dieselbe_stunde_nicht_doppelt(tmp_path):
    ctx = make_ctx(NOW, BAD, n=4)
    _run(tmp_path, ctx, _flog(0))
    v = _run(tmp_path, ctx, _flog(0))
    assert v["kennzahlen"]["n_bewertet"] == 3


def test_modellvergleich_bericht_erst_nach_7_tagen():
    fehler = {f"2026-12-0{d}T10:00Z": {"icon_d2": {"vis": {"1": 1.0}, "spread": {"1": 0.5}}, "icon_eu": {"vis": {"1": 2.0}, "spread": {"1": 0.5}}} for d in range(1, 7)}
    r = verify.model_report(fehler, datetime(2026, 12, 8, tzinfo=timezone.utc))
    assert not r["bericht_bereit"] and "Sammelphase" in r["bericht"]
    fehler["2026-12-07T10:00Z"] = fehler["2026-12-01T10:00Z"]
    r = verify.model_report(fehler, datetime(2026, 12, 8, tzinfo=timezone.utc))
    assert r["bericht_bereit"] and r["variablen"]["vis"]["besser"] == "ICON-D2" and r["variablen"]["spread"]["besser"] == "gleichwertig"


def test_modell_gegen_messung_ohne_werte_am_sichtdeckel(tmp_path):
    ctx = make_ctx(NOW, BAD, n=4)
    d24 = _run(tmp_path, ctx, _flog(0, vis=10.0))["24h"]                  # Vorhersage am Deckel: kein Sichtvergleich
    assert d24["n_sicht"] == 0 and d24["sicht_median_km"] is None and d24["min_n"] == 6 and d24["stationen"]
    assert _run(tmp_path / "..", ctx, _flog(0, vis=8.0))["24h"]["n_sicht"] >= 1
