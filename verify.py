"""Verifikation (Phase 0: Portierung der bestehenden 24-h-Fehlerstatistik, Phase 4 baut sie aus)."""
import json
import os
import statistics
from datetime import datetime, timedelta, timezone

import metarlib as ml
from fwutil import iso, parse_iso


def run(out_dir, cfg, obs, flog, now, bew):
    p = os.path.join(out_dir, "verification.json")
    try:
        with open(p, encoding="utf-8") as f:
            v = json.load(f)
    except Exception:  # noqa: BLE001
        v = {}
    samples = v.get("samples", {})
    use = [o for o in obs if o["in_filter"]]
    if use:
        hk = max(o["t"] for o in use).strftime("%Y-%m-%dT%H:00Z")
        ob_base = ml.worst2([(min(o["base"], 5000), o["km"], o["gewicht"]) for o in use])
        ob_vis = ml.worst2([(o["vis"], o["km"], o["gewicht"]) for o in use if o["vis"] is not None])
        fb, fv = [], []
        for e in flog:
            lead = (now - parse_iso(e["issued"])).total_seconds() / 3600
            if lead < 1:
                continue
            for h in e["hours"]:
                if h["t"] == hk:
                    if h.get("basis_ft") is not None:
                        fb.append(min(h["basis_ft"], 5000))
                    if h.get("vis_km") is not None:
                        fv.append(min(h["vis_km"], 10.0))
        s = {}
        if fb and ob_base is not None:
            s["basis_err"] = round(statistics.mean(fb) - ob_base)
        if fv and ob_vis is not None:
            s["sicht_err"] = round(statistics.mean(fv) - ob_vis, 2)
        if s:
            s["n_prog"] = len(fb) or len(fv)
            samples[hk] = s
    cut = (now - timedelta(days=30)).strftime("%Y-%m-%dT%H:00Z")
    samples = {k: x for k, x in samples.items() if k >= cut}
    c24 = (now - timedelta(hours=24)).strftime("%Y-%m-%dT%H:00Z")
    rec = [x for k, x in samples.items() if k >= c24]
    be = [x["basis_err"] for x in rec if "basis_err" in x]
    se = [x["sicht_err"] for x in rec if "sicht_err" in x]
    d24 = {"n_basis": len(be), "n_sicht": len(se),
           "basis_bias_ft": round(statistics.mean(be)) if be else None, "basis_mae_ft": round(statistics.mean(abs(x) for x in be)) if be else None,
           "sicht_bias_km": round(statistics.mean(se), 1) if se else None, "sicht_median_km": round(statistics.median(se), 1) if se else None,
           "sicht_mae_km": round(statistics.mean(abs(x) for x in se), 1) if se else None}
    out = {**{k: v[k] for k in v if k not in ("stand", "hinweis", "24h", "samples")}, "stand": iso(now),
           "hinweis": "Fehler = Modell - Beobachtung (+ = Modell zu hoch bzw. zu optimistisch); Basis in ft AGL EDNH (bei 5000 ft gekappt), Sicht in km (bei 10 km gekappt)",
           "24h": d24, "samples": samples}
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, p)
    return out
