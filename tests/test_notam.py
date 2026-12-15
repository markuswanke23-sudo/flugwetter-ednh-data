"""Tests fuer den VFR-NOTAM-Filter (notam.py)."""
import json
import socket
import urllib.error
from datetime import datetime, timezone
from pathlib import Path

import pytest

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


def test_lage_hoehe_und_alle_waehlbaren_plaetze():
    """Karte braucht Mittelpunkt, Radius und Untergrenze; jeder waehlbare Platz wird abgefragt und liegt im Gebiet."""
    now_ts = int(datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc).timestamp())
    r = notam.filter_vfr_notams([{"id": "N1", "itema": "EDMM", "code23": "RT", "code45": "CA", "traffic": "V", "lower": 0, "upper": 60,
                                  "lat": _scale(47.73), "lon": _scale(10.32), "radius": 5, "iteme": "ED-R ACTIVE"}], now_ts)
    assert (round(r[0]["lat"], 2), round(r[0]["lon"], 2), r[0]["radius_nm"], r[0]["lo_fl"]) == (47.73, 10.32, 5.0, 0)
    plaetze = json.loads((Path(notam.__file__).parent / "plaetze.json").read_text(encoding="utf-8"))
    plaetze = plaetze.get("plaetze", plaetze) if isinstance(plaetze, dict) else plaetze
    for p in plaetze:
        assert p["icao"] in notam.QUERY_ITEMAS and notam._in_bbox(p["lat"], p["lon"]), p["icao"]


# ---- Zeilen in der Form, wie die API sie wirklich liefert (itema ist eine Liste, PERM = 2147483647, Nummer in series/number/year) ----
NOW = int(datetime(2026, 12, 15, 8, 0, tzinfo=timezone.utc).timestamp())


def _zeile(i, itema, q23, q45, text, **kw):
    r = {"id": i, "series": "E", "number": 4812, "year": 26, "type": "N", "fir": "EDMM", "code23": q23, "code45": q45, "traffic": "IV",
         "lower": 0, "upper": 999, "lat": _scale(48.12), "lon": _scale(10.52), "radius": 5, "startvalidity": NOW - 86400,
         "endvalidity": NOW + 86400, "estimation": None, "itema": itema, "itemd": None, "iteme": text, "itemf": None, "itemg": None}
    r.update(kw)
    return r


def test_itema_als_liste_ergibt_den_platz_und_die_nummer():
    """Platz mit bekannten NOTAM (EDMN, AD CLSD): loc ist der Platz, nicht der Listentext; id bleibt die Datenbanknummer."""
    res = notam.filter_vfr_notams([_zeile(16793526, ["EDMN"], "FA", "LC", "AD CLSD, EXC CORPORATE FLT.")], NOW)
    assert len(res) == 1
    x = res[0]
    assert x["loc"] == "EDMN" and "orte" not in x
    assert (x["id"], x["nr"]) == ("16793526", "E4812/26")
    assert (x["kat"], x["prio"], x["kurz"]) == ("Platz / Piste", 1, "Platz geschlossen")


def test_mehrere_orte_lokaler_platz_vor_fir():
    res = notam.filter_vfr_notams([
        _zeile(1, ["EDGG", "EDMM"], "WP", "LW", "PJE ACTIVE"),
        _zeile(2, ["LIMM", "LOVV"], "OB", "CE", "CRANE ERECTED"),
        _zeile(3, ["EDMM", "EDJA"], "WP", "LW", "PJE ACTIVE"),
    ], NOW)
    assert {x["id"]: x["loc"] for x in res} == {"1": "EDGG", "2": "LOVV", "3": "EDJA"}
    assert {x["id"]: x.get("orte") for x in res}["1"] == ["EDGG", "EDMM"]


def test_platz_ohne_eigene_notam_und_ohne_treffer():
    """EDNH hat zurzeit keine NOTAM: leere Liste ist ein Ergebnis (ok), kein Fehler."""
    assert notam.filter_vfr_notams([], NOW) == []
    assert notam.filter_vfr_notams([_zeile(9, ["EDNH"], "IL", "AS", "ILS RWY 24 U/S", traffic="I ")], NOW) == []


def test_perm_und_geschaetztes_ende_und_zeitplan():
    res = notam.filter_vfr_notams([
        _zeile(1, ["EDJA"], "MR", "LC", "RWY 06/24 CLSD", endvalidity=notam.PERM_TS, estimation="EST"),
        _zeile(2, ["EDJA"], "FA", "HW", "WIP IN AREA BTN RWY 06/24", itemd="OCT 30-DEC 18 2100-0500", itemf="GND", itemg="394FT AGL"),
    ], NOW)
    perm, plan = {x["id"]: x for x in res}["1"], {x["id"]: x for x in res}["2"]
    assert perm["bis"] is None and perm["perm"] is True and perm["est"] is True       # nicht "19.01.2038" anzeigen
    assert plan["bis"] == "2026-12-16T08:00:00Z" and plan["perm"] is False and plan["est"] is False
    assert (plan["d"], plan["f"], plan["g"]) == ("OCT 30-DEC 18 2100-0500", "GND", "394FT AGL")
    assert "d" not in perm


@pytest.mark.parametrize("text,erwartet", [
    ("TRAINING FLIGHTS ARE NOT PERMITTED.", "TRAINING FLIGHTS ARE NOT PERMITTED"),         # FLIGHT enthaelt LIGHT, ist keine Befeuerung
    ("RWY 07/25 (GRASS) AVBL PPR.", "RWY 07/25 (GRASS) AVBL PPR"),                         # Gras allein ist keine Platzarbeit
    ("FOR TRAFFIC INFORMATION CONTACT MUNICH.", "FOR TRAFFIC INFORMATION CONTACT MUNICH"),  # INFORMATION ist nicht INFO
    ("SEQUENCED FLASHING LIGHTS RWY 25 U/S.", "Befeuerung"),
    ("GRASS CUTTING IN PROGRESS.", "Bau- / Platzarbeiten"),
    ("RWY 06/24 CLSD.", "Piste gesperrt"),
    ("GRASS TWY CLSD.", "Rollweg gesperrt"),
    ("UAS OPERATION 1NM RADIUS", "Drohnen / UAS"),
    ("CRANE ERECTED 131 DEG 1419M FROM ARP", "Hindernis / Kran"),
    ("PJE ACTIVE", "Fallschirmspringen"),
    ("GLIDER OPS", "Segelflug-Aktivität"),
])
def test_kurztext_trifft_nur_ganze_stichwoerter(text, erwartet):
    assert notam._short_summary("Platz / Piste", text) == erwartet


# ---- Zugang: Token-Zwischenspeicher, Fehlerfaelle (401, 429, Zeitueberschreitung), je ein Platz mit und ohne NOTAM ----
@pytest.fixture
def zugang(monkeypatch, tmp_path):
    monkeypatch.setenv("AUTOROUTER_USER", "nutzer@example.org")
    monkeypatch.setenv("AUTOROUTER_PASS", "geheim-fuer-den-test")
    monkeypatch.setattr(notam, "TOKEN_DATEI", str(tmp_path / "t.enc"))
    return tmp_path / "t.enc"


def _jetzt():
    return datetime.fromtimestamp(NOW, tz=timezone.utc)


def test_token_wird_verschluesselt_gespeichert_und_wiederverwendet(zugang, monkeypatch):
    angefordert, benutzt = [], []
    monkeypatch.setattr(notam, "_token_anfordern", lambda u, p, timeout=20: (angefordert.append(1) or "TOK-%d" % len(angefordert), 259200))
    monkeypatch.setattr(notam, "_fetch_rows", lambda tok, now_ts, **k: (benutzt.append(tok) or [_zeile(1, ["EDMN"], "FA", "LC", "AD CLSD.")]))
    r1 = notam.fetch({}, _jetzt())
    r2 = notam.fetch({}, _jetzt())
    assert r1["ok"] and r2["ok"] and r1["fmt"] == notam.FMT and r1["items"][0]["loc"] == "EDMN"
    assert len(angefordert) == 1 and benutzt == ["TOK-1", "TOK-1"]                      # zweiter Lauf: kein neues Token
    roh = zugang.read_bytes()
    assert b"TOK-1" not in roh and b"nutzer" not in roh and b"geheim" not in roh          # nichts im Klartext
    # anderes Konto oder beschaedigte Datei: Token gilt nicht
    assert notam._token_laden(zugang, "nutzer@example.org", "anderes-passwort", NOW) is None
    zugang.write_bytes(roh[:-1] + bytes([roh[-1] ^ 1]))
    assert notam._token_laden(zugang, "nutzer@example.org", "geheim-fuer-den-test", NOW) is None
    # abgelaufen
    notam._token_speichern(zugang, "nutzer@example.org", "geheim-fuer-den-test", "ALT", NOW - 1)
    assert notam._token_laden(zugang, "nutzer@example.org", "geheim-fuer-den-test", NOW) is None


def test_401_mit_gespeichertem_token_holt_genau_ein_neues(zugang, monkeypatch):
    notam._token_speichern(zugang, "nutzer@example.org", "geheim-fuer-den-test", "ABGELEHNT", NOW + 3600)
    neu, benutzt = [], []

    def rows(tok, now_ts, **k):
        benutzt.append(tok)
        if tok == "ABGELEHNT":
            raise notam.NotamHttpFehler(401, "NOTAM HTTP 401")
        return []
    monkeypatch.setattr(notam, "_token_anfordern", lambda u, p, timeout=20: (neu.append(1) or "FRISCH", 3600 * 72))
    monkeypatch.setattr(notam, "_fetch_rows", rows)
    r = notam.fetch({}, _jetzt())
    assert r["ok"] is True and r["items"] == [] and benutzt == ["ABGELEHNT", "FRISCH"] and len(neu) == 1


@pytest.mark.parametrize("fehler", [
    notam.NotamHttpFehler(401, "NOTAM HTTP 401"),                       # frisches Token abgelehnt: kein zweiter Versuch
    notam.NotamHttpFehler(429, "NOTAM HTTP 429"),                       # Ratenbegrenzung
    notam.NotamHttpFehler(403, "Token HTTP 403: privileges"),           # Konto ohne API-Recht (Stand bis 15.12.2026)
    socket.timeout("timed out"),                                         # Zeitueberschreitung
    urllib.error.URLError("Netz weg"),
])
def test_fehler_ergeben_den_hinweis_und_nie_eine_ausnahme(zugang, monkeypatch, fehler):
    monkeypatch.setattr(notam, "_token_anfordern", lambda u, p, timeout=20: ("T", 3600 * 72))

    def rows(tok, now_ts, **k):
        raise fehler
    monkeypatch.setattr(notam, "_fetch_rows", rows)
    r = notam.fetch({}, _jetzt())
    assert r["ok"] is False and r["konfiguriert"] is True and r["items"] == [] and r["hinweis"] == notam.HINWEIS_AUS
    assert "Token" not in json.dumps(r) and "nutzer" not in json.dumps(r)


def test_http_fehler_der_api_traegt_den_statuscode(monkeypatch):
    def urlopen(req, timeout=0):
        raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {}, None)
    monkeypatch.setattr(notam.urllib.request, "urlopen", urlopen)
    with pytest.raises(notam.NotamHttpFehler) as e:
        notam._fetch_rows("T", NOW)
    assert e.value.code == 429
