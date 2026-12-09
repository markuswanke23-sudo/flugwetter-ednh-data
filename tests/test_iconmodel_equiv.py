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
