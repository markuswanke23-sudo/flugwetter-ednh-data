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
