"""Regelversion: Kennung der Bewertungsregeln. Sie steht in jedem gespeicherten Lauf (icond2.json, trend_log.json, forecast_log.json);
der Vergleich mit gestern (Pfeil) vergleicht nur Laeufe mit derselben Kennung - sonst zeigte er Regelaenderungen als Wetteraenderung.

Berechnet aus dem Code der Bewertung (Syntaxbaum ohne Docstrings, Kommentare und Formatierung zaehlen nicht) und den
Konfigurationswerten, die in die Bewertung eingehen."""
import ast
import hashlib
import json
import os

DATEIEN = ("rating.py", "assess.py", "metarlib.py", "visibility.py", "fwutil.py", "umland.py", "nebel.py")
SCHLUESSEL = ("platz", "platzrunde", "stufen", "klassen", "tag", "stationen", "metar", "kalibrierung", "nowcast", "aufloesung", "lokal", "modi", "umland")
_DIR = os.path.dirname(os.path.abspath(__file__))


def _ohne_docstrings(baum):
    for knoten in ast.walk(baum):
        rumpf = getattr(knoten, "body", None)
        if isinstance(rumpf, list) and rumpf and isinstance(rumpf[0], ast.Expr) and isinstance(rumpf[0].value, ast.Constant) and isinstance(rumpf[0].value.value, str):
            knoten.body = rumpf[1:]
    return baum


def _ohne_hinweise(x):
    if isinstance(x, dict):
        return {k: _ohne_hinweise(v) for k, v in x.items() if not k.startswith("_")}
    return x


def code_kennung(quelltext):
    return ast.dump(_ohne_docstrings(ast.parse(quelltext)))


def version(cfg, ordner=_DIR):
    h = hashlib.sha256()
    for name in DATEIEN:
        with open(os.path.join(ordner, name), encoding="utf-8") as f:
            h.update(code_kennung(f.read()).encode("utf-8"))
    werte = {k: _ohne_hinweise(cfg.get(k)) for k in SCHLUESSEL}
    werte["chance_deckel_rot"] = (cfg.get("anzeige") or {}).get("chance_deckel_rot")
    werte["modell"] = {k: (cfg.get("modell") or {}).get(k) for k in ("basis_bezug", "om_modell")}
    try:                                                    # Platzrundenhoehen bestimmen die Orange-Grenze je Platz
        with open(os.path.join(ordner, "plaetze.json"), encoding="utf-8") as f:
            werte["platzrunden"] = {p["icao"]: p.get("circuit_height_ft_agl") for p in json.load(f)["plaetze"]}
    except (OSError, ValueError, KeyError):
        pass
    h.update(json.dumps(werte, sort_keys=True, ensure_ascii=False).encode("utf-8"))
    return h.hexdigest()[:10]
