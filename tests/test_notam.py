"""Tests fuer den VFR-NOTAM-Filter (notam.py)."""
from datetime import datetime, timezone

import notam


def _scale(deg):
    return int(round(deg * (1 << 30) / 90.0))


def test_filter_keeps_vfr_local_and_bbox_edmm_and_drops_ifr_and_far():
    now_ts = int(datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc).timestamp())
    rows = [
        # 1) Lokaler Platz EDNH, VFR, aktiv -> behalten (Prio 1)
        {"id": "E0001/26", "itema": "EDNH", "code23": "FA", "code45": "LC", "traffic": "V", "lower": 0, "upper": 50,
         "startvalidity": now_ts - 3600, "endvalidity": now_ts + 7200, "iteme": "AD CLSD DUE TO SNOW"},
        # 2) EDMM ED-R im Zielgebiet (bei Kaufbeuren 47.88, 10.62), skalierte Koordinaten -> behalten
        {"id": "B0010/26", "itema": "EDMM", "code23": "RT", "code45": "CA", "traffic": "IV", "lower": 0, "upper": 65,
         "lat": _scale(47.88), "lon": _scale(10.62), "radius": 5,
         "startvalidity": now_ts - 600, "endvalidity": now_ts + 3600, "iteme": "TEMPO RESTRICTED AREA ED-R ACTIVE"},
        # 3) EDMM weit weg (Nuernberg 49.5, 11.1) -> verwerfen
        {"id": "B0011/26", "itema": "EDMM", "code23": "WP", "code45": "LW", "traffic": "V", "lower": 0, "upper": 95,
         "lat": _scale(49.5), "lon": _scale(11.1), "radius": 5,
         "startvalidity": now_ts - 600, "endvalidity": now_ts + 3600, "iteme": "PJE NUERNBERG"},
        # 4) Reines IFR-NOTAM an EDJA -> verwerfen
        {"id": "A0100/26", "itema": "EDJA", "code23": "IL", "code45": "AS", "traffic": "I", "lower": 0, "upper": 999,
         "startvalidity": now_ts - 600, "endvalidity": now_ts + 3600, "iteme": "ILS RWY 24 U/S"},
        # 5) Zu hoch (FL150) -> verwerfen
        {"id": "B0012/26", "itema": "EDMM", "code23": "RA", "code45": "CA", "traffic": "IV", "lower": 150, "upper": 250,
         "lat": _scale(48.0), "lon": _scale(10.6), "radius": 10,
         "startvalidity": now_ts - 600, "endvalidity": now_ts + 3600, "iteme": "HIGH TRA ACTIVE"},
        # 6) Bereits abgelaufen -> verwerfen
        {"id": "E0002/26", "itema": "EDMA", "code23": "WP", "code45": "LW", "traffic": "V", "lower": 0, "upper": 50,
         "startvalidity": now_ts - 7200, "endvalidity": now_ts - 10, "iteme": "EXPIRED PJE"},
    ]
    res = notam.filter_vfr_notams(rows, now_ts)
    ids = [x["id"] for x in res]
    assert ids == ["E0001/26", "B0010/26"]
    assert res[0]["kat"] == "Platz / Piste" and res[0]["prio"] == 1
    assert res[1]["kat"] == "Luftraum / ED-R" and res[1]["hoehe"] == "GND–FL065"


def test_fetch_without_credentials_is_graceful(monkeypatch):
    monkeypatch.delenv("AUTOROUTER_USER", raising=False)
    monkeypatch.delenv("AUTOROUTER_PASS", raising=False)
    r = notam.fetch({}, datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc))
    assert r["ok"] is False and r["konfiguriert"] is False and r["items"] == []
