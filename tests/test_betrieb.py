"""Betrieb: Sync ins Datenrepo ueberschreibt keinen fremden Stand, NAS-Rollback nimmt nur die eigene Sicherung,
HA-Paket verweist nur auf Entitaeten, die es selbst anlegt."""
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"


def test_ha_paket_verweist_nur_auf_vorhandene_entitaeten():
    """HA bildet die Entity-ID aus dem Namen ("ICON-D2" -> icon_d2), nicht aus der unique_id."""
    yaml = pytest.importorskip("yaml")
    pkg = yaml.safe_load((ROOT / "ha" / "flugwetter_alter.yaml").read_text(encoding="utf-8"))
    slug = lambda n: re.sub(r"[^a-z0-9]+", "_", n.lower()).strip("_")  # noqa: E731
    da = {f"sensor.{slug(s['name'])}" for r in pkg["rest"] for s in r["sensor"]}
    for block in pkg["template"]:
        for domain, eintraege in block.items():
            da |= {f"{domain}.{slug(s['name'])}" for s in eintraege}
    text = (ROOT / "ha" / "flugwetter_alter.yaml").read_text(encoding="utf-8")
    genutzt = set(re.findall(r"\b(?:binary_sensor|sensor)\.flugwetter_[a-z0-9_]+", text))
    assert genutzt and genutzt <= da, genutzt - da


@pytest.mark.skipif(not (TOOLS / "sync_datarepo.py").exists() or not shutil.which("git"), reason="nur im Hauptrepo")
def test_sync_ueberschreibt_keinen_stand_den_das_hauptrepo_nicht_kennt(tmp_path):
    sys.path.insert(0, str(TOOLS))
    import sync_datarepo as sy
    root, ziel = tmp_path / "haupt", tmp_path / "daten"
    for d in (root / "pipeline", root / "ha", root / "tests", root / "worker", ziel / "ha"):
        d.mkdir(parents=True)
    (root / "requirements.txt").write_text("numpy\n")
    alarm = root / "ha" / "alarm.yaml"
    git = lambda *a: subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *a], check=True, capture_output=True)  # noqa: E731
    git("init", "-q")
    for text in ("alt\n", "neu\n"):
        alarm.write_text(text)
        git("add", "-A")
        git("commit", "-qm", text)
    (ziel / "ha" / "alarm.yaml").write_bytes(b"alt\r\n")               # frueherer Stand (andere Zeilenenden): darf ersetzt werden
    assert sy.main([], root=root, ziel=ziel) == 0
    assert (ziel / "ha" / "alarm.yaml").read_text() == "neu\n"
    (ziel / "ha" / "alarm.yaml").write_text("im Datenrepo korrigiert\n")
    (root / "pipeline" / "neu.py").write_text("x = 1\n")
    assert sy.main([], root=root, ziel=ziel) == 2
    assert (ziel / "ha" / "alarm.yaml").read_text() == "im Datenrepo korrigiert\n"
    assert not (ziel / "neu.py").exists()                               # bei Konflikt wird gar nichts kopiert
    assert sy.main(["--force"], root=root, ziel=ziel) == 0
    assert (ziel / "ha" / "alarm.yaml").read_text() == "neu\n"


PS = shutil.which("powershell") or shutil.which("pwsh")


def _nas(config, *args):
    return subprocess.run([PS, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(TOOLS / "deploy_nas.ps1"), "-Config", str(config), *args],
                          capture_output=True, text=True, errors="replace")


@pytest.mark.skipif(not (TOOLS / "deploy_nas.ps1").exists() or not PS or os.name != "nt", reason="nur im Hauptrepo unter Windows")
def test_rollback_nimmt_die_juengste_eigene_sicherung_nicht_fremde_ordner(tmp_path):
    cfg = tmp_path / "config"
    ziele = {"www/zuhause-flugwetter-card.js": "zuhause-flugwetter-card.js", "flugwetter.yaml": "flugwetter.yaml", ".storage/lovelace_resources": "lovelace_resources"}

    def schreibe(basis, inhalt, namen):
        for n in namen:
            p = basis / n
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(inhalt)

    schreibe(cfg, "kaputt", ziele)
    bak = cfg / "flugwetter_backup"
    schreibe(bak / "20261211-090000", "alt", ziele.values())            # frueheres Namensschema
    schreibe(bak / "flugwetter_20261212-080000", "gut", ziele.values())
    schreibe(bak / "gerichte_20261213-000000", "fremd", ["configuration.yaml"])
    schreibe(bak / "start_card_20261214", "fremd", ziele.values())      # sortiert hinten, gehoert uns nicht
    schreibe(cfg, "neu", ["flugwetter_alter.yaml"])                    # Sicherung ohne diese Datei laesst sie stehen
    r = _nas(cfg, "-Rollback")
    assert r.returncode == 0, r.stdout + r.stderr
    assert [(cfg / z).read_text() for z in ziele] == ["gut", "gut", "gut"]
    assert (cfg / "flugwetter_alter.yaml").read_text() == "neu"
    schreibe(bak / "flugwetter_20261212-090000", "gut2", [*ziele.values(), "flugwetter_alter.yaml"])
    assert _nas(cfg, "-Rollback").returncode == 0
    assert (cfg / "flugwetter_alter.yaml").read_text() == "gut2"


def test_heartbeat_nennt_fehlende_nebenquellen():
    import dwd_icond2 as dwd
    hb = {"status": "ok", "quellen": [], "fehlend": []}
    dwd.quelle_dazu(hb, "Weitere Plätze", True)
    assert hb["status"] == "ok" and hb["fehlend"] == []
    dwd.quelle_dazu(hb, "Weitere Plätze", False)
    assert hb["status"] == "degradiert" and hb["fehlend"] == ["Weitere Plätze"]
    krit = {"status": "kritisch", "quellen": []}
    dwd.quelle_dazu(krit, "Weitere Plätze", False)
    assert krit["status"] == "kritisch"


def test_notam_hinweis_ohne_interne_details():
    import notam
    assert notam.HINWEIS_AUS == "NOTAM derzeit nicht verfügbar – DFS-Briefing nutzen"
