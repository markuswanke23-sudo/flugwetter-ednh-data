"""JSON-Pruefung vor dem Commit (validate_output.py) und Absicherung der Workflow-Regeln (update.yml)."""
import json
import os

import pytest

import validate_output as vo

HERE = os.path.dirname(__file__)


def _doc(**kw):
    d = {"generated_at": "2026-12-09T08:00:00Z", "bewertung": {"jetzt": {"level": 0}}}
    d.update(kw)
    return d


def _write(p, name, obj):
    (p / name).write_text(obj if isinstance(obj, str) else json.dumps(obj), encoding="utf-8")


def test_gueltige_datei_wird_freigegeben(tmp_path):
    _write(tmp_path, "icond2.json", _doc())
    _write(tmp_path, "forecast_log.json", [])
    good, bad = vo.validate(str(tmp_path))
    assert good == ["icond2.json", "forecast_log.json"] and bad == {}


@pytest.mark.parametrize("doc,teil", [
    ({"bewertung": {"a": 1}}, "generated_at fehlt"),
    (_doc(generated_at="gestern"), "nicht lesbar"),
    ({"generated_at": "2026-12-09T08:00:00Z"}, "bewertung"),
    (_doc(bewertung={}), "bewertung"),
    (_doc(bewertung=[1]), "bewertung"),
    ([1, 2], "kein Objekt"),
])
def test_icond2_ohne_pflichtfelder_wird_abgelehnt(tmp_path, doc, teil):
    _write(tmp_path, "icond2.json", doc)
    good, bad = vo.validate(str(tmp_path))
    assert "icond2.json" not in good
    assert any(teil in e for e in bad["icond2.json"])


def test_abgeschnittenes_json_wird_nicht_committet(tmp_path):
    _write(tmp_path, "icond2.json", '{"generated_at": "2026-12-09T08:00:00Z", "bewert')
    _write(tmp_path, "forecast_log.json", [1])
    good, bad = vo.validate(str(tmp_path))
    assert "icond2.json" in bad and good == ["forecast_log.json"]


def test_fehlende_icond2_ist_fehler_fehlende_hilfsdatei_nicht(tmp_path):
    _write(tmp_path, "forecast_log.json", [])
    good, bad = vo.validate(str(tmp_path))
    assert "icond2.json" in bad and "verification.json" not in bad


def test_exit_codes_und_liste(tmp_path):
    lst = tmp_path / "liste.txt"
    _write(tmp_path, "icond2.json", _doc())
    _write(tmp_path, "learn_log.json", "kaputt{")
    assert vo.main([str(tmp_path), "--list", str(lst)]) == 2          # Hilfsdatei ungueltig, icond2.json ok
    assert lst.read_text().split() == ["icond2.json"]
    _write(tmp_path, "icond2.json", "kaputt{")
    assert vo.main([str(tmp_path), "--list", str(lst)]) == 1          # icond2.json ungueltig
    assert lst.read_text().strip() == ""


def _workflow():
    for p in (os.path.join(HERE, "..", "pipeline", "update.yml"), os.path.join(HERE, "..", ".github", "workflows", "update.yml")):
        if os.path.exists(p):
            return open(p, encoding="utf-8").read()
    pytest.skip("update.yml nicht gefunden")


def test_workflow_stagt_nur_daten_und_hat_keine_tests_im_datenlauf():
    y = _workflow()
    assert "git add -A ." not in y and "git add -A\n" not in y and "-X theirs" not in y
    assert "steps.calc.outcome == 'success' || steps.calc.outcome == 'failure'" in y
    assert "validate_output.py" in y and ".stage_list" in y
    assert "pytest" not in y                                            # Tests laufen in tests.yml (push/PR), nicht alle 30 min
    assert "actions/cache/restore@v6" in y and "actions/cache/save@v6" in y


def test_workflow_veroeffentlicht_bei_cloudflare_und_hat_nur_einen_alarmweg():
    y = _workflow()
    assert "secrets.DATEN_TOKEN" in y and "run: python veroeffentlichen.py ." in y
    # nach der Pruefung, aber vor dem Git-Commit: ein Fehler bei GitHub haelt die Auslieferung nicht auf
    assert y.index("Ausgabe pruefen") < y.index("Bei Cloudflare veroeffentlichen") < y.index("Daten committen")
    assert "HC_PING_URL" not in y                    # Alarm bei Datenstillstand kommt nur noch aus dem Daten-Worker
