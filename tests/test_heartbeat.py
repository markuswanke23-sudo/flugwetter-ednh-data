"""Quellenstatus: ein abgewiesener Open-Meteo-Abruf wird erst kritisch, wenn der gespeicherte Stand zu alt ist."""
from datetime import datetime, timedelta, timezone

import dwd_icond2 as dwd

JETZT = datetime(2026, 12, 20, 18, 30, tzinfo=timezone.utc)


def lauf(om_alter_h, prev=None, om=None):
    stand = None if om_alter_h is None else (JETZT - timedelta(hours=om_alter_h)).strftime("%Y-%m-%dT%H:%MZ")
    return dwd.heartbeat(JETZT, prev or {}, JETZT, JETZT, [{"age": 10}], {}, {"x": 1} if om is None else om, {"x": 1}, None, None, [],
                         ens={"x": 1}, om_stand=stand)


def nochmal(hb, om_alter_h, **kw):
    return lauf(om_alter_h, {"bewertung": {"heartbeat": hb}}, **kw)


def test_frischer_stand_wird_nicht_kritisch():
    hb = nochmal(nochmal(lauf(0.5), 1.0), 1.5)
    assert hb["status"] == "degradiert" and "open-meteo" not in hb["ausgefallen"] and "Open-Meteo" in hb["fehlend"]
    assert dwd.exit_code(hb) == 0


def test_alter_stand_wird_beim_zweiten_mal_kritisch():
    erster = lauf(2.5)
    assert erster["status"] == "degradiert"
    zweiter = nochmal(erster, 3.0)
    assert zweiter["status"] == "kritisch" and zweiter["ausgefallen"] == ["open-meteo"] and dwd.exit_code(zweiter) == 2


def test_ohne_gespeicherten_stand_wie_bisher():
    assert nochmal(lauf(None, om={}), None, om={})["status"] == "kritisch"
