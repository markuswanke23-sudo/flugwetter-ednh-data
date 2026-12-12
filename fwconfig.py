"""Zentrale Konfiguration laden (flugwetter_config.json) und abgeleitete Konstanten."""
import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
M2FT = 3.28084
NONE_FT = 9999


def load(path=None):
    path = path or os.environ.get("FLUGWETTER_CONFIG") or os.path.join(HERE, "flugwetter_config.json")
    with open(path, encoding="utf-8") as f:
        return json.load(f)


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
