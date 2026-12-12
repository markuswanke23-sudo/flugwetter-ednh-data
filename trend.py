"""Abgleich mit der Vorhersage von gestern: wird dieselbe Stunde jetzt besser oder schlechter als vorhergesagt?

Je Platz und Modus ("EDNH:vfr") liegen in trend_log.json Momentaufnahmen im Abstand von ABSTAND_H Stunden:
{"t": Ausgabezeit, "r": Regelversion, "ab": erste Stunde, "w": [Code je Stunde, -1 = keine Bewertung]}.
Verglichen werden nur Aufnahmen derselben Regelversion (regelversion.py): sonst saehe eine Regelaenderung wie eine Wetteraenderung aus.
Gemerkt und verglichen werden die Werte OHNE ECMWF-Ensemble ("oe", falls es etwas aendert): es zaehlt erst ab morgen, sonst
wechselte dieselbe Stunde allein durch den Tageswechsel die Stufe.
Jede Stunde der neuen Ausgabe bekommt "vor": [Stufe, p_gruen, p_nicht_rot] aus der Vergleichsaufnahme: die juengste,
die mindestens REF_H alt ist, sonst die aelteste, die mindestens MIN_H alt ist. Aufnahmen anderer Regeln werden aus den
gespeicherten Rohwerten (rohlauf.py) neu bewertet. Reicht sie nicht bis zur Stunde (letzter
Vorhersagetag), zaehlt die naechstjuengere, die mindestens MIN_H alt ist. Ohne so alte Aufnahme kein Vergleich."""
import json
import os
from datetime import datetime, timedelta, timezone

DATEI = "trend_log.json"
ABSTAND_H, REF_H, MIN_H, BEHALTEN_H = 3, 24, 6, 30
_FMT = "%Y-%m-%dT%H:%MZ"


def _zeit(s):
    return datetime.strptime(s, _FMT).replace(tzinfo=timezone.utc)


def _alter_h(aufnahme, now):
    return (now - _zeit(aufnahme["t"])).total_seconds() / 3600


def _code(h):
    if h.get("level") is None or h["level"] > 2 or h.get("p_nicht_rot") is None:
        return -1
    level, pg, pn = h.get("oe") or (h["level"], h.get("p_gruen"), h["p_nicht_rot"])
    # dazu Niederschlagswahrscheinlichkeit und -faktor (fuer die Fensterchance wie in der Anzeige)
    pp, f = round((h.get("niederschlag_pct") or 0) / 5), round(h.get("nds_f", 1) * 20)
    return (20 - f) * 10_000_000 + pp * 100_000 + level * 10000 + round((pg or 0) * 20) * 100 + round(pn * 20)


def _werte(c):
    f, pp, c = 20 - c // 10_000_000, c // 100_000 % 100 * 5, c % 100_000
    werte = [c // 10000, (c // 100 % 100) / 20, (c % 100) / 20]
    return werte if not pp and f == 20 else werte + [pp, f / 20]


def _aufnahme(stunden, zeit, regeln):
    je = {_zeit(h["t"]): _code(h) for h in stunden}
    ab, bis = min(je), max(je)
    n = int((bis - ab).total_seconds() // 3600)
    return {"t": zeit, "r": regeln, "ab": ab.strftime(_FMT), "w": [je.get(ab + timedelta(hours=i), -1) for i in range(n + 1)]}


def load(out_dir):
    try:
        with open(os.path.join(out_dir, DATEI), encoding="utf-8") as f:
            log = json.load(f)
        return log if isinstance(log, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def save(out_dir, log):
    tmp = os.path.join(out_dir, DATEI + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(log, f, separators=(",", ":"))
    os.replace(tmp, os.path.join(out_dir, DATEI))


def referenz(aufnahmen, now):
    alt = [a for a in aufnahmen if _alter_h(a, now) >= REF_H]
    if alt:
        return alt[-1]
    return next((a for a in aufnahmen if _alter_h(a, now) >= MIN_H), None)


def merken(aufnahmen, stunden, now, regeln=None):
    """Momentaufnahme anhaengen, wenn die letzte alt genug ist, und Abgelaufenes entfernen."""
    neue_regeln = bool(aufnahmen) and aufnahmen[-1].get("r") != regeln          # nach einer Regelaenderung sofort neu merken
    if stunden and (not aufnahmen or neue_regeln or _alter_h(aufnahmen[-1], now) >= ABSTAND_H - 0.1):
        aufnahmen.append(_aufnahme(stunden, now.strftime(_FMT), regeln))
    aufnahmen[:] = [a for a in aufnahmen if _alter_h(a, now) <= BEHALTEN_H]


def anwenden(log, key, stunden, now, regeln=None, roh=None):
    """Haengt "vor" an die Stunden und merkt sich den jetzigen Stand. -> Zeit der Vergleichsausgabe oder None.
    roh: Zugriff auf die Rohwerte dieses Schluessels (rohlauf.Zugriff) oder None."""
    aufnahmen = log.setdefault(key, [])
    if roh is not None:
        for i, a in enumerate(aufnahmen):
            if a.get("r") != regeln:
                neu = roh.neu(a["t"])
                if neu:
                    aufnahmen[i] = _aufnahme(neu, a["t"], regeln)
    gleiche = [a for a in aufnahmen if a.get("r") == regeln]
    ref = referenz(gleiche, now)
    if ref:
        # reicht die Vergleichsausgabe nicht so weit (letzter Vorhersagetag), zaehlt je Stunde die naechstjuengere von gestern
        juenger = [a for a in gleiche if _zeit(a["t"]) > _zeit(ref["t"]) and _alter_h(a, now) >= MIN_H]
        frueher = {}
        for a in [ref, *juenger]:
            ab = _zeit(a["ab"])
            for i, c in enumerate(a["w"]):
                if c >= 0:
                    frueher.setdefault((ab + timedelta(hours=i)).strftime(_FMT), c)
        for h in stunden:
            if h["t"] in frueher and _code(h) >= 0:
                h["vor"] = _werte(frueher[h["t"]])
    merken(aufnahmen, stunden, now, regeln)
    if roh is not None and aufnahmen and aufnahmen[-1]["t"] == now.strftime(_FMT):
        roh.merken(aufnahmen[-1]["t"])
    return ref["t"] if ref else None
