"""Schattenbetrieb ICON-D2-RUC: Laden/Zuordnung in iconmodel.py und Auswertung in auswerten_ruc.py."""
import json
import time

import numpy as np

import auswerten_ruc as ar
import fwconfig
import iconmodel as im
import validate_output as vo

CFG = fwconfig.load()


def _write_grid_cache(tmp_path, elev_m=620.0):
    hhl = {str(l): [elev_m + (66 - l) * 100.0] * 13 for l in range(40, 67)}
    gc = {"d2": {"n": 100, "cells": list(range(13)), "hhl": hhl}}
    (tmp_path / im.GRID_FILE).write_text(json.dumps(gc), encoding="utf-8")


def test_ruc_shadow_zuordnung_und_early_stop(tmp_path, monkeypatch):
    _write_grid_cache(tmp_path, elev_m=620.0)
    im.configure(CFG, str(tmp_path))
    calls = []

    def fake_cells_at(path, cells, base, n):
        assert base == im.BASE_RUC and n == 100
        calls.append(path)
        # Schritt 0: Wolke schon in Schicht 63 (200 m ueber Platz -> ~700 ft); Schritt 1: wolkenfrei
        if "PT000H00M" in path and "/lv1/63/" in path:
            return np.full(len(cells), 80.0)
        return np.zeros(len(cells))

    monkeypatch.setattr(im, "cells_at", fake_cells_at)
    d2_model = [{"cells": [1000 + i * 200] * 9} for i in range(6)]
    res = im.ruc_shadow("2026-12-18T05%3A00", "2026-12-18T03%3A00", d2_model, steps=[0, 1])

    assert res is not None
    assert res["run"] == "2026-12-18T05%3A00" and res["d2_run"] == "2026-12-18T03%3A00"
    assert len(res["steps"]) == 2
    s0, s1 = res["steps"]
    # RUC 05Z +0h == D2 03Z +2h (d2_model[2] = 1400 ft)
    assert s0["t"] == "2026-12-18T05:00Z" and s0["s"] == 0 and s0["d2_s"] == 2
    assert s0["ruc_med"] == 700 and s0["d2_med"] == 1400
    # RUC 05Z +1h == D2 03Z +3h (d2_model[3] = 1600 ft), wolkenfrei -> 9999
    assert s1["t"] == "2026-12-18T06:00Z" and s1["s"] == 1 and s1["d2_s"] == 3
    assert s1["ruc_med"] == im.NONE_FT and s1["d2_med"] == 1600
    # Early-Stop bei Schritt 0: nur Schichten 65, 64, 63 geladen (nicht 62..40)
    s0_calls = [c for c in calls if "PT000H00M" in c]
    assert len(s0_calls) == 3


def test_ruc_shadow_frist_und_fehlender_cache(tmp_path, monkeypatch):
    im.configure(CFG, str(tmp_path))
    assert im.ruc_shadow("2026-12-18T05%3A00", "2026-12-18T03%3A00", [], steps=[0]) is None

    _write_grid_cache(tmp_path)
    monkeypatch.setattr(im, "cells_at", lambda *a, **k: np.zeros(9))
    assert im.ruc_shadow("2026-12-18T05%3A00", "2026-12-18T03%3A00", [], steps=[0], frist=time.time() - 1) is None


def test_auswerten_ruc_kennzahlen_stabilitaet_und_obs():
    entries = [
        {"run": "2026-12-18T05%3A00", "d2_run": "2026-12-18T03%3A00", "steps": [
            {"t": "2026-12-18T08:00Z", "s": 3, "d2_s": 5, "ruc_min": 800, "ruc_med": 900, "d2_min": 1600, "d2_med": 1800},
            {"t": "2026-12-18T09:00Z", "s": 4, "d2_s": 6, "ruc_min": 2000, "ruc_med": 2200, "d2_min": 2000, "d2_med": 2200},
        ]},
        {"run": "2026-12-18T06%3A00", "d2_run": "2026-12-18T03%3A00", "steps": [
            {"t": "2026-12-18T08:00Z", "s": 2, "d2_s": 5, "ruc_min": 1600, "ruc_med": 1800, "d2_min": 1600, "d2_med": 1800},
            {"t": "2026-12-18T09:00Z", "s": 3, "d2_s": 6, "ruc_min": 2000, "ruc_med": 2200, "d2_min": 2000, "d2_med": 2200},
        ]},
    ]
    sm = ar.summarize(entries, CFG, "med")
    b0 = sm[(0, 6)]
    assert b0["n"] == 4
    assert b0["ruc_schlechter_gelb"] == 1 and b0["ruc_schlechter_gruen"] == 1

    st = ar.stability(entries, CFG, "med")
    assert st["n"] == 2 and st["wechsel"] == 1 and st["sprung_gruen_rot"] == 1

    flog = [
        {"ref": {"t": "2026-12-18T07:50Z", "basis_ft": 1000}},
        {"ref": {"t": "2026-12-18T09:05Z", "basis_ft": 2500}},
    ]
    obs = ar.obs_by_hour(flog)
    assert obs == {"2026-12-18T08:00Z": 1000.0, "2026-12-18T09:00Z": 2500.0}
    cmp = ar.compare_with_obs(entries, obs, CFG, "med")[(0, 6)]
    assert cmp["n"] == 4
    assert cmp["ruc"]["treffer"] == 0.75 and cmp["d2"]["treffer"] == 0.5
    assert cmp["ruc"]["falsch_gruen"] == 0.25 and cmp["d2"]["falsch_gruen"] == 0.5


def test_validate_output_erlaubt_ruc_compare():
    assert "ruc_compare.json" in vo.DATA_FILES


def test_merge_ruc_und_compare_entry():
    t0_d2 = im.run_time("2026-12-18T03%3A00")
    t0_ruc = im.run_time("2026-12-18T06%3A00")
    d2_model = [{"cells": [1000] * 9, "ring": [1000] * 4} for _ in range(32)]
    ruc_model = [{"cells": [3000] * 9, "ring": [3000] * 4} for _ in range(28)]

    base = im.samples_d2(d2_model, t0_d2)
    ring = im.ring_d2(d2_model, t0_d2)
    im.merge_ruc(base, ring, ruc_model, t0_ruc, max_h=24)

    # Innerhalb 0..24 h ab RUC-Lauf (06Z..06Z+24h) gilt RUC (3000 ft)
    assert base["2026-12-18T06:00Z"][0] == 3000 and ring["2026-12-18T06:00Z"][0] == 3000
    assert base["2026-12-19T06:00Z"][0] == 3000
    # Danach (+25h = 07Z am Folgetag) bleibt ICON-D2 (1000 ft) erhalten
    assert base["2026-12-19T07:00Z"][0] == 1000 and ring["2026-12-19T07:00Z"][0] == 1000

    entry = im.ruc_compare_entry("2026-12-18T06%3A00", ruc_model, "2026-12-18T03%3A00", d2_model)
    assert entry is not None and len(entry["steps"]) == 28
    assert entry["steps"][0]["t"] == "2026-12-18T06:00Z" and entry["steps"][0]["d2_s"] == 3
    assert entry["steps"][0]["ruc_med"] == 3000 and entry["steps"][0]["d2_med"] == 1000


def test_plaetze_model_nutzt_ruc_fuer_weitere_plaetze():
    import plaetze
    t0_d2 = im.run_time("2026-12-18T03%3A00")
    t0_ruc = im.run_time("2026-12-18T06%3A00")
    d2 = {"komplett": True, "model": [{"cells": [900] * 9, "ring": [900] * 4, "plaetze": {"EDJA": [1100] * 13}} for _ in range(32)]}
    ruc = {"komplett": True, "model": [{"cells": [900] * 9, "ring": [900] * 4, "plaetze": {"EDJA": [3500] * 13}} for _ in range(28)]}
    _, mod = plaetze._model(d2, {}, t0_d2, None, "EDJA", 1.0, ruc=ruc, t0r=t0_ruc, ruc_h=24)
    assert mod["lauf"] == "2026-12-18T06:00Z"
    assert mod["base"]["2026-12-18T06:00Z"][0] == 3500 and mod["ring"]["2026-12-18T06:00Z"][0] == 3500
    assert mod["base"]["2026-12-19T07:00Z"][0] == 1100


