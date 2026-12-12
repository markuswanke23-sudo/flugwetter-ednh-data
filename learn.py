"""Lokales Lernen (Phase 2): Wie oft war EDNH 'offen', wenn die Umgebung schlecht/maessig war? Je Wetterlage (Regime).

Wahrheit fuer EDNH gibt es nur aus (a) Pilot-Rueckmeldungen und (b) absoluter Webcam-Auswertung (bestaetigte Landmarke).
Ohne Wahrheit lernt nichts -> 'gelernt' bleibt leer, die Bewertung bleibt konservativ (Nachbarwerte = Obergrenze).
Erst wenn in >= gelernt_min_n Faellen einer Lage >= gelernt_min_anteil 'offen' waren, zaehlt das als EINE unabhaengige Evidenz
fuer 'lokal besser als Umgebung' (zusammen mit Quellenregeln in assess.local_evidence).
"""
import json
import os
from datetime import timedelta
from zoneinfo import ZoneInfo

from fwutil import iso, parse_iso

TZ = ZoneInfo("Europe/Berlin")


def umgebung_zustand(agg, cfg):
    if not agg or not agg.get("n") or agg.get("stufen") == {}:      # keine Station beurteilbar (nur fehlende Wolkenangaben)
        return None
    if agg.get("n_rot", 0) >= 1 or (agg.get("vis_cap") is not None and agg["vis_cap"] < 2.0):
        return "schlecht"
    if agg.get("n_gelb", 0) >= 1 or (agg.get("vis_cap") is not None and agg["vis_cap"] < cfg["platzrunde"]["gruen"]["sicht_km"]):
        return "maessig"
    return "gut"


def regime(now, agg, cfg):
    z = umgebung_zustand(agg, cfg)
    if z is None:
        return None, None
    loc = now.astimezone(TZ)
    season = "winter" if loc.month in (11, 12, 1, 2) else "sommer" if loc.month in (5, 6, 7, 8) else "uebergang"
    tod = "morgen" if loc.hour < 10 else "mittag" if loc.hour < 15 else "abend"
    nebel = "nebel" if agg.get("fog") else "ohne-nebel"
    return f"{season}|{tod}|{z}|{nebel}", z


def truth_at(t, feedback, webcam_hist, cfg):
    """'offen' / 'zu' / None fuer den Zeitpunkt t (UTC). Rueckmeldung +-45 min hat Vorrang vor Webcam +-20 min."""
    best = None
    for fb in feedback or []:
        d = abs((parse_iso(fb["t"]) - t).total_seconds()) / 60
        if d <= 45 and (best is None or d < best[0]):
            best = (d, "offen" if fb.get("platzrunde") == "moeglich" else "zu")
    if best:
        return best[1]
    for w in webcam_hist or []:
        if w.get("sicht_klasse") and abs((parse_iso(w["t"]) - t).total_seconds()) / 60 <= 20:
            return "offen" if w["sicht_klasse"] in (">8", "5-8") else "zu"
    return None


def update(cfg, outdir, now, agg, feedback, tag):
    """Schnappschuss speichern, fehlende Wahrheiten nachtragen, Lage-Statistik bilden.
    -> (gelernt|None, lernstand). 'gelernt' = {'ok': True, 'text', 'n', 'k'} nur wenn belastbar."""
    p = os.path.join(outdir, "learn_log.json")
    try:
        log = json.load(open(p, encoding="utf-8"))
    except Exception:  # noqa: BLE001
        log = []
    try:
        wh = json.load(open(os.path.join(outdir, "webcam_features.json"), encoding="utf-8"))
    except Exception:  # noqa: BLE001
        wh = []
    for e in log:                                        # Wahrheit nachtragen (Rueckmeldung kommt oft spaeter)
        if e.get("wahr") is None and (now - parse_iso(e["t"])).total_seconds() < 6 * 3600:
            e["wahr"] = truth_at(parse_iso(e["t"]), feedback, wh, cfg)
    key, zustand = regime(now, agg, cfg)
    if key and tag:
        log.append({"t": iso(now), "regime": key, "z": zustand, "wahr": truth_at(now, feedback, wh, cfg)})
    cut = iso(now - timedelta(days=cfg.get("lernen", {}).get("aufbewahren_tage", 60)))
    log = [e for e in log if e["t"] >= cut]
    with open(p, "w", encoding="utf-8") as f:
        json.dump(log, f, separators=(",", ":"))

    stats = {}
    for e in log:
        if e.get("wahr"):
            s = stats.setdefault(e["regime"], {"n": 0, "k": 0})
            s["n"] += 1
            s["k"] += e["wahr"] == "offen"
    lernstand = {"schnappschuesse": len(log), "mit_wahrheit": sum(1 for e in log if e.get("wahr")), "lagen": stats,
                 "min_n": cfg["lokal"]["gelernt_min_n"], "min_anteil": cfg["lokal"]["gelernt_min_anteil"]}
    gelernt = None
    if key and zustand in ("schlecht", "maessig") and key in stats:
        s = stats[key]
        if s["n"] >= cfg["lokal"]["gelernt_min_n"] and s["k"] / s["n"] >= cfg["lokal"]["gelernt_min_anteil"]:
            gelernt = {"ok": True, "n": s["n"], "k": s["k"],
                       "text": f"Gelernt: In {s['k']} von {s['n']} ähnlichen Lagen ({key.replace('|', ', ')}) war EDNH laut Rückmeldung/Webcam offen"}
    lernstand["aktuelle_lage"] = key
    return gelernt, lernstand
