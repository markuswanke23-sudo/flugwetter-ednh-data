"""Regelversion (pipeline/regelversion.py): aendert sich mit Regeln und Schwellen, nicht mit Kommentaren."""
import copy
import shutil
from pathlib import Path

import fwconfig
import regelversion

PIPE = Path(regelversion.__file__).parent


def test_kommentare_und_docstrings_zaehlen_nicht():
    a = 'def f(x):\n    return x > 1\n'
    b = 'def f(x):\n    """Text."""\n    # Kommentar\n    return x > 1\n'
    assert regelversion.code_kennung(a) == regelversion.code_kennung(b)
    assert regelversion.code_kennung(a) != regelversion.code_kennung(a.replace("> 1", "> 2"))


def test_konfiguration_und_code_aendern_die_kennung(tmp_path):
    cfg = fwconfig.load()
    v = regelversion.version(cfg)
    assert len(v) == 10 and regelversion.version(cfg) == v
    anders = copy.deepcopy(cfg)
    anders["platzrunde"]["wind"]["boeen_kt"] = [18, 25]
    assert regelversion.version(anders) != v
    nur_hinweis = copy.deepcopy(cfg)
    nur_hinweis["platzrunde"]["_hinweis"] = "neuer Text"
    nur_hinweis["anzeige"]["tendenz_schwelle_pp"] = 15                  # reine Anzeige
    assert regelversion.version(nur_hinweis) == v
    for name in (*regelversion.DATEIEN, "plaetze.json"):
        shutil.copy(PIPE / name, tmp_path / name)
    assert regelversion.version(cfg, str(tmp_path)) == v
    orte = (tmp_path / "plaetze.json").read_text(encoding="utf-8")
    (tmp_path / "plaetze.json").write_text(orte.replace('"circuit_height_ft_agl": 960', '"circuit_height_ft_agl": 1060'), encoding="utf-8")
    assert regelversion.version(cfg, str(tmp_path)) != v                # Platzrunde eines Platzes aendert die Orange-Grenze
    (tmp_path / "plaetze.json").write_text(orte, encoding="utf-8")
    with open(tmp_path / "rating.py", "a", encoding="utf-8") as f:
        f.write("\nNEU = 1\n")
    assert regelversion.version(cfg, str(tmp_path)) != v
