"""Referenzplaetze (METAR in der Umgebung): sie aendern die Stufe des Platzes nicht.

Zwei Verwendungen, beide nur aus der Platzkonfiguration (Koordinate, Hoehe, Referenzplaetze):
 * Hinweis "Umland meldet schlechter", wenn mehrere Referenzplaetze im Luv- oder Nachbarsektor deutlich schlechter melden als das Modell
   am Platz zeigt; steht der Platz im Luv, mit grober Ankunftszeit (Entfernung / Windgeschwindigkeit).
 * Korrektur des Modells fuer die ersten Stunden (0-3 h) um die mittlere Abweichung Beobachtung - Modell an den Referenzplaetzen,
   nur wenn genug Plaetze in dieselbe Richtung abweichen, und begrenzt.
"""
import metarlib as ml
from fwconfig import NONE_FT
from fwutil import haversine_km, peilung

KAPPE_FT, KAPPE_KM = 5000, 10.0


def referenzen(cfg, obs, modell):
    """Referenzplaetze mit frischer Meldung. obs = latest_per_station() fuer diesen Platz; modell = {icao: {"basis": ft|None, "sicht": km|None}}
    (Modellwerte der laufenden Stunde am Referenzplatz, Basis ueber dessen Platzhoehe)."""
    platz = cfg["platz"]
    wunsch = platz.get("referenz")
    meta = ml.station_meta(cfg)
    out = []
    for o in obs:
        if o["ic"] == platz["icao"] or (o["ic"] not in wunsch if wunsch else not o["in_filter"]):
            continue
        s = meta[o["ic"]]
        m = (modell or {}).get(o["ic"]) or {}
        out.append({"ic": o["ic"], "name": o["name"], "km": o["km"], "peilung": peilung(platz["lat"], platz["lon"], s["lat"], s["lon"]),
                    "basis": o["base_agl"], "sicht": o["vis"], "dunst": o["fog"], "modell_basis": m.get("basis"), "modell_sicht": m.get("sicht")})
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


def _richtung(diffs, schwelle, n_min, grenze):
    """mittlere Abweichung der Mehrheitsrichtung, begrenzt; None, wenn nicht genug Plaetze in dieselbe Richtung abweichen"""
    hoch, tief = [d for d in diffs if d >= schwelle], [d for d in diffs if d <= -schwelle]
    seite = hoch if len(hoch) > len(tief) else tief if len(tief) > len(hoch) else []
    if len(seite) < n_min:
        return None
    return max(-grenze, min(grenze, sum(seite) / len(seite)))


def korrektur(cfg, refs):
    """-> {"basis_ft", "sicht_km"} (Beobachtung - Modell; None = keine Korrektur). Keine Wolke zaehlt als KAPPE_FT."""
    u = cfg["umland"]
    b = [min(r["basis"], KAPPE_FT) - min(r["modell_basis"], KAPPE_FT) for r in refs if r["basis"] is not None and r["modell_basis"] is not None]
    v = [min(r["sicht"], KAPPE_KM) - min(r["modell_sicht"], KAPPE_KM) for r in refs if r["sicht"] is not None and r["modell_sicht"] is not None]
    basis = _richtung(b, u["bias_min_ft"], u["bias_min_plaetze"], u["bias_max_ft"])
    sicht = _richtung(v, u["bias_min_km"], u["bias_min_plaetze"], u["bias_max_km"])
    return {"basis_ft": None if basis is None else int(round(basis / 100.0)) * 100, "sicht_km": None if sicht is None else round(sicht, 1)}


def modellwerte(samples, vis_dist):
    """Modellwerte einer Stunde an einem Referenzplatz: Basis = unteres Quartil der Gitterpunkte, Sicht = Median der Verteilung."""
    vals = sorted(v for v in samples or [] if v is not None)
    basis = vals[len(vals) // 4] if vals else None
    sicht = None if vis_dist is None else vis_dist.quantile(0.5)
    return {"basis": None if basis is None else min(basis, NONE_FT), "sicht": sicht}
