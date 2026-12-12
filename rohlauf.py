"""Rohstundenwerte je Lauf und Platz (36 h): damit ueberstehen die Pfeile eine Regelaenderung.

Aendern sich die Regeln, werden die fruehen Laeufe mit den neuen Regeln neu bewertet und erst dann verglichen (trend.py). Gespeichert
werden nur Modellwerte (Basis, Sichtverteilung, Open-Meteo-Stunden mit Wind, Boeen, Niederschlag, Wettercode, Temperatur, Taupunkt,
T850), keine Beobachtungen (die galten nur fuer Stunden, die beim Vergleich laengst vorbei sind) und kein Ensemble (der Vergleich
zaehlt ohne Ensemble, siehe trend.py).
Die Datei liegt nicht im Repo, sondern im Actions-Cache (update.yml)."""
import gzip
import json
import os
from datetime import datetime, timedelta, timezone

import assess
import metarlib as ml
import rating as rt
import visibility as vis
from net import log

DATEI = "roh_laeufe.json.gz"
BEHALTEN_H, VORLAUF_H = 36, 18            # VORLAUF_H: Nacht davor (Nebelscore)
_FMT = "%Y-%m-%dT%H:%MZ"


def _zeit(s):
    return datetime.strptime(s, _FMT).replace(tzinfo=timezone.utc)


def _rund(x, n):
    if isinstance(x, float):
        return round(x, n)
    if isinstance(x, (list, tuple)):
        return [_rund(v, n) for v in x]
    return x


def packen(ctx):
    ab = (ctx["now"] - timedelta(hours=VORLAUF_H)).strftime("%Y-%m-%dT%H:00Z")
    ab_teil = lambda d: {k: v for k, v in (d or {}).items() if k >= ab}
    model = ctx["model"]
    om = {k: {n: _rund(w, 1) for n, w in v.items() if not n.endswith("hPa") or n.startswith("temperature")}      # ohne Hoehenwinde (nur Hinweis)
          for k, v in ab_teil(ctx.get("om")).items()}
    return {"base": {k: _rund(v, 0) for k, v in ab_teil(model.get("base")).items()}, "ring": ab_teil(model.get("ring")), "om": om,
            "vis": {k: [_rund(d.p, 4), _rund(d.atoms, 4)] for k, d in ab_teil(ctx.get("vis")).items() if d is not None}}


def ctx_aus(ctx, roh, now):
    """Eingaben eines frueheren Laufs mit der heutigen Konfiguration des Platzes."""
    cfg = ctx["cfg"]
    return {"cfg": cfg, "now": now, "obs": [], "agg": ml.aggregate([], cfg),
            "model": {"base": roh["base"], "ring": roh.get("ring") or {}, "alter_h": None, "incomplete": False},
            "vis": {k: rt.Dist(vis.CLASS_EDGES, p, [tuple(a) for a in atome]) for k, (p, atome) in roh["vis"].items()},
            "vis_quelle": ctx.get("vis_quelle"), "om": roh["om"], "ens": {}, "taf": {}, "dwd": {}, "sat": None, "webcam": None,
            "feedback": [], "gelernt": None}


class Speicher:
    def __init__(self, daten=None):
        self.daten = daten or {}                 # {icao: {Laufzeit: Rohwerte}}

    @classmethod
    def laden(cls, out_dir):
        try:
            with gzip.open(os.path.join(out_dir, DATEI), "rt", encoding="utf-8") as f:
                d = json.load(f)
            return cls(d if isinstance(d, dict) else None)
        except FileNotFoundError:
            return cls()
        except Exception as e:  # noqa: BLE001
            log("Rohlaeufe nicht lesbar:", e)
            return cls()

    def speichern(self, out_dir):
        tmp = os.path.join(out_dir, DATEI + ".tmp")
        roh = json.dumps(self.daten, separators=(",", ":"), sort_keys=True).encode("utf-8")
        with open(tmp, "wb") as f:
            f.write(gzip.compress(roh, mtime=0))              # ohne Zeitstempel: gleicher Inhalt, gleicher Cache-Schluessel
        os.replace(tmp, os.path.join(out_dir, DATEI))

    def zugriff(self, ctx, key, now):
        """key "ICAO:vfr" bzw. "ICAO:nvfr" wie in trend_log."""
        return Zugriff(self.daten, ctx, key, now)


class Zugriff:
    def __init__(self, daten, ctx, key, now):
        self.daten, self.ctx, self.now = daten, ctx, now
        self.icao, self.modus = key.split(":")

    def neu(self, t):
        """Stunden des Laufs t, mit den heutigen Regeln bewertet; None, wenn er nicht gespeichert ist."""
        roh = self.daten.get(self.icao, {}).get(t)
        if not roh:
            return None
        try:
            c = ctx_aus(self.ctx, roh, _zeit(t))
            res = assess.build(c) if self.modus == "vfr" else assess.build_mode(c, self.modus)
            return res["stunden"] if res else None
        except Exception as e:  # noqa: BLE001
            log("Neubewertung", self.icao, t, "fehlgeschlagen:", repr(e))
            return None

    def merken(self, t):
        laeufe = self.daten.setdefault(self.icao, {})
        if t not in laeufe:
            laeufe[t] = packen(self.ctx)
        for alt in [k for k in laeufe if (self.now - _zeit(k)).total_seconds() > BEHALTEN_H * 3600]:
            del laeufe[alt]
