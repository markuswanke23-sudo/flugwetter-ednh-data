"""Abgleich mit der Vorhersage von gestern (pipeline/trend.py): Vergleichswert "vor" je Stunde."""
from datetime import datetime, timedelta, timezone

import trend

JETZT = datetime(2026, 12, 12, 8, 0, tzinfo=timezone.utc)


def stunden(now, level=0, pg=0.8, pn=0.95, n=6):
    return [{"t": (now + timedelta(hours=i)).strftime("%Y-%m-%dT%H:00Z"), "level": level, "p_gruen": pg, "p_nicht_rot": pn} for i in range(n)]


def test_ohne_fruehere_vorhersage_kein_vergleich():
    log = {}
    h = stunden(JETZT)
    assert trend.anwenden(log, "EDNH:vfr", h, JETZT) is None
    assert "vor" not in h[0] and len(log["EDNH:vfr"]) == 1
    h = stunden(JETZT + timedelta(hours=2))                       # zu jung fuer einen Vergleich, keine neue Aufnahme
    assert trend.anwenden(log, "EDNH:vfr", h, JETZT + timedelta(hours=2)) is None and len(log["EDNH:vfr"]) == 1


def test_vergleich_mit_der_aufnahme_von_gestern():
    log = {}
    start = JETZT
    for k in range(0, 33, 3):                                     # Vorhersage fuer dieselben Stunden, wird ab +9 h schlechter
        now = start + timedelta(hours=k)
        h = stunden(start + timedelta(hours=40), level=0 if k < 9 else 1, pg=0.8 if k < 9 else 0.2)
        stand = trend.anwenden(log, "X", h, now)
    assert stand == (start + timedelta(hours=6)).strftime("%Y-%m-%dT%H:%MZ")     # juengste, die mindestens 24 h alt ist
    assert h[0]["vor"] == [0, 0.8, 0.95] and h[0]["level"] == 1
    assert all(trend._alter_h(a, now) <= trend.BEHALTEN_H for a in log["X"])


def test_fehlende_stunden_und_naechte():
    log = {}
    alt = stunden(JETZT + timedelta(hours=10), n=3)
    alt[1].update(level=3, p_nicht_rot=None, p_gruen=None)        # Nacht: kein Vergleichswert
    trend.anwenden(log, "X", alt, JETZT)
    neu = stunden(JETZT + timedelta(hours=10), n=5)
    assert trend.anwenden(dict(X=list(log["X"])), "X", stunden(JETZT + timedelta(hours=10)), JETZT + timedelta(hours=5)) is None   # juenger als MIN_H
    stand = trend.anwenden(log, "X", neu, JETZT + timedelta(hours=17))            # naechster Tag, noch keine 24 h
    assert stand == "2026-12-12T08:00Z"
    assert ["vor" in h for h in neu] == [True, False, True, False, False]


def test_letzter_tag_nimmt_die_naechstjuengere_aufnahme():
    log = {}
    trend.anwenden(log, "X", stunden(JETZT, n=30), JETZT)                                    # reicht nur 30 h
    trend.anwenden(log, "X", stunden(JETZT, level=1, n=60), JETZT + timedelta(hours=6))      # reicht weiter, noch am selben Tag
    neu = stunden(JETZT + timedelta(hours=28), level=2, n=4)
    stand = trend.anwenden(log, "X", neu, JETZT + timedelta(hours=26))
    assert stand == "2026-12-12T08:00Z"
    assert [h["vor"][0] for h in neu] == [0, 0, 1, 1]


def test_speichern_und_laden(tmp_path):
    log = {}
    trend.anwenden(log, "X", stunden(JETZT), JETZT)
    trend.save(str(tmp_path), log)
    assert trend.load(str(tmp_path)) == log and trend.load(str(tmp_path / "fehlt")) == {}


def test_vergleich_nur_mit_derselben_regelversion():
    log = {}
    ziel = stunden(JETZT + timedelta(hours=30))
    trend.anwenden(log, "X", ziel, JETZT, "alt")
    neu = stunden(JETZT + timedelta(hours=30), level=2)
    assert trend.anwenden(log, "X", neu, JETZT + timedelta(hours=26), "neu") is None and "vor" not in neu[0]   # andere Regeln
    assert [a["r"] for a in log["X"]] == ["alt", "neu"]
    spaeter = stunden(JETZT + timedelta(hours=30), level=1)
    assert trend.anwenden(log, "X", spaeter, JETZT + timedelta(hours=51), "neu") == (JETZT + timedelta(hours=26)).strftime("%Y-%m-%dT%H:%MZ")
    assert spaeter[0]["vor"][0] == 2


def test_nach_regelaenderung_wird_sofort_neu_gemerkt():
    log = {}
    trend.anwenden(log, "X", stunden(JETZT), JETZT, "alt")
    trend.anwenden(log, "X", stunden(JETZT), JETZT + timedelta(minutes=30), "neu")
    assert [a["r"] for a in log["X"]] == ["alt", "neu"]


def test_vergleich_ohne_ensemble_anteil():
    log = {}
    h = stunden(JETZT + timedelta(hours=30), level=2, pn=0.2)
    for x in h:
        x["oe"] = [0, 0.8, 0.95]                            # Werte ohne ECMWF-Anteil
    trend.anwenden(log, "X", h, JETZT)
    neu = stunden(JETZT + timedelta(hours=30))
    trend.anwenden(log, "X", neu, JETZT + timedelta(hours=26))
    assert neu[0]["vor"] == [0, 0.8, 0.95]


class _Roh:
    """Gespeicherte Rohwerte: liefert die mit neuen Regeln bewerteten Stunden."""
    def __init__(self, neu):
        self._neu, self.gemerkt = neu, []

    def neu(self, t):
        return self._neu

    def merken(self, t):
        self.gemerkt.append(t)


def test_nach_regelaenderung_werden_fruehere_laeufe_neu_bewertet():
    log, spaeter = {}, JETZT + timedelta(hours=26)
    ziel = JETZT + timedelta(hours=30)
    trend.anwenden(log, "X", stunden(ziel), JETZT, "alt", _Roh(None))
    jetzt = stunden(ziel, level=1, pg=0.3)
    roh = _Roh(stunden(ziel, level=2, pg=0.0, pn=0.2))                  # derselbe Lauf, mit den neuen Regeln bewertet
    assert trend.anwenden(log, "X", jetzt, spaeter, "neu", roh) == JETZT.strftime("%Y-%m-%dT%H:%MZ")
    assert jetzt[0]["vor"] == [2, 0.0, 0.2] and log["X"][0]["r"] == "neu"
    assert roh.gemerkt == [spaeter.strftime("%Y-%m-%dT%H:%MZ")]


def test_niederschlag_geht_mit_in_den_vergleich():
    h = {"level": 1, "p_gruen": 0.0, "p_nicht_rot": 0.6, "niederschlag_pct": 40, "nds_f": 0.85}
    assert trend._werte(trend._code(h)) == [1, 0.0, 0.6, 40, 0.85]
    assert trend._werte(10000 + 20 * 100 + 20) == [1, 1.0, 1.0]           # alte Aufnahmen ohne Niederschlag
