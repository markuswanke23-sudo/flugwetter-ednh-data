"""Open-Meteo: Stundenwerte am Platz (ICON, auf Platzhoehe) und ECMWF-Ensemble fuer Wind."""
from datetime import datetime, timezone

from net import get_json, log

HOEHENWIND_HPA = (925, 900, 850, 800)          # Druckniveaus fuer den Scherungs-Hinweis
OM_VARS = ("temperature_2m,dew_point_2m,relative_humidity_2m,wind_speed_10m,wind_gusts_10m,wind_direction_10m,cloud_cover_low,cloud_cover,"
           "shortwave_radiation,precipitation_probability,precipitation,weather_code,cape,pressure_msl,freezing_level_height,temperature_850hPa,"
           + ",".join(f"wind_speed_{p}hPa,wind_direction_{p}hPa" for p in HOEHENWIND_HPA))
CAL_VARS = "temperature_2m,dew_point_2m,relative_humidity_2m,wind_speed_10m,cloud_cover_low,shortwave_radiation,visibility"


def _hours(j):
    h = j["hourly"]
    out = {}
    for i, t in enumerate(h["time"]):
        key = t[:13] + ":00Z"
        out[key] = {k: h[k][i] for k in h if k != "time"}
    return out


def fetch_hourly(cfg, model=None, days=5):
    """{ 'YYYY-MM-DDTHH:00Z': {var: wert} } am Platz, Zeit in UTC, Wind in kt, Temperatur/Taupunkt auf Platzhoehe.
    Modell: cfg modell.om_modell (ICON wie die Wolkenbasis), damit Niederschlag und Wettercode zu Basis und Sicht passen."""
    p = cfg["platz"]
    model = model or cfg.get("modell", {}).get("om_modell")
    u = (f"https://api.open-meteo.com/v1/forecast?latitude={p['lat']}&longitude={p['lon']}&elevation={p['elev_m']}&hourly={OM_VARS}"
         f"&wind_speed_unit=kn&forecast_days={days}&timezone=UTC" + (f"&models={model}" if model else ""))
    return _hours(get_json(u, 40, source="open-meteo" + (f"-{model}" if model else "")))


def fetch_ensemble(cfg, days=5):
    """{ 'YYYY-MM-DDTHH:00Z': [(wind, boe, richtung), ...] } ueber die 51 Laeufe des ECMWF-IFS-Ensembles. Leer bei Fehler."""
    p = cfg["platz"]
    u = (f"https://ensemble-api.open-meteo.com/v1/ensemble?latitude={p['lat']}&longitude={p['lon']}"
         f"&hourly=wind_speed_10m,wind_direction_10m,wind_gusts_10m&models=ecmwf_ifs025&wind_speed_unit=kn&forecast_days={days}&timezone=UTC")
    try:
        j = get_json(u, 60, source="open-meteo-ensemble")
    except Exception as e:  # noqa: BLE001
        log("Ensemble fehlgeschlagen:", e)
        return {}
    h = j.get("hourly") or {}
    keys = [k for k in h if k.startswith("wind_speed_10m")]
    sfx = [k[len("wind_speed_10m"):] for k in keys]
    out = {}
    for i, t in enumerate(h.get("time", [])):
        key = t[:13] + ":00Z"
        mem = []
        for s in sfx:
            w = (h.get("wind_speed_10m" + s) or [None] * (i + 1))[i]
            g = (h.get("wind_gusts_10m" + s) or [None] * (i + 1))[i]
            d = (h.get("wind_direction_10m" + s) or [None] * (i + 1))[i]
            if w is not None:
                mem.append((w, g if g is not None else w, d))
        out[key] = mem
    return out


def fetch_models_compare(cfg):
    """Modellvergleich fuer das Log: ICON-D2 gegen ICON-EU (Open-Meteo), nur relevante Felder."""
    p = cfg["platz"]
    out = {}
    for m in ("icon_d2", "icon_eu"):
        try:
            u = (f"https://api.open-meteo.com/v1/forecast?latitude={p['lat']}&longitude={p['lon']}"
                 f"&hourly=temperature_2m,dew_point_2m,visibility,cloud_cover_low,wind_speed_10m&models={m}&forecast_days=2&timezone=UTC&wind_speed_unit=kn")
            out[m] = _hours(get_json(u, 40, source="open-meteo-" + m))
        except Exception as e:  # noqa: BLE001
            log("Modellvergleich", m, "fehlgeschlagen:", e)
    return out
