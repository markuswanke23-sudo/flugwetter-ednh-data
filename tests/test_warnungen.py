"""Amtliche Warnungen (pipeline/warnungen.py). Testdaten: echte CAP-Dateien aus DISTRICT_DWD_STAT vom 14.12.2026 06:50 UTC."""
import json
import os
import zipfile
from datetime import datetime, timezone

import fwconfig
import plaetze
import regelversion
import veroeffentlichen
import warnungen as w

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "dwd_district_stat_2026-12-14.zip")
JETZT = datetime(2026, 12, 14, 7, 0, tzinfo=timezone.utc)
NAME = "Z_CAP_C_EDZW_20261214065059_PVW_STATUS_PREMIUMDWD_DISTRICT_DE.zip"
P = {p["icao"]: p for p in plaetze.load()}
KEMPTEN_STADT = {"lat": 47.7267, "lon": 10.3139}           # kreisfreie Stadt: Ausschnitt (EXCLUDE_POLYGON) im Kreis Oberallgaeu


def zip_bytes():
    with open(FIXTURE, "rb") as f:
        return f.read()


def meldungen():
    with zipfile.ZipFile(FIXTURE) as z:
        return [w.lies_meldung(z.read(n)) for n in z.namelist()]


def netz(dwd=True, bs=None, vorher=None, rufe=None):
    """Ersatz fuer net.get: DWD-Verzeichnis + Archiv, Bright Sky (dict oder None = 500), frueher veroeffentlichte Dateien."""
    def holen(url, timeout=60, retries=3, **_):
        if rufe is not None:
            rufe.append(url)
        if "opendata.dwd.de" in url:
            if not dwd:
                raise OSError("DWD nicht erreichbar")
            if url.endswith("/"):
                return (f'<a href="{NAME.replace("065059", "064000")}">a</a> <a href="{NAME}">b</a>'
                        f' <a href="Z_CAP_C_EDZW_LATEST_PVW_STATUS_PREMIUMDWD_DISTRICT_DE.zip">l</a>').encode()
            assert url.endswith(NAME), "juengster Stand"
            return zip_bytes()
        if "brightsky" in url:
            if bs is None:
                raise OSError("500 Internal Server Error")
            return json.dumps(bs).encode()
        ic = url.rsplit("/", 1)[1][:4]
        if vorher and ic in vorher:
            return json.dumps(vorher[ic]).encode()
        raise OSError("404")
    return holen


BS = {"location": {"name": "Bad Wörishofen", "district": "Unterallgäu"}, "alerts": [
    {"status": "actual", "event_de": "FROST", "severity": "minor", "onset": "2026-12-14T06:00:00+00:00", "expires": "2026-12-14T09:00:00+00:00",
     "headline_de": "Amtliche WARNUNG vor FROST", "description_de": "Es tritt leichter Frost auf."},
    {"status": "test", "event_de": "TEST", "severity": "minor", "onset": "2026-12-14T06:00:00+00:00", "expires": None},
    {"status": "actual", "event_de": "ALT", "severity": "severe", "onset": "2026-12-13T06:00:00+00:00", "expires": "2026-12-14T06:00:00+00:00"}]}

VORHER = {"icao": "EDNH", "verfuegbar": True, "quelle": "dwd", "stand": "2026-12-14T03:00Z", "generated_at": "2026-12-14T03:00Z", "veraltet_min": 60,
          "warnungen": [{"ereignis": "GLÄTTE", "stufe": "minor", "beginn": "2026-12-14T00:00Z", "ende": "2026-12-14T12:00Z", "beschreibung": "x"},
                        {"ereignis": "NEBEL", "stufe": "minor", "beginn": "2026-12-14T00:00Z", "ende": "2026-12-14T05:00Z", "beschreibung": "y"}]}


def test_platz_im_und_ausserhalb_des_warngebiets():
    docs = w.sammle(list(P.values()), JETZT, holen=netz())
    edmk = docs["EDMK"]
    assert edmk["quelle"] == "dwd" and edmk["stand"] == "2026-12-14T06:50Z" and edmk["generated_at"] == edmk["stand"]
    assert {x["ereignis"] for x in edmk["warnungen"]} == {"SCHNEEFALL", "DAUERREGEN", "STURMBÖEN"}
    x = edmk["warnungen"][0]
    assert set(x) == {"ereignis", "stufe", "beginn", "ende", "ueberschrift", "beschreibung", "gebiet"}
    assert x["gebiet"] == "Kreis Oberallgäu" and x["stufe"] == "moderate" and x["ueberschrift"].startswith("Amtliche WARNUNG")
    assert x["beginn"] < x["ende"] and len(x["beschreibung"]) <= 302
    assert [y["gebiet"] for y in docs["ETHA"]["warnungen"]] == ["Kreis Weilheim-Schongau"]
    assert docs["EDNH"]["verfuegbar"] is True and docs["EDNH"]["warnungen"] == []         # erreichbar, Platz ausserhalb: wirklich keine
    assert docs["EDDS"]["warnungen"] == []


def test_ausschnitt_im_kreis_zaehlt_nicht():
    for m in meldungen():
        if m["ereignis"] != "STURMBÖEN":
            assert "Kreis Oberallgäu" not in w.trifft(m, KEMPTEN_STADT["lat"], KEMPTEN_STADT["lon"])
    assert any("Kreis Oberallgäu" in w.trifft(m, P["EDMK"]["lat"], P["EDMK"]["lon"]) for m in meldungen())   # Flugplatz Durach liegt im Kreis


def test_abgelaufene_warnung_faellt_weg():
    spaeter = datetime(2026, 12, 14, 9, 30, tzinfo=timezone.utc)                          # Sturmboeen endeten 09:00 UTC
    assert "STURMBÖEN" not in {x["ereignis"] for x in w.fuer_platz(meldungen(), P["EDMK"], spaeter)}
    assert "STURMBÖEN" in {x["ereignis"] for x in w.fuer_platz(meldungen(), P["EDMK"], JETZT)}
    assert w.fuer_platz(meldungen(), P["EDMK"], datetime(2026, 12, 16, tzinfo=timezone.utc)) == []


def test_uebungen_und_aufhebungen_zaehlen_nicht():
    with zipfile.ZipFile(FIXTURE) as z:
        x = z.read(z.namelist()[0]).decode("utf-8")
    assert w.lies_meldung(x.encode()) is not None
    assert w.lies_meldung(x.replace("<status>Actual</status>", "<status>Test</status>").encode()) is None
    assert w.lies_meldung(x.replace("<responseType>Prepare</responseType>", "<responseType>AllClear</responseType>").encode()) is None


def test_ausland_ist_nicht_verfuegbar_statt_keine_warnungen():
    docs = w.sammle([P["LSZR"], P["LOWI"]], JETZT, holen=netz())
    for d in docs.values():
        assert d["verfuegbar"] is False and d["ausland"] and "warnungen" not in d


def test_dwd_ausfall_bright_sky():
    d = w.sammle([P["EDNH"]], JETZT, holen=netz(dwd=False, bs=BS))["EDNH"]
    assert d["quelle"] == "brightsky" and d["stand"] == "2026-12-14T07:00Z"
    assert [x["ereignis"] for x in d["warnungen"]] == ["FROST"]                            # Test und abgelaufene nicht
    assert d["warnungen"][0]["gebiet"] == "Bad Wörishofen" and d["warnungen"][0]["ende"] == "2026-12-14T09:00Z"


def test_beide_quellen_aus_letzter_stand_behaelt_seine_zeit():
    d = w.sammle([P["EDNH"]], JETZT, holen=netz(dwd=False, vorher={"EDNH": VORHER}))["EDNH"]
    assert d["stand"] == "2026-12-14T03:00Z" and d["generated_at"] == d["stand"]           # alt bleibt alt
    assert [x["ereignis"] for x in d["warnungen"]] == ["GLÄTTE"]                           # NEBEL ist abgelaufen


def test_alles_aus_heisst_nicht_verfuegbar():
    d = w.sammle([P["EDNH"]], JETZT, holen=netz(dwd=False))["EDNH"]
    assert d["verfuegbar"] is False and "warnungen" not in d and "generated_at" not in d
    assert d["grund"] == "DWD und Bright Sky nicht erreichbar"


def test_zu_alter_dwd_stand_gilt_als_ausfall():
    spaet = datetime(2026, 12, 14, 8, 30, tzinfo=timezone.utc)                             # Stand 06:50 -> 100 min
    assert w.sammle([P["EDMK"]], spaet, holen=netz(bs=BS))["EDMK"]["quelle"] == "brightsky"
    d = w.sammle([P["EDMK"]], spaet, holen=netz())["EDMK"]                                 # ohne Bright Sky: alter DWD-Stand, als solcher
    assert d["quelle"] == "dwd" and d["stand"] == "2026-12-14T06:50Z" and d["warnungen"]


def test_nach_drei_fehlschlaegen_keine_weiteren_versuche():
    rufe = []
    w.sammle([p for p in P.values() if p["icao"].startswith("ED")], JETZT, holen=netz(dwd=False, rufe=rufe))
    assert sum("brightsky" in u for u in rufe) == w.ABBRUCH_NACH
    assert sum("workers.dev" in u for u in rufe) == w.ABBRUCH_NACH


def test_dateien_je_platz_und_im_buendel(tmp_path):
    w.run(fwconfig.load(), list(P.values()), str(tmp_path), now=JETZT, holen=netz())
    assert {f.name for f in (tmp_path / "warnungen").iterdir()} == {ic + ".json" for ic in P}
    with open(tmp_path / "icond2.json", "w", encoding="utf-8") as f:
        json.dump({"generated_at": "2026-12-14T07:00:00Z", "bewertung": {"x": 1}}, f)
    _, kopf = veroeffentlichen.baue(str(tmp_path))
    assert "warnungen/EDNH.json" in kopf["dateien"] and "warnungen/LOWS.json" in kopf["dateien"]


def test_warnungen_aendern_die_regelversion_nicht():
    cfg = fwconfig.load()
    assert cfg["warnungen"]["veraltet_min"] == 60
    assert regelversion.version(cfg) == regelversion.version({k: v for k, v in cfg.items() if k != "warnungen"})
