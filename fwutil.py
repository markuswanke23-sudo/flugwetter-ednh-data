"""Kleine Helfer: Zeit, Geometrie, Sonnenstand (BCMT/ECET)."""
import math
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

BERLIN = ZoneInfo("Europe/Berlin")


def iso(t):
    """UTC-Zeit als 'YYYY-MM-DDTHH:MMZ'"""
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


def parse_iso(s):
    s = s.replace("%3A", ":").rstrip("Z")
    fmt = "%Y-%m-%dT%H:%M:%S" if s.count(":") == 2 else "%Y-%m-%dT%H:%M"
    return datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)


def floor_hour(t):
    return t.replace(minute=0, second=0, microsecond=0)


def haversine_km(lat1, lon1, lat2, lon2):
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def peilung(lat1, lon1, lat2, lon2):
    """Richtung (Grad, rechtweisend) von Punkt 1 zu Punkt 2"""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    return (math.degrees(math.atan2(math.sin(dl) * math.cos(p2), math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl))) + 360) % 360


def sun_elevation(t, lat, lon):
    """Sonnenhoehe in Grad (NOAA-Naeherung, ~0.01 Grad), t = UTC-datetime."""
    t = t.astimezone(timezone.utc)
    y, m = t.year, t.month
    d = t.day + (t.hour + t.minute / 60 + t.second / 3600) / 24
    if m <= 2:
        y, m = y - 1, m + 12
    a = y // 100
    b = 2 - a + a // 4
    jd = int(365.25 * (y + 4716)) + int(30.6001 * (m + 1)) + d + b - 1524.5
    T = (jd - 2451545.0) / 36525.0
    rad = math.radians
    L0 = (280.46646 + T * (36000.76983 + T * 0.0003032)) % 360
    M = 357.52911 + T * (35999.05029 - 0.0001537 * T)
    e = 0.016708634 - T * (0.000042037 + 0.0000001267 * T)
    C = math.sin(rad(M)) * (1.914602 - T * (0.004817 + 0.000014 * T)) + math.sin(rad(2 * M)) * (0.019993 - 0.000101 * T) + math.sin(rad(3 * M)) * 0.000289
    lam = L0 + C - 0.00569 - 0.00478 * math.sin(rad(125.04 - 1934.136 * T))
    eps0 = 23 + (26 + (21.448 - T * (46.815 + T * (0.00059 - T * 0.001813))) / 60) / 60
    eps = eps0 + 0.00256 * math.cos(rad(125.04 - 1934.136 * T))
    decl = math.asin(math.sin(rad(eps)) * math.sin(rad(lam)))
    yy = math.tan(rad(eps) / 2) ** 2
    eqt = 4 * math.degrees(yy * math.sin(2 * rad(L0)) - 2 * e * math.sin(rad(M)) + 4 * e * yy * math.sin(rad(M)) * math.cos(2 * rad(L0))
                           - 0.5 * yy * yy * math.sin(4 * rad(L0)) - 1.25 * e * e * math.sin(2 * rad(M)))
    tmin = t.hour * 60 + t.minute + t.second / 60
    ts = (tmin + eqt + 4 * lon) % 1440
    ha = ts / 4 - 180
    if ha < -180:
        ha += 360
    cosz = math.sin(rad(lat)) * math.sin(decl) + math.cos(rad(lat)) * math.cos(decl) * math.cos(rad(ha))
    return 90 - math.degrees(math.acos(max(-1.0, min(1.0, cosz))))


def day_window(day_local, lat, lon, limit_deg=-6.0):
    """(BCMT, ECET) als UTC-datetime fuer ein lokales Datum (date). None, wenn die Sonne nie die Grenze kreuzt."""
    noon = datetime(day_local.year, day_local.month, day_local.day, 12, tzinfo=BERLIN).astimezone(timezone.utc)
    # Sonnenhoechststand grob um 12 Uhr Ortszeit; Suche in 1-min-Schritten nach den Grenzkreuzungen
    start = noon - timedelta(hours=14)
    best, up, down = None, None, None
    prev = sun_elevation(start, lat, lon) >= limit_deg
    for k in range(1, 28 * 60 + 1):
        tt = start + timedelta(minutes=k)
        cur = sun_elevation(tt, lat, lon) >= limit_deg
        if cur and not prev and up is None:
            up = tt
        if prev and not cur and up is not None and down is None:
            down = tt
        prev = cur
    return (up, down) if up and down else None


def night_state(t, cfg_tag_limit, win):
    """'tag' | 'teil' | 'dunkel' fuer die volle Stunde ab t (UTC); win = (bcmt, ecet) UTC oder None."""
    if not win:
        return "dunkel"
    b, e = win
    s, f = t, t + timedelta(hours=1)
    if s >= b and f <= e:
        return "tag"
    if f <= b or s >= e:
        return "dunkel"
    return "teil"
