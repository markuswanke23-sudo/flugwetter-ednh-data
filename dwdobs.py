"""DWD-SYNOP-Stationen ueber Brightsky (DWD Open Data, stuendlich, ohne Schluessel): Sicht, Temperatur, Taupunkt, Wind, Bedeckung, Sonne.

Pro Station wird die juengste echte Beobachtung (observation_type 'current') geliefert, plus Alter. Stationen ohne Beobachtung
(z. B. Buchloe/Mindelheim: nur MOSMIX-Vorhersage) werden ausdruecklich NICHT als Messpunkt benutzt (siehe docs/quellen.md).
Rolle je Station (Konfig): umgebung = fliesst als Sichtdeckel in die Umgebungs-Aggregation, dup = Doppelung eines METAR-Platzes (nur Anzeige),
hang/berg = Hoehenstation (Inversions-/Hochnebel-Hinweis, kein Deckel), spread = nur Temperatur/Taupunkt (Nebelneigung).
"""
from datetime import datetime, timedelta, timezone

import net
from fwutil import haversine_km, iso


def _kmh_to_kt(v):
    return None if v is None else v / 1.852


def parse(resp, st, now):
    """Brightsky /weather-Antwort einer Station -> juengste Beobachtung (dict) oder None."""
    cur = {s["id"] for s in resp.get("sources", []) if s.get("observation_type") == "current"}
    rows = [w for w in resp.get("weather", []) if w.get("source_id") in cur and w.get("temperature") is not None
            and datetime.fromisoformat(w["timestamp"]) <= now]
    if not rows:
        return None
    w = max(rows, key=lambda r: r["timestamp"])
    t = datetime.fromisoformat(w["timestamp"]).astimezone(timezone.utc)
    vis = None if w.get("visibility") is None else w["visibility"] / 1000.0
    temp, dew = w.get("temperature"), w.get("dew_point")
    return {"id": st["id"], "name": st["name"], "rolle": st["rolle"], "elev_m": st["elev_m"], "t": iso(t),
            "age": int((now - t).total_seconds() / 60), "vis": vis, "temp": temp, "dew": dew,
            "spread": None if temp is None or dew is None else round(temp - dew, 1),
            "wind_kt": _kmh_to_kt(w.get("wind_speed")), "cloud_cover": w.get("cloud_cover"), "sunshine_min": w.get("sunshine"),
            "condition": w.get("condition")}


def fetch(cfg, now):
    """-> {station_id: obs}; ausgefallene Einzelstationen fehlen einfach (net.FAILS fuehrt Buch)."""
    out = {}
    d = now.strftime("%Y-%m-%d")
    d2 = (now + timedelta(days=1)).strftime("%Y-%m-%d")
    for st in cfg["stationen"]["dwd"]:
        try:
            r = net.get_json(f"https://api.brightsky.dev/weather?dwd_station_id={st['id']}&date={d}&last_date={d2}&tz=UTC", 30, retries=2,
                             source="dwd-" + st["id"])
        except Exception as e:  # noqa: BLE001
            net.log("DWD-Station", st["id"], "fehlgeschlagen:", e)
            continue
        o = parse(r, st, now)
        if o is None:
            continue
        o["km"] = round(haversine_km(cfg["platz"]["lat"], cfg["platz"]["lon"], st["lat"], st["lon"]), 1)
        out[st["id"]] = o
    return out


def extra_vis(cfg, dwd, max_age_min=100):
    """Sichtwerte fuer ml.aggregate(extra_vis=...): nur Rolle 'umgebung', im Radius, Hoehenfilter, frisch."""
    r = cfg["stationen"]
    res = []
    for sid, o in dwd.items():
        st = next(s for s in r["dwd"] if s["id"] == sid)
        if st["rolle"] != "umgebung" or o.get("vis") is None or o["age"] > max_age_min:
            continue
        if o["km"] > r["radius_km"] or abs(o["elev_m"] - cfg["platz"]["elev_m"]) > r["dz_max_m"]:
            continue
        res.append((min(o["vis"], cfg["metar"]["max_vis_km"]), o["km"], st.get("gewicht", 0.5), o["name"]))
    return res
