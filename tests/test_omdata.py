"""Open-Meteo faellt aus (429/503): der letzte erfolgreiche Abruf zaehlt, aber nur ein paar Stunden lang."""
from datetime import datetime, timedelta, timezone

import omdata

JETZT = datetime(2026, 12, 12, 8, 0, tzinfo=timezone.utc)
CFG = {"platz": {"icao": "EDNH"}, "betrieb": {"max_alter_om_h": 6}}


def test_bei_ausfall_zaehlt_der_letzte_abruf(tmp_path, monkeypatch):
    morgen = {"2026-12-13T08:00Z": {"wind_speed_10m": 7}}
    werte = {"2026-12-12T08:00Z": {"wind_speed_10m": 9}, **morgen}
    monkeypatch.setattr(omdata, "fetch_hourly", lambda cfg: werte)
    assert omdata.fetch_hourly_gesichert(CFG, str(tmp_path), JETZT) == (werte, None)

    def aus(cfg):
        raise RuntimeError("HTTP 429")

    monkeypatch.setattr(omdata, "fetch_hourly", aus)
    assert omdata.fetch_hourly_gesichert(CFG, str(tmp_path), JETZT + timedelta(hours=2)) == (werte, "2026-12-12T08:00Z")
    assert omdata.fetch_hourly_gesichert(CFG, str(tmp_path), JETZT + timedelta(hours=5)) == (morgen, "2026-12-12T08:00Z")   # heute hoechstens 3 h
    assert omdata.fetch_hourly_gesichert(CFG, str(tmp_path), JETZT + timedelta(hours=7)) == ({}, None)        # zu alt
    anderer = {**CFG, "platz": {"icao": "EDMK"}}
    assert omdata.fetch_hourly_gesichert(anderer, str(tmp_path), JETZT + timedelta(hours=1)) == ({}, None)    # nie fremde Werte
