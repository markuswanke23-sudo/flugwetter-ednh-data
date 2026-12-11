from datetime import datetime, timedelta, timezone

import pytest
import rating as rt
from fixtures import CFG, CAL_EDGES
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
    pg, pn, lvl, xw, g = rt.wind_probs(CFG, 5, 8, 260)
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


def test_windgrund_nennt_das_ensemble_wenn_das_modell_unter_der_grenze_liegt():
    import json
    from pathlib import Path
    import rating as rt
    cfg = json.loads((Path(rt.__file__).parent / "flugwetter_config.json").read_text(encoding="utf-8"))
    out = rt.rate_hour(cfg, {"t": datetime(2026, 12, 11, 12, tzinfo=timezone.utc), "lead": 0, "base": None, "vis": None,
                             "wind": (0.0, 0.8, 0, 6, 15), "pp": 0, "night": "tag"})
    text = next(g["text"] for g in out["grund"] if g["art"] == "wind")
    assert "0 % der Ensemble-Läufe" in text and "unter Böen 18 kt" in text and "Modell: Böen 15 kt" in text
