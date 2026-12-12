"""Prognose-Log: MOSMIX mitschreiben, gefallener Niederschlag (Station, Radar) und die PoP-Tabellen im Wochenbericht."""
import io
import json
import tarfile
import zipfile
from datetime import date, datetime, timezone

import dwd_icond2 as dwd
import fwconfig
import kalibrierbericht as kb
import mosmix
import niederschlag_wahr as nw

CFG = fwconfig.load()
JETZT = datetime(2026, 12, 12, 9, 30, tzinfo=timezone.utc)


def kmz(stand, werte):
    zeiten = "".join(f"<dwd:TimeStep>2026-12-12T{h:02d}:00:00.000Z</dwd:TimeStep>" for h in (8, 9, 10))
    reihen = "".join(f'<dwd:Forecast dwd:elementName="{k}"><dwd:value> {v} </dwd:value></dwd:Forecast>' for k, v in werte.items())
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("m.kml", f"<kml><dwd:IssueTime>{stand}</dwd:IssueTime>{zeiten}{reihen}</kml>")
    return b.getvalue()


def test_mosmix_nur_neue_ausgaben():
    daten = kmz("2026-12-12T09:00:00.000Z", {"VV": "900.00 1200.00 -", "wwM": "10.00 20.00 30.00"})
    block = mosmix.fuers_log(CFG, JETZT, None, holen=lambda url: daten)
    assert block["stand"] == "2026-12-12T09:00Z" and set(block["stationen"]) == {"P919", "10856", "10947", "10946", "10852"}
    reihe = block["stationen"]["P919"]
    assert sorted(reihe) == ["2026-12-12T09:00Z", "2026-12-12T10:00Z"]                     # Vergangenes nicht
    assert reihe["2026-12-12T09:00Z"][:2] == [1200, 20] and reihe["2026-12-12T10:00Z"][0] is None
    assert mosmix.fuers_log(CFG, JETZT, "2026-12-12T09:00Z", holen=lambda url: daten) is None

    def aus(url):
        raise OSError("weg")

    assert mosmix.fuers_log(CFG, JETZT, None, holen=aus) is None
    assert CFG["mosmix"]["quelle"] == "Deutscher Wetterdienst, CC BY 4.0"


def radar_archiv(tag, mm):
    z, s = nw.radolan_index(CFG["platz"]["lat"], CFG["platz"]["lon"])
    zeilen = ["kopf"] * 6 + ["-1 " * 900] * z + [" ".join(["-1"] * s + [str(int(mm * 10))] + ["-1"] * (899 - s))]
    daten = "\n".join(zeilen).encode()
    b = io.BytesIO()
    with tarfile.open(fileobj=b, mode="w:gz") as tf:
        ti = tarfile.TarInfo(f"RW_{tag}-0950.asc")
        ti.size = len(daten)
        tf.addfile(ti, io.BytesIO(daten))
    return b.getvalue()


def test_niederschlag_station_und_radar_mit_zwischenspeicher(tmp_path):
    flog = [{"issued": "2026-12-11T08:00Z", "hours": [{"t": "2026-12-11T09:00Z", "niederschlag_pct": 70}, {"t": "2026-12-11T10:00Z", "niederschlag_pct": 70}]}]
    abrufe = []

    def holen(url):
        abrufe.append(url)
        if "brightsky" in url:
            return json.dumps({"sources": [{"id": 1, "observation_type": "historical"}, {"id": 2, "observation_type": "forecast"}],
                               "weather": [{"source_id": 1, "timestamp": "2026-12-11T09:00:00+00:00", "precipitation": 0.0},
                                           {"source_id": 1, "timestamp": "2026-12-11T10:00:00+00:00", "precipitation": 0.0},
                                           {"source_id": 1, "timestamp": "2026-12-11T11:00:00+00:00", "precipitation": 0.4},
                                           {"source_id": 2, "timestamp": "2026-12-11T12:00:00+00:00", "precipitation": 9.0}]}).encode()
        return radar_archiv("20261211", 0.5)

    b = nw.aktualisieren(str(tmp_path), CFG, flog, date(2026, 12, 12), holen=holen)
    assert b["station"] == {"2026-12-11T09:00Z": 0.0, "2026-12-11T10:00Z": 0.0, "2026-12-11T11:00Z": 0.4} and b["radar"] == {"2026-12-11T10:00Z": 0.5}
    assert b["radar_tage"] == ["2026-12-11"] and b["stationsname"] == "Buchloe"
    abrufe.clear()
    nw.aktualisieren(str(tmp_path), CFG, flog, date(2026, 12, 12), holen=holen)
    assert not any("radolan" in u for u in abrufe)                                        # Radartag nicht doppelt holen

    r = kb.auswerten(flog, {}, {**CFG, "verifikation": {**CFG["verifikation"], "min_stunden_je_bucket": 1}}, b)
    zeile = next(x for x in r["menge"]["station"]["zeilen"] if x["bucket"] == "61-80")
    assert (zeile["n"], zeile["ab01"], zeile["ab03"]) == (2, 50, 50)                      # 09 Uhr trocken, 10 Uhr 0,4 mm danach
    text = kb.bericht(r)
    assert "DWD-Station Buchloe" in text and "Radar RADOLAN" in text and "CC BY 4.0" in text
    leer = kb.bericht(kb.auswerten(flog, {}, CFG, b))
    assert "zu wenig" in leer and "noch nicht belegt" in leer


def test_log_felder():
    h = {"lead_h": 3, "boeen_kt": 14, "basis_klasse": "1000–1500", "sicht_klasse": "5–8", "niederschlag_pct": 30, "niederschlag_mm": 0.2,
         "e": {"w": {"m": [6, 13.5, 250]}}}
    assert dwd.log_felder(h) == {"lead_h": 3, "boeen_kt": 14, "spanne_kt": 7.5, "basis_klasse": "1000–1500", "sicht_klasse": "5–8",
                                 "niederschlag_pct": 30, "niederschlag_mm": 0.2}
    assert dwd.log_felder({"lead_h": 0}) == {"lead_h": 0}
