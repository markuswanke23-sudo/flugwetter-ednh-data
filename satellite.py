"""Satellit: DWD/EUMETSAT-Wolkenoberkantenhoehe (CTH, Meteosat FCI IR10.5, ~10 min, Raster lat/lon WGS84) + Opazitaet.

Verwendung als *differenzielle* Evidenz: EDNH-Pixel wolkenfrei, Nachbar-Pixel (z. B. Memmingen) bewoelkt -> Hinweis auf lokal besser.
Grenzen (ehrlich): IR-Produkt, nachts und bei flachem Nebel/Hochnebel unter Inversion unsicher; 12-17 min Latenz; ~3-5 km Pixel;
'wolkenfrei' beweist nur 'keine IR-opake Wolke erkannt', nicht 'Sicht >5 km'. Deshalb nie allein ausreichend fuer Gruen.
"""
import bz2
import io
import re
from datetime import datetime, timezone

import numpy as np

import net


def list_files(url):
    html = net.get(url, 40, source="sat-liste")
    html = html.decode("utf-8", "replace") if isinstance(html, bytes) else html
    return sorted(set(re.findall(r'href="(CTHin\d{12}nEU\.nc\.bz2)"', html)))


def file_time(name):
    m = re.search(r"CTHin(\d{12})", name)
    return datetime.strptime(m.group(1), "%Y%m%d%H%M").replace(tzinfo=timezone.utc)


def decode(raw_bz2):
    from scipy.io import netcdf_file
    f = netcdf_file(io.BytesIO(bz2.decompress(raw_bz2)), mmap=False)
    lat = np.array(f.variables["lat"][:], dtype=float)
    lon = np.array(f.variables["lon"][:], dtype=float)
    cth = np.array(f.variables["CTH"][0], dtype=float)
    opa = np.array(f.variables["opa"][0], dtype=float)
    cth[cth < 0] = np.nan          # _FillValue -1 = kein Wolkenpixel / kein Retrieval
    opa[opa < 0] = np.nan
    return lat, lon, cth, opa


def sample(lat, lon, cth, opa, plat, plon, radius_px=1, opa_min=20):
    """Wolkenanteil und Mediantop im (2r+1)^2-Fenster um den naechsten Gitterpunkt. wolke = Anteil >= 0.5."""
    i = int(np.abs(lat - plat).argmin())
    j = int(np.abs(lon - plon).argmin())
    r = radius_px
    c = cth[max(0, i - r): i + r + 1, max(0, j - r): j + r + 1]
    o = opa[max(0, i - r): i + r + 1, max(0, j - r): j + r + 1]
    valid_n = c.size
    cloudy = np.isfinite(c) & (np.nan_to_num(o, nan=100.0) >= opa_min)
    frac = float(cloudy.sum()) / valid_n if valid_n else 0.0
    top = float(np.nanmedian(np.where(cloudy, c, np.nan))) if cloudy.any() else None
    return {"anteil": round(frac, 2), "wolke": frac >= 0.5, "top_m": None if top is None else round(top)}


def fetch(cfg, now, points):
    """-> dict mit pixel{ICAO: {...}}, alter_min, datei; oder None (Quelle nicht verfuegbar)."""
    sc = cfg["satellit"]
    names = list_files(sc["url"])
    if not names:
        return None
    name = names[-1]
    t = file_time(name)
    age = (now - t).total_seconds() / 60
    if age > sc["max_alter_min"] + 20:       # Zeitstempel = Nominalzeit, Datei erscheint erst ~15 min spaeter
        return {"pixel": {}, "alter_min": int(age), "datei": name, "veraltet": True}
    raw = net.get(sc["url"] + name, 90, source="satellit")
    lat, lon, cth, opa = decode(raw)
    pix = {k: sample(lat, lon, cth, opa, p["lat"], p["lon"], sc["pixel_radius"], sc["wolke_opazitaet_min"]) for k, p in points.items()}
    return {"pixel": pix, "alter_min": int(age), "datei": name, "veraltet": False}
