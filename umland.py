"""Referenzplaetze (METAR in der Umgebung). Sie veraendern keinen Wert am Platz: keine Korrektur, keine Deckel, keine Stufe, keine Chance.

Einzige Verwendung: der Hinweis "Umland meldet schlechter", wenn mehrere Referenzplaetze im Luv- oder Nachbarsektor deutlich schlechter
melden als das Modell am Platz zeigt; steht der Platz im Luv, mit grober Ankunftszeit (Entfernung / Windgeschwindigkeit).
"""
import metarlib as ml
from fwutil import haversine_km, peilung


def referenzen(cfg, obs):
    """Referenzplaetze mit frischer Meldung. obs = latest_per_station() fuer diesen Platz."""
    platz = cfg["platz"]
    wunsch = platz.get("referenz")
    meta = ml.station_meta(cfg)
    out = []
    for o in obs:
        if o["ic"] == platz["icao"] or (o["ic"] not in wunsch if wunsch else not o["in_filter"]):
            continue
        s = meta[o["ic"]]
        out.append({"ic": o["ic"], "name": o["name"], "km": o["km"], "peilung": peilung(platz["lat"], platz["lon"], s["lat"], s["lon"]),
                    "basis": o["base_agl"], "sicht": o["vis"], "dunst": o["fog"]})
    return out


def _abstand(a, b):
    return abs((a - b + 180) % 360 - 180)


def _schwere(cfg, r):
    """0 unauffaellig, 1 deutlich schlechter (Sicht/Dunst), 2 IFR (Basis unter der Grenze oder sehr schlechte Sicht)"""
    u = cfg["umland"]
    if (r["basis"] is not None and r["basis"] < u["hinweis_basis_ft"]) or (r["sicht"] is not None and r["sicht"] < cfg["platzrunde"]["gelb"]["sicht_km"]):
        return 2
    if (r["sicht"] is not None and r["sicht"] < u["hinweis_sicht_km"]) or r["dunst"]:
        return 1
    return 0


def lage(cfg, basis, sicht, dunst=False):
    """Schwere am Platz nach denselben Merkmalen wie bei den Referenzplaetzen (0/1/2)."""
    return _schwere(cfg, {"basis": basis, "sicht": sicht, "dunst": dunst})


def hinweis(cfg, refs, stufe_platz, wdir, wspd):
    """-> {"text", "plaetze": [icao]} oder None. stufe_platz = lage() am Platz (0/1/2), None = keine Aussage."""
    u = cfg["umland"]
    if stufe_platz not in (0, 1, 2):
        return None
    mit_wind = isinstance(wdir, (int, float)) and wspd is not None and wspd >= u["wind_min_kt"]
    schlecht = [r for r in refs if _schwere(cfg, r) > stufe_platz and (not mit_wind or _abstand(r["peilung"], wdir) <= u["sektor_halb_grad"])]
    schlecht.sort(key=lambda r: r["km"])
    if len(schlecht) < u["hinweis_min_plaetze"]:
        return None
    teile = []
    for r in schlecht:
        if mit_wind and _abstand(r["peilung"], wdir) <= u["luv_halb_grad"]:
            h = r["km"] / (wspd * 1.852)
            teile.append(f"{r['name']} (Luv, ca. {f'{h:.1f}'.replace('.', ',')} h)")
        else:
            teile.append(r["name"])
    return {"text": "Umland meldet schlechter: " + ", ".join(teile), "plaetze": [r["ic"] for r in schlecht]}
