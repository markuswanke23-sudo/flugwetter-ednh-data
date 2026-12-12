"""Zusatzhinweis je Stunde: Windscherung. Reiner Hinweis im Tagesverlauf, er aendert keine Stufe."""
import math

from fwconfig import M2FT

# Hoehe der Druckniveaus in der Standardatmosphaere (m ueber Meer)
NIVEAU_HOEHE_M = {925: 762, 900: 988, 850: 1457, 800: 1949}


def _vektor(kt, grad):
    r = math.radians(grad)
    return kt * math.sin(r), kt * math.cos(r)


def niveau(cfg, om):
    """Druckniveau (hPa) mit Winddaten, das der Hoehe hoehe_ft ueber dem Platz am naechsten liegt, mindestens 150 m ueber Grund"""
    boden = cfg["platz"]["elev_m"]
    ziel = boden + cfg["zusatzhinweise"]["scherung"]["hoehe_ft"] / M2FT
    frei = [p for p, h in NIVEAU_HOEHE_M.items() if h >= boden + 150 and (om or {}).get(f"wind_speed_{p}hPa") is not None
            and (om or {}).get(f"wind_direction_{p}hPa") is not None]
    return min(frei, key=lambda p: abs(NIVEAU_HOEHE_M[p] - ziel)) if frei else None


def scherung(cfg, om):
    """Vektorunterschied zwischen Bodenwind und Wind rund 2000 ft ueber Grund"""
    w, d = (om or {}).get("wind_speed_10m"), (om or {}).get("wind_direction_10m")
    p = niveau(cfg, om)
    if w is None or d is None or p is None:
        return None
    ax, ay = _vektor(w, d)
    bx, by = _vektor(om[f"wind_speed_{p}hPa"], om[f"wind_direction_{p}hPa"])
    return "Windscherung möglich" if math.hypot(bx - ax, by - ay) >= cfg["zusatzhinweise"]["scherung"]["ab_kt"] else None


def stunde(cfg, om):
    if not cfg.get("zusatzhinweise"):
        return []
    return [h for h in (scherung(cfg, om),) if h]
