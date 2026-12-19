"""Nebelrisiko je Stunde als Punktescore (Werte in der Konfiguration, platzrunde.nebel).

Merkmale am Platz: Spread, Wind, klare Nacht davor (nur vormittags), Inversion (850 hPa waermer als am Boden), Modellsicht,
Wettercode 45/48, dazu BR/FG an einem Referenzplatz (erste Stunden). Klasse 2 (hoch): rot. Klasse 1 (mittel): hoechstens orange.
"""
from datetime import timedelta

from fwutil import BERLIN, iso

VORMITTAG_BIS = 12


def spread(om):
    t, td = (om or {}).get("temperature_2m"), (om or {}).get("dew_point_2m")
    return None if t is None or td is None else max(0.0, t - td)


def klare_nacht(cfg, om, t):
    """Mittlere Gesamtbedeckung der Nacht davor (0-6 Uhr Ortszeit desselben Tages) unter der Grenze? None ohne Daten."""
    lokal = t.astimezone(BERLIN)
    start = lokal.replace(hour=0, minute=0, second=0, microsecond=0)
    werte = [(om.get(iso(start + timedelta(hours=k))) or {}).get("cloud_cover") for k in range(7)]
    werte = [w for w in werte if w is not None]
    return None if len(werte) < 3 else sum(werte) / len(werte) < cfg["platzrunde"]["nebel"]["klar_wolken_pct"]


def bewerte(cfg, om_stunde, sicht_km, code, referenz_dunst=False, nacht_klar=None, vormittag=False):
    """-> (klasse 0/1/2, punkte, [Merkmale]). om_stunde: Modellwerte der Stunde; sicht_km: Median der Modellsicht (oder None);
    code: Wettercode 45/48 oder None."""
    n = cfg["platzrunde"]["nebel"]
    p = n["punkte"]
    om = om_stunde or {}
    sp = spread(om)
    schlecht_sicht = sicht_km is not None and sicht_km < n["sicht_km"]
    if not (code is not None or schlecht_sicht or (sp is not None and sp <= n["spread_k"])):
        return 0, 0, []
    teile, punkte = [], 0

    def plus(schluessel, text):
        nonlocal punkte
        punkte += p[schluessel]
        teile.append(text)

    if sp is not None and sp <= n["spread_eng_k"]:
        plus("spread_eng", f"Spread {sp:.1f} K".replace(".", ","))
    elif sp is not None and sp <= n["spread_k"]:
        plus("spread", f"Spread {sp:.1f} K".replace(".", ","))
    wind = om.get("wind_speed_10m")
    if wind is not None and wind <= n["wind_kt"]:
        plus("wind", "schwacher Wind")
    if vormittag and nacht_klar:
        plus("klare_nacht", "klare Nacht")
    t2, t850 = om.get("temperature_2m"), om.get("temperature_850hPa")
    if t2 is not None and t850 is not None and t850 > t2:
        plus("inversion", "Inversion")
    if schlecht_sicht:
        plus("sicht", f"Modellsicht unter {n['sicht_km']:g} km")
    if code is not None:
        plus("code", f"Wettercode {code}")
    if referenz_dunst and p.get("referenz"):
        plus("referenz", "Dunst/Nebel im Umland")
    klasse = 2 if punkte >= n["hoch_ab"] else 1 if punkte >= n["mittel_ab"] else 0
    # Ohne reales Nebel-/Dunst-Indiz (Wettercode 45/48, Modellsicht < 5 km oder Dunst im Umland)
    # bleibt ein reiner Spread/Inversions-Score bei Gruen (0) und erscheint nur als Hinweis.
    orange_indiz = code is not None or schlecht_sicht or bool(referenz_dunst)
    if klasse >= 1 and not orange_indiz:
        klasse = 0
    # Ohne echtes Nebel-Indiz am Platz (Wettercode 45/48 oder Sicht unter Rot-Grenze 1,5 km)
    # bleibt ein hoher Punktescore bei erhoehtem Risiko (Orange) statt hartem Rot.
    rot_grenze = cfg["platzrunde"]["gelb"]["sicht_km"]
    echtes_indiz = code is not None or (sicht_km is not None and sicht_km < rot_grenze)
    if klasse == 2 and not echtes_indiz:
        klasse = 1
    if code is not None:                                  # Modell meldet Nebel: hoch, ausser Sicht und Spread sprechen dagegen
        gegen = not schlecht_sicht and sicht_km is not None and sp is not None and sp >= n["code_ohne_sicht_spread_k"]
        klasse = 1 if gegen else 2
    return klasse, punkte, teile


def haelt_an(cfg, om_stunde, t, bisher_nebel):
    """Nach nebligen Morgenstunden: keine Aufloesung vor Mittag, wenn der Wind schwach und der Spread klein bleibt."""
    n = cfg["platzrunde"]["nebel"]
    om = om_stunde or {}
    sp, wind = spread(om), om.get("wind_speed_10m")
    return bool(bisher_nebel) and t.astimezone(BERLIN).hour < n["aufloesung_fruehestens_uhr"] \
        and sp is not None and sp <= n["spread_k"] and wind is not None and wind <= n["wind_kt"]
