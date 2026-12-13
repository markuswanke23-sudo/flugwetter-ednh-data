"""Buendel fuer den Cloudflare-Speicher (veroeffentlichen.py): Aufbau, Wiederholung, kein Token in der Ausgabe."""
import json
import struct

import pytest
import requests

import veroeffentlichen as vf


def _dateien(p, plaetze=("EDJA", "ETSL"), generated="2026-12-13T12:00:00Z"):
    (p / "icond2.json").write_text(json.dumps({"generated_at": generated, "bewertung": {"regel_version": "r7"}, "u": "Wörishofen"}), encoding="utf-8")
    (p / "plaetze").mkdir()
    for n in plaetze:
        (p / "plaetze" / f"{n}.json").write_text(json.dumps({"icao": n}), encoding="utf-8")
    (p / "plaetze" / "KAPU.json").write_text("{kaputt", encoding="utf-8")


def _auspacken(b):
    n = struct.unpack(">I", b[:4])[0]
    kopf = json.loads(b[4:4 + n])
    return kopf, {k: b[4 + n + s:4 + n + s + l] for k, (s, l) in kopf["dateien"].items()}


def test_buendel_enthaelt_alle_gueltigen_dateien_icond2_zuerst(tmp_path):
    _dateien(tmp_path)
    daten, _ = vf.baue(str(tmp_path))
    kopf, teile = _auspacken(daten)
    assert kopf["v"] == 1 and kopf["generated_at"] == "2026-12-13T12:00:00Z" and kopf["regel_version"] == "r7"
    assert list(teile) == ["icond2.json", "plaetze/EDJA.json", "plaetze/ETSL.json"]
    assert kopf["dateien"]["icond2.json"][0] == 0
    assert teile["icond2.json"] == (tmp_path / "icond2.json").read_bytes()
    assert json.loads(teile["plaetze/ETSL.json"]) == {"icao": "ETSL"}


def test_ohne_generated_at_wird_nichts_gebaut(tmp_path):
    (tmp_path / "icond2.json").write_text(json.dumps({"bewertung": {"a": 1}}), encoding="utf-8")
    with pytest.raises(ValueError):
        vf.baue(str(tmp_path))


class Antwort:
    def __init__(self, status):
        self.status_code, self.text = status, "x"


@pytest.mark.parametrize("folge,erwartet,abrufe", [
    ([200], "ok", 1), ([500, 200], "ok", 2), ([409], "nicht_noetig", 1), ([401], "fehler", 1), ([500, 500, 500], "fehler", 3),
    ([requests.ConnectionError(), 200], "ok", 2),
])
def test_senden_wiederholt_nur_wo_es_sinn_hat(folge, erwartet, abrufe):
    rest, urls = list(folge), []

    def put(url, data, headers, timeout):
        urls.append(url)
        r = rest.pop(0)
        if isinstance(r, Exception):
            raise r
        assert headers["Authorization"] == "Bearer geheim" and data == b"abc"
        return Antwort(r)

    st, antwort = vf.sende("https://d.example/", "geheim", b"abc", put=put, schlaf=lambda s: None)
    assert st == erwartet and len(urls) == abrufe and urls[0] == "https://d.example/buendel"
    assert "geheim" not in antwort


def test_ohne_token_passiert_nichts_und_token_erscheint_nie(tmp_path, capsys, monkeypatch):
    _dateien(tmp_path)
    assert vf.main([str(tmp_path)], env={}) == 0
    monkeypatch.setattr(vf.requests, "put", lambda *a, **k: Antwort(401))
    tokendatei = tmp_path / "token"
    tokendatei.write_text("sehr-geheim\n")
    assert vf.main([str(tmp_path)], env={"DATEN_URL": "https://d.example", "DATEN_TOKEN_FILE": str(tokendatei)}) == 1
    assert "sehr-geheim" not in capsys.readouterr().out


def test_nur_bauen_schreibt_das_buendel(tmp_path):
    _dateien(tmp_path)
    ziel = tmp_path / "b.bin"
    assert vf.main([str(tmp_path), "--nur-bauen", str(ziel)], env={}) == 0
    assert _auspacken(ziel.read_bytes())[0]["dateien"]["icond2.json"]
