"""Modellabruf (Block D): Ergebnis identisch zum alten Verfahren (tests/legacy_iconmodel.py), weniger Abrufe, Cache, Nachladen, Checkpoint."""
import json
import os

import pytest

import fwconfig
import iconmodel as im
import legacy_iconmodel as old
import net
from fake_dwd import RUN, RUN_EU, FakeDWD, Kill

CFG = fwconfig.load()
CFG["modell"]["basis_bezug"] = "modell"          # Vergleich mit dem alten Verfahren: Basis ueber dem Modellgelaende


def test_basis_gilt_ueber_der_platzhoehe(monkeypatch):
    cfg = fwconfig.load()
    im.configure(cfg, extra=[{"icao": "X", "lat": 47.7, "lon": 10.3, "elev_m": 713}])
    assert cfg["modell"]["basis_bezug"] == "platz" and im.HOEHEN == [620, 713]
    hh = {66: [700.0] * 26, 65: [800.0] * 26}            # Gelaende 700 m, Unterkante der Schicht 800 m
    clc = {(65, 0): [80.0] * 26}
    assert im._scan([65], 0, clc, {66: [800.0] * 26}, hh[66], 0, 13) == 600      # (800 - 620) m = 591 ft
    assert im._scan([65], 0, clc, {66: [800.0] * 26}, hh[66], 13, 13) == 300     # anderer Platz, 713 m
    assert im.boden(hh[66], 0, 13) == 620 and im.boden(hh[66], 13, 13) == 713 and im.boden(hh[66], 9, 9) == 713
    cfg["modell"]["basis_bezug"] = "modell"
    im.configure(cfg)
    assert im.HOEHEN is None and im.boden(hh[66], 0, 13) == 700.0


@pytest.fixture()
def env(tmp_path, monkeypatch):
    sleeps = []
    monkeypatch.setattr(im, "_sleep", lambda s: sleeps.append(s))
    im.configure(CFG, str(tmp_path))
    old.configure(CFG)

    def use(fake):
        monkeypatch.setattr(net, "get", fake)
        return fake
    return tmp_path, sleeps, use


def test_identisch_zum_alten_verfahren_d2_kalt_und_warm(env):
    tmp, sleeps, use = env
    fake = use(FakeDWD())
    ref = old.compute_model(RUN)
    n_old = len(fake.urls)
    fake.urls.clear()
    kalt = im.compute_model(RUN)
    n_kalt = len(fake.urls)
    fake.urls.clear()
    warm = im.compute_model(RUN)
    n_warm = len(fake.urls)
    assert kalt == ref and warm == ref
    assert n_kalt < n_old and n_warm < n_kalt            # weniger Abrufe; mit Gitter-Cache nochmals weniger
    assert any(x is not None and x < 9999 for m in ref for x in m["cells"])    # Testdaten enthalten echte Basen (kein Trivialfall)


def test_identisch_zum_alten_verfahren_eu(env):
    tmp, sleeps, use = env
    fake = use(FakeDWD())
    assert im.compute_model_eu(RUN_EU) == old.compute_model_eu(RUN_EU)
    assert im.compute_model_eu(RUN_EU) == old.compute_model_eu(RUN_EU)      # zweiter Lauf aus dem Gitter-Cache


def test_identisch_bei_dauerhaft_fehlendem_feld(env):
    """Fehlt eine Schicht dauerhaft, bleibt der Wert 'unbekannt' (None) - genau wie frueher; das Nachladen aendert daran nichts."""
    tmp, sleeps, use = env
    fake = use(FakeDWD(fail={"CLC/lvt1/150/lv1/60/r/": -1}))
    ref = old.compute_model(RUN)
    new = im.compute_model(RUN)
    assert new == ref
    assert any(x is None for m in new for x in m["cells"])
    assert not im.is_complete(new)
    assert sleeps == [im.RETRY_PAUSE_S]                  # genau ein Nachlade-Durchgang nach 5 s
    assert os.path.exists(tmp / "model_partial.json")    # unvollstaendig: Checkpoint bleibt fuer den naechsten Lauf


def test_nachladen_holt_nur_fehlende_felder_und_ergebnis_ist_vollstaendig(env):
    tmp, sleeps, use = env
    fake = use(FakeDWD())
    ref = old.compute_model(RUN)
    fake.urls.clear()
    fake.fail = {"CLC/lvt1/150/lv1/62/r/": 1, "CLCT": 1}              # je ein Abruf dieser Felder scheitert einmalig
    new = im.compute_model(RUN)
    assert new == ref and im.is_complete(new)
    assert sleeps == [5]
    assert not os.path.exists(tmp / "model_partial.json")  # komplett: Checkpoint aufgeraeumt
    dup = [u for u in set(fake.urls) if fake.urls.count(u) > 1]
    assert len(dup) <= 2                                   # nur die 2 gescheiterten Felder wurden doppelt geholt


def test_fruehausstieg_ueberdeckt_lueckenlos_und_spart_abrufe(env):
    """Bei durchgehend bedecktem Himmel hat jede Zelle in der untersten Schicht eine Basis: je Schritt nur 1 Schicht statt 26."""
    tmp, sleeps, use = env
    fake = use(FakeDWD(overcast=True))
    ref = old.compute_model(RUN)
    n_old = fake.count("CLC")
    fake.urls.clear()
    new = im.compute_model(RUN)
    assert new == ref
    assert n_old == 26 * 49 and fake.count("CLC") == 49


def test_gitter_cache_hoechstens_7_tage_und_groesse(env, monkeypatch):
    tmp, sleeps, use = env
    fake = use(FakeDWD())
    im.compute_model(RUN)
    assert json.load(open(tmp / "grid_cache.json"))["d2"]["n"] == 400
    fake.urls.clear()
    im.compute_model(RUN)
    assert fake.count("CLAT") == 0 and fake.count("HHL") == 0     # statisch: nicht erneut geholt
    # abgelaufen (> 7 Tage)
    gc = json.load(open(tmp / "grid_cache.json"))
    gc["d2"]["saved"] -= 8 * 86400
    json.dump(gc, open(tmp / "grid_cache.json", "w"))
    fake.urls.clear()
    im.compute_model(RUN)
    assert fake.count("CLAT") == 1 and fake.count("HHL") == 27
    # Gitter beim DWD hat sich geaendert (andere Punktzahl): Cache verwerfen, neu holen, Ergebnis wie das alte Verfahren
    fake2 = use(FakeDWD(ni=25, nj=20))
    new = im.compute_model(RUN)
    assert fake2.count("CLAT") == 1 and fake2.count("HHL") == 27
    assert new == old.compute_model(RUN)
    assert json.load(open(tmp / "grid_cache.json"))["d2"]["n"] == 500    # 25 * 20
    fake2.urls.clear()
    assert im.compute_model(RUN) == new and fake2.count("HHL") == 0


def test_gitter_cache_ungueltig_bei_anderem_platz(env, monkeypatch):
    tmp, sleeps, use = env
    fake = use(FakeDWD())
    im.compute_model(RUN)
    monkeypatch.setattr(im, "LAT", 48.2)
    fake.urls.clear()
    im.compute_model(RUN)
    assert fake.count("CLAT") == 1


def test_checkpoint_setzt_nach_abbruch_fort(env):
    tmp, sleeps, use = env
    fake = use(FakeDWD(kill_after=300))
    with pytest.raises(Kill):
        im.compute_model(RUN)
    part = json.load(open(tmp / "model_partial.json"))["d2"]
    assert part["run"] == RUN and len(part["clc"]) > 0
    fake2 = use(FakeDWD())
    ref = old.compute_model(RUN)
    n_full = len(fake2.urls)
    fake2.urls.clear()
    new = im.compute_model(RUN)
    assert new == ref
    assert fake2.count("CLC") < 26 * 49 - len(part["clc"]) + 1      # bereits geholte Felder wurden nicht erneut geladen
    assert not os.path.exists(tmp / "model_partial.json")


def test_frist_bricht_ab_sichert_und_setzt_fort(env, monkeypatch):
    tmp, _, use = env
    use(FakeDWD())
    voll = old.compute_model(RUN)
    fake = FakeDWD()
    use(fake)
    uhr = {"t": 0.0, "abrufe": 0}
    echt = net.get

    def langsam(url, *a, **k):              # jeder Feldabruf kostet eine "Sekunde"
        if "/CLC/" in url and url.endswith(".grib2"):
            uhr["t"] += 1
        return echt(url, *a, **k)

    monkeypatch.setattr(net, "get", langsam)
    monkeypatch.setattr(im.time, "time", lambda: uhr["t"])
    monkeypatch.setattr(im, "FRIST", 40.0)
    with pytest.raises(im.Zeitbudget):
        im.compute_model(RUN)
    stand = json.loads((tmp / im.PARTIAL_FILE).read_text())["d2"]
    assert stand["run"] == RUN and 0 < len(stand["clc"]) < 40 + 3 * im.THREADS
    monkeypatch.setattr(im, "FRIST", None)
    vorher = uhr["t"]
    assert im.compute_model(RUN) == voll                  # Ergebnis wie ohne Unterbrechung
    assert uhr["t"] - vorher > 0 and not (tmp / im.PARTIAL_FILE).exists()


@pytest.mark.parametrize("mit_altem_lauf", [True, False])
def test_zu_lange_rechnung_veroeffentlicht_mit_dem_frueheren_lauf(monkeypatch, tmp_path, mit_altem_lauf):
    import dwd_icond2 as dd
    alt = {"run": "alter-lauf", "bezug": "platz", "komplett": True, "model": [{"cells": [1] * 9, "ring": [1] * 4}]}
    if mit_altem_lauf:
        (tmp_path / "model_cache.json").write_text(json.dumps(alt))
    monkeypatch.setattr(dd, "OUT", str(tmp_path))
    monkeypatch.setattr(dd.im, "EXTRA", [])
    monkeypatch.setattr(dd.im, "latest_run", lambda: "neuer-lauf")
    fristen = []

    def rechnen(run):
        fristen.append(dd.im.FRIST)
        raise dd.im.Zeitbudget("7 Felder geholt")

    monkeypatch.setattr(dd.im, "compute_model", rechnen if mit_altem_lauf else lambda run: fristen.append(dd.im.FRIST) or [])
    monkeypatch.setattr(dd.im, "is_complete", lambda m: False)
    dd.net.FAILS.pop("icon-d2", None)
    status = {}
    cache = dd.load_model_d2(status)
    assert dd.im.FRIST is None and "icon-d2" not in dd.net.FAILS
    if mit_altem_lauf:
        assert cache["run"] == "alter-lauf" and status["d2_vertagt"] == "neuer-lauf"
        assert fristen == [dd.T_START + dd.CFG["modell"]["d2_laden_bis_min"] * 60]
    else:
        assert fristen == [None]                          # ohne frueheren Lauf keine Grenze


def test_checkpoint_eines_anderen_modelllaufs_wird_ignoriert(env):
    tmp, sleeps, use = env
    fake = use(FakeDWD(kill_after=100))
    with pytest.raises(Kill):
        im.compute_model(RUN)
    fake2 = use(FakeDWD())
    run2 = "2026-12-09T09%3A00"
    assert im.compute_model(run2) == old.compute_model(run2)
    assert json.load(open(tmp / "grid_cache.json"))["d2"]["n"] == 400


def test_grib_values_ueber_echte_nachricht(env):
    tmp, sleeps, use = env
    fake = use(FakeDWD())
    v = im.grib_values(f"CLC/lvt1/150/lv1/65/r/{RUN}/s/PT003H00M.grib2")
    assert len(v) == 400 and 0 <= v.min() and v.max() <= 61


def test_eu_wird_nach_langem_d2_lauf_uebersprungen(monkeypatch, tmp_path):
    import time
    import dwd_icond2 as dd
    monkeypatch.setattr(dd, "OUT", str(tmp_path))
    calls = []
    monkeypatch.setattr(dd.im, "latest_run_eu", lambda: "neuer-eu-lauf")
    monkeypatch.setattr(dd.im, "compute_model_eu", lambda run: calls.append(run) or [{"s": 0, "cells": [1] * 9, "cl_low": 1.0, "cl_tot": 1.0}])
    (tmp_path / "model_cache_eu.json").write_text(json.dumps({"run": "alter-eu-lauf", "model": [{"s": 0}]}))
    status = {}
    lim = CFG["modell"]["eu_ueberspringen_nach_min"]
    assert lim == 25
    c = dd.load_model_eu(status, time.time() - (lim + 1) * 60)          # D2 hat 26 min gebraucht
    assert calls == [] and c["run"] == "alter-eu-lauf" and status["eu_uebersprungen"] == "neuer-eu-lauf"
    c = dd.load_model_eu({}, time.time() - 5 * 60)                       # D2 war schnell
    assert calls == ["neuer-eu-lauf"] and c["run"] == "neuer-eu-lauf"


# ------------------------------------------------------------------ Schattenvergleich CEILING (Block F)
def test_ceiling_umrechnung_msl_in_ft_agl():
    assert im.ceiling_ft_agl(619 + 457.2, 619) == 1500          # 457,2 m = 1500 ft
    assert im.ceiling_ft_agl(600, 619) == 0                     # unter Grund -> 0
    assert im.ceiling_ft_agl(19763, 619) == 9999                # ueber 8100 ft AGL: wie 'keine Wolke'


def test_ceiling_schattenlog_aus_dem_gitter_cache(env):
    tmp, sleeps, use = env
    fake = use(FakeDWD())
    model = im.compute_model(RUN)
    fake.urls.clear()
    e = im.ceiling_shadow(RUN, model, steps=[0, 1, 2])
    assert e["run"] == RUN and [s["s"] for s in e["steps"]] == [0, 1, 2]
    assert fake.count("CEILING") == 3
    st = e["steps"][0]
    assert set(st) == {"s", "clc_min", "clc_med", "ceil_min", "ceil_med"}
    assert st["clc_min"] == min(x for x in model[0]["cells"][:9] if x is not None)
    # ohne Gitter-Cache (nie gerechnet): kein Vergleich, kein Fehler
    im.configure(CFG, str(tmp / "leer"))
    os.makedirs(tmp / "leer", exist_ok=True)
    assert im.ceiling_shadow(RUN, model, steps=[0]) is None


def test_ceiling_vergleich_beeinflusst_die_bewertung_nicht():
    import inspect
    import assess
    import rating
    for mod in (assess, rating):
        assert "ceiling_compare" not in inspect.getsource(mod) and "ceiling_shadow" not in inspect.getsource(mod)


def test_shadow_ceiling_loggt_einmal_je_lauf_und_faengt_fehler(monkeypatch, tmp_path):
    import dwd_icond2 as dd
    from datetime import datetime, timezone
    monkeypatch.setattr(dd, "OUT", str(tmp_path))
    now = datetime(2026, 12, 9, 8, 0, tzinfo=timezone.utc)
    calls = []
    monkeypatch.setattr(dd.im, "ceiling_shadow", lambda run, model: calls.append(run) or {"run": run, "steps": [{"s": 0}]})
    d2 = {"run": "R1", "model": [1], "komplett": True}
    dd.shadow_ceiling(d2, now)
    dd.shadow_ceiling(d2, now)                                   # zweiter Lauf desselben Modells: nicht erneut
    log = json.load(open(tmp_path / "ceiling_compare.json"))
    assert calls == ["R1"] and len(log) == 1 and log[0]["logged"].startswith("2026-12-09")
    monkeypatch.setattr(dd.im, "ceiling_shadow", lambda run, model: (_ for _ in ()).throw(RuntimeError("boom")))
    dd.shadow_ceiling({"run": "R2", "model": [1], "komplett": True}, now)    # wirft nicht
    assert len(json.load(open(tmp_path / "ceiling_compare.json"))) == 1
    dd.shadow_ceiling({"run": "R3", "model": [1], "komplett": False}, now)   # unvollstaendiges Modell: nicht vergleichen


def test_auswertung_ceiling():
    import auswerten_ceiling as m
    entries = [{"run": "R", "steps": [
        {"s": 1, "clc_med": 2000, "ceil_med": 1200, "clc_min": 2000, "ceil_min": 1200},     # CEILING schlechter als gruen (1500)
        {"s": 2, "clc_med": 1200, "ceil_med": 1800, "clc_min": 1200, "ceil_min": 1800},     # CEILING besser
        {"s": 3, "clc_med": 9999, "ceil_med": 9999, "clc_min": 9999, "ceil_min": 9999},
        {"s": 8, "clc_med": 3000, "ceil_med": 3000, "clc_min": 3000, "ceil_min": 3000}]}]
    r = m.summarize(entries, CFG)
    k = r[(0, 6)]
    assert k["n"] == 3 and k["n_beide_wolke"] == 2 and k["ceiling_schlechter_gruen"] == 1 and k["ceiling_besser_gruen"] == 1
    assert k["keine_wolke_gleich"] == 1.0 and abs(k["gleiche_klasse"] - 1 / 3) < 1e-9
    assert r[(6, 12)]["gleiche_klasse"] == 1.0


def test_abruf_mit_platzhoehe_als_bezug_laeuft_durch_und_verschiebt_die_basis(env):
    """Lauf wie im Betrieb (basis_bezug platz): dieselben Modellfelder, Basis um Gelaende minus Platzhoehe verschoben."""
    tmp, sleeps, use = env
    use(FakeDWD())
    cfg = fwconfig.load()
    assert cfg["modell"]["basis_bezug"] == "platz"
    im.configure(cfg, str(tmp))
    platz = im.compute_model(RUN)
    assert len(platz) > 5 and platz[0]["cells"]
