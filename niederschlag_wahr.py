"""Gefallener Niederschlag am Platz fuer den Kalibrierungsbericht: DWD-Station (ueber Bright Sky) und Radar RADOLAN RW.

Zwischenspeicher niederschlag_beob.json: {"station": {Stundenende: mm}, "radar": {...}, "radar_tage": [geholte Tage]}.
Schluessel = Ende der Stunde (UTC). Quelle: Deutscher Wetterdienst, CC BY 4.0.
"""
import io
import json
import math
import os
import re
import tarfile
from datetime import date, datetime, timedelta, timezone

import net
from fwutil import iso, parse_iso

DATEI = "niederschlag_beob.json"


def radolan_index(lat, lon):
    """RADOLAN 900x900 (polarstereografisch, R = 6370,04 km, 60 N, 10 E) -> (Zeile von oben, Spalte)"""
    la, dl = math.radians(lat), math.radians(lon - 10.0)
    m = 6370.04 * (1 + math.sin(math.radians(60))) / (1 + math.sin(la))
    x, y = m * math.cos(la) * math.sin(dl) * 1000, -m * math.cos(la) * math.cos(dl) * 1000
    spalte, von_unten = int((x + 523462) // 1000), int((y + 4658645) // 1000)
    return 899 - von_unten, spalte


def radar_tag(tar_gz, lat, lon):
    """Tagesarchiv RW -> {Stundenende: mm}; die Datei HH-50 gilt fuer die Stunde bis HH+1:00."""
    zeile, spalte = radolan_index(lat, lon)
    out = {}
    with tarfile.open(fileobj=io.BytesIO(tar_gz)) as tf:
        for name in tf.getnames():
            m = re.search(r"RW_(\d{8}-\d{4})\.asc$", name)
            if not m:
                continue
            v = float(tf.extractfile(name).read().decode("latin-1").splitlines()[6 + zeile].split()[spalte])
            if v >= 0:
                t = datetime.strptime(m.group(1), "%Y%m%d-%H%M").replace(tzinfo=timezone.utc) + timedelta(minutes=10)
                out[iso(t)] = v / 10.0
    return out


def station(antwort):
    """Bright-Sky-Antwort -> {Stundenende: mm}, nur Beobachtungen (keine Vorhersage)."""
    echt = {s["id"] for s in antwort.get("sources", []) if s.get("observation_type") != "forecast"}
    return {iso(datetime.fromisoformat(w["timestamp"]).astimezone(timezone.utc)): w["precipitation"]
            for w in antwort.get("weather", []) if w.get("source_id") in echt and w.get("precipitation") is not None}


def lade(ordner):
    try:
        with open(os.path.join(ordner, DATEI), encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return {"station": {}, "radar": {}, "radar_tage": []}


def aktualisieren(ordner, cfg, flog, heute, holen=None):
    """Fehlende Werte fuer den Zeitraum des Logs holen (bis gestern), Aelteres verwerfen. holen(url) -> bytes (fuer Tests)."""
    n = cfg.get("niederschlag_beobachtung")
    zeiten = [h["t"] for e in flog for h in e["hours"]]
    if not n or not zeiten:
        return lade(ordner)
    holen = holen or (lambda url: net.get(url, 120, retries=2, source="niederschlag-beob"))
    erst = max(parse_iso(min(zeiten)).date(), heute - timedelta(days=cfg["verifikation"]["log_tage"]))
    letzt = min(parse_iso(max(zeiten)).date(), heute - timedelta(days=1))
    alt = lade(ordner)
    ab = iso(datetime(erst.year, erst.month, erst.day, tzinfo=timezone.utc))
    neu = {k: {t: v for t, v in alt.get(k, {}).items() if t >= ab} for k in ("station", "radar")}
    tage = [t for t in alt.get("radar_tage", []) if t >= erst.isoformat()]
    if erst <= letzt:
        try:
            url = n["station_url"].format(id=n["station"], von=erst.isoformat(), bis=(letzt + timedelta(days=1)).isoformat())
            neu["station"].update(station(json.loads(holen(url).decode("utf-8"))))
        except Exception as e:  # noqa: BLE001
            net.log("Niederschlag Station fehlgeschlagen:", e)
    lat, lon = cfg["platz"]["lat"], cfg["platz"]["lon"]
    tag = erst
    while tag <= letzt:
        if tag.isoformat() not in tage:
            try:
                neu["radar"].update(radar_tag(holen(n["radar_url"].format(tag=tag.strftime("%Y%m%d"))), lat, lon))
                tage.append(tag.isoformat())
            except Exception as e:  # noqa: BLE001
                net.log("Niederschlag Radar", tag, "fehlgeschlagen:", e)
        tag += timedelta(days=1)
    out = {**neu, "radar_tage": sorted(tage), "quelle": "Deutscher Wetterdienst, CC BY 4.0", "stationsname": n.get("name", n["station"])}
    with open(os.path.join(ordner, DATEI), "w", encoding="utf-8", newline="\n") as f:
        json.dump(out, f, separators=(",", ":"))
    return out
