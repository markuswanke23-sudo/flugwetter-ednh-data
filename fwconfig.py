"""Zentrale Konfiguration laden (flugwetter_config.json) und abgeleitete Konstanten."""
import json
import math
import os

HERE = os.path.dirname(os.path.abspath(__file__))
M2FT = 3.28084
NONE_FT = 9999


def load(path=None):
    path = path or os.environ.get("FLUGWETTER_CONFIG") or os.path.join(HERE, "flugwetter_config.json")
    with open(path, encoding="utf-8") as f:
        return platz_minima(json.load(f))


def orange_basis_ft(cfg, platz):
    """Untergrenze "eingeschraenkt fliegbar": Platzrundenhoehe des Platzes + Aufschlag, auf volle 100 ft aufgerundet."""
    pr = cfg["platzrunde"]
    hoehe = platz.get("circuit_height_ft_agl") or pr["platzrunde_standard_ft_agl"]
    return int(math.ceil((hoehe + pr["orange_ueber_platzrunde_ft"]) / 100.0) * 100)


def platz_minima(cfg):
    """Orange-Grenzen (platzrunde.gelb, auch modi.vfr) aus Platzrundenhoehe und sicht_orange_km fuer cfg["platz"] eintragen."""
    pr = cfg.get("platzrunde") or {}
    if "sicht_orange_km" not in pr:                       # Testkonfigurationen ohne Platzbezug bleiben, wie sie sind
        return cfg
    pr["gelb"] = {**pr.get("gelb", {}), "basis_agl_ft": orange_basis_ft(cfg, cfg["platz"]), "sicht_km": pr["sicht_orange_km"]}
    vfr = (cfg.get("modi") or {}).get("vfr")
    if vfr:
        vfr["gelb"] = dict(pr["gelb"])
    return cfg


def elev_ft(cfg):
    return cfg["platz"]["elev_m"] * M2FT


def klima(icao, path=None):
    """Klimatologie des Platzes aus klima.json (tools/klima.py) oder None -> {"station", "quelle", "zeitraum", "monate", "monate_nvfr"}"""
    try:
        with open(path or os.path.join(HERE, "klima.json"), encoding="utf-8") as f:
            k = json.load(f)
    except (OSError, ValueError):
        return None
    p = k.get("plaetze", {}).get(icao)
    return None if p is None else {"quelle": k.get("quelle"), "zeitraum": k.get("zeitraum"), **p}
