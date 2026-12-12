"""Testdaten: der Fall vom 08.12.2026 (OVC002-005 + BR an allen vier Nachbarplaetzen) und Hilfen zum Bauen eines Kontexts."""
from datetime import datetime, timedelta, timezone

import fwconfig
import metarlib as ml
import rating as rt
from fwutil import floor_hour, iso

CFG = fwconfig.load()
CFG["nowcast"].pop("deckel_plaetze", None)     # die Szenarien pruefen die allgemeine Nachbarregel; die Ortsregel fuer EDNH hat eigene Tests
CAL_EDGES = [1.0, 2.0, 5.0, 8.0, 9.95]
NOW = datetime(2026, 12, 8, 8, 16, tzinfo=timezone.utc)


def ts(day, hhmm):
    return datetime(2026, 12, day, int(hhmm[:2]), int(hhmm[2:]), tzinfo=timezone.utc).timestamp()


def m(ic, hhmm, vis_sm, clouds, wx="", temp=-3, dew=-3, raw="", day=8):
    return {"icaoId": ic, "obsTime": ts(day, hhmm), "visib": vis_sm, "clouds": [{"cover": c, "base": b} for c, b in clouds],
            "wxString": wx, "temp": temp, "dewp": dew, "wdir": 240, "wspd": 6, "rawOb": raw or f"{ic} {hhmm}Z"}


# Live-Befund 08.12.2026 07:20-07:50 UTC (siehe review_flugwetter.md)
FOG_DAY = [
    m("EDJA", "0750", 1.37, [("OVC", 200)], "BR", -3, -3, "EDJA 080750Z 22007KT 2200 BR OVC002 M03/M03 Q1033"),
    m("EDMA", "0750", 4.97, [("OVC", 500)], "", -3, -3, "EDMA 080750Z 25006KT 8000 OVC005 M03/M03 Q1033"),
    m("ETSL", "0720", 3.73, [("OVC", 400)], "", -4, -5, "ETSL 080720Z 26003KT 6000 OVC004 M04/M05 Q1033"),
    m("ETHL", "0720", 1.86, [("OVC", 300)], "BR", -3, -3, "ETHL 080720Z 24006KT 3000 BR OVC003 M03/M03 Q1033"),
]
CLEAR_DAY = [
    m("EDJA", "1050", 6.2, [("FEW", 4000)], "", 5, 1), m("EDMA", "1050", 6.2, [("SCT", 4500)], "", 5, 1),
    m("ETSL", "1050", 6.2, [], "", 5, 1), m("ETHL", "1050", 6.2, [("FEW", 5000)], "", 5, 1),
]


def vis_dist(p):
    return rt.Dist(CAL_EDGES, p)


def hour_keys(now, n):
    t0 = floor_hour(now)
    return [iso(t0 + timedelta(hours=h)) for h in range(n)]


def make_ctx(now=NOW, metars=FOG_DAY, base_ft=9999, vis_p=(0, 0, 0, 0, 0, 1.0), n=14, om=None, extra=None, taf=None, age_model_h=2.0):
    """Modell sagt ueberall 'keine Basis' (base_ft) und kalibrierte Sicht gemaess vis_p; Wind ruhig."""
    obs = ml.latest_per_station(metars, CFG, now.timestamp())
    agg = ml.aggregate(obs, CFG)
    keys = hour_keys(now, n)
    bases = {k: ([base_ft] * 9 if not callable(base_ft) else base_ft(i)) for i, k in enumerate(keys)}
    vis = {k: vis_dist(vis_p if not callable(vis_p) else vis_p(i)) for i, k in enumerate(keys)}
    omd = om or {k: {"wind_speed_10m": 4, "wind_gusts_10m": 8, "wind_direction_10m": 260, "precipitation_probability": 0, "precipitation": 0,
                     "temperature_2m": -3, "dew_point_2m": -4, "shortwave_radiation": 0} for k in keys}
    ctx = {"cfg": CFG, "now": now, "obs": obs, "agg": agg, "model": {"base": bases, "alter_h": age_model_h, "incomplete": False},
           "vis": vis, "om": omd, "ens": {}, "taf": taf or {}, "dwd": {}, "sat": None, "webcam": None, "gelernt": None}
    if extra:
        ctx.update(extra)
    return ctx
