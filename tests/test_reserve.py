"""NAS-Reserve (reserve/reserve.py): wann sie rechnet, was sie protokolliert, dass nichts doppelt veroeffentlicht wird."""
import io
import json
import sys
import tarfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(not (ROOT / "reserve" / "reserve.py").exists(), reason="ohne reserve/")
sys.path.insert(0, str(ROOT / "reserve"))


@pytest.fixture
def rs(tmp_path, monkeypatch):
    import reserve
    monkeypatch.setattr(reserve, "BASIS", tmp_path / "freigabe")
    monkeypatch.setattr(reserve, "ZUSTAND", tmp_path / "zustand")
    (tmp_path / "freigabe").mkdir()
    (tmp_path / "zustand" / "secret").mkdir(parents=True)
    (tmp_path / "zustand" / "secret" / "token").write_text("reserve-geheim\n")
    return reserve


def protokoll(rs):
    return (rs.BASIS / "protokoll.log").read_text(encoding="utf-8").splitlines()


def test_token_wandert_aus_der_freigabe(rs):
    quelle = rs.BASIS / "secret" / "token"
    quelle.parent.mkdir()
    quelle.write_text("neues-token\n")
    rs.uebernimm_token()
    assert not quelle.exists() and not quelle.parent.exists()
    assert rs.geheim("token") == "neues-token"
    assert "neues-token" not in "\n".join(protokoll(rs))
    rs.uebernimm_token()                       # ohne neue Datei bleibt alles
    assert rs.geheim("token") == "neues-token" and len(protokoll(rs)) == 1


def test_frische_daten_nichts_tun(rs):
    def nie(*a):
        raise AssertionError("darf nicht rechnen")
    for alter in (0, 30, 60):
        assert rs.lauf(alter_holen=lambda: alter, bauen=nie, senden=nie) == "übersprungen"
    assert protokoll(rs)[-1].endswith("übersprungen - Datenalter vorher 60 min - Eingriffe letzte 24 h: 0")
    assert protokoll(rs)[0][:4].isdigit()


@pytest.mark.parametrize("vorher", [61, 90, None])
def test_alt_oder_nicht_abrufbar_veroeffentlicht(rs, vorher):
    gesendet = []
    erg = rs.lauf(alter_holen=lambda: vorher, bauen=lambda: b"buendel", senden=lambda d: gesendet.append(d) or "veröffentlicht")
    assert erg == "veröffentlicht" and gesendet == [b"buendel"]
    z = protokoll(rs)[-1]
    assert "veröffentlicht - Datenalter vorher " + ("unbekannt" if vorher is None else f"{vorher} min") in z


def test_nach_der_veroeffentlichung_wieder_uebersprungen(rs):
    stand, gesendet = [92], []

    def senden(d):
        gesendet.append(d)
        stand[0] = 0
        return "veröffentlicht"

    assert rs.lauf(alter_holen=lambda: stand[0], bauen=lambda: b"x", senden=senden) == "veröffentlicht"
    assert rs.lauf(alter_holen=lambda: stand[0], bauen=lambda: b"x", senden=senden) == "übersprungen"
    assert len(gesendet) == 1


def test_hauptpipeline_liefert_waehrend_des_rechnens_nicht_doppelt(rs):
    stand = [75]

    def bauen():
        stand[0] = 1
        return b"x"

    def nie(d):
        raise AssertionError("darf nicht senden")
    assert rs.lauf(alter_holen=lambda: stand[0], bauen=bauen, senden=nie) == "übersprungen"


def test_fehler_wird_protokolliert_ohne_geheimnisse(rs):
    def kaputt():
        raise RuntimeError("Berechnung fehlgeschlagen (Exit 1)")
    assert rs.lauf(alter_holen=lambda: 80, bauen=kaputt) == "fehler"
    z = protokoll(rs)[-1]
    assert "FEHLER" in z and "Datenalter vorher 80 min" in z and "Eingriffe letzte 24 h: 0" in z
    assert "geheim" not in "\n".join(protokoll(rs))


def test_eingriffe_der_letzten_24_stunden(rs):
    for n in (1, 2):
        rs.lauf(alter_holen=lambda: 90, bauen=lambda: b"x", senden=lambda d: "veröffentlicht")
        assert f"Eingriffe letzte 24 h: {n} " in protokoll(rs)[-1]
    rs.lauf(alter_holen=lambda: 5)
    assert protokoll(rs)[-1].endswith("Eingriffe letzte 24 h: 2")
    jetzt = __import__("time").time()
    assert rs.eingriffe(jetzt=jetzt + 86399 - 5) == 2
    assert rs.eingriffe(jetzt=jetzt + 86500) == 0


def test_senden_mit_token_und_409(rs):
    gesehen = {}

    def holen(url, daten=None, methode=None, kopf=None, timeout=0):
        gesehen.update(url=url, methode=methode, kopf=kopf)
        return 200, b"{}"
    assert rs.sende(b"x", holen=holen) == "veröffentlicht"
    assert gesehen["methode"] == "PUT" and gesehen["kopf"]["Authorization"] == "Bearer reserve-geheim"
    assert rs.sende(b"x", holen=lambda *a, **k: (409, b"")) == "übersprungen"
    with pytest.raises(RuntimeError) as e:
        rs.sende(b"x", holen=lambda *a, **k: (401, b""))
    assert "geheim" not in str(e.value)


def test_datenalter_liest_status_und_gibt_bei_ausfall_none(rs):
    assert rs.datenalter(holen=lambda *a, **k: (200, json.dumps({"alter_min": 12.5}).encode())) == 12.5

    def aus(*a, **k):
        raise OSError("offline")
    assert rs.datenalter(holen=aus, schlaf=lambda s: None) is None
    assert rs.datenalter(holen=lambda *a, **k: (200, b'{"alter_min":null}'), schlaf=lambda s: None) is None


def test_takt_fuenf_und_fuenfunddreissig(rs):
    um = lambda m, s=0: datetime(2026, 12, 13, 10, m, s, tzinfo=timezone.utc)  # noqa: E731
    assert rs.naechster_lauf(um(0)) == 300
    assert rs.naechster_lauf(um(5)) == 1800
    assert rs.naechster_lauf(um(50)) == 900
    assert rs.naechster_lauf(um(4, 59)) == 1


def _tar(namen):
    b = io.BytesIO()
    with tarfile.open(fileobj=b, mode="w:gz") as t:
        for n, inhalt in namen.items():
            i = tarfile.TarInfo(n)
            i.size = len(inhalt)
            t.addfile(i, io.BytesIO(inhalt))
    return b.getvalue()


def test_code_holen_behaelt_den_letzten_stand_bei_ausfall(rs, tmp_path):
    ziel = rs.ZUSTAND / "code"
    rs.ZUSTAND.mkdir(exist_ok=True)
    assert rs.hole_code(ziel, holen=lambda *a, **k: (200, _tar({"repo-main/dwd_icond2.py": b"neu"})))
    assert (ziel / "dwd_icond2.py").read_bytes() == b"neu"
    assert not rs.hole_code(ziel, holen=lambda *a, **k: (503, b""))
    assert not rs.hole_code(ziel, holen=lambda *a, **k: (200, _tar({"repo-main/anderes": b"x"})))
    assert not rs.hole_code(ziel, holen=lambda *a, **k: (200, _tar({"../draussen": b"x"})))
    assert (ziel / "dwd_icond2.py").read_bytes() == b"neu" and not (rs.ZUSTAND / "draussen").exists()
