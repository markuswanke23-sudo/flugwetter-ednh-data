"""Rohwerte je Lauf (pipeline/rohlauf.py): ein gespeicherter Lauf ergibt mit denselben Regeln wieder dieselben Stufen."""
import assess
import rohlauf
import trend
from fixtures import make_ctx


def test_gespeicherter_lauf_wird_gleich_bewertet(tmp_path):
    ctx = make_ctx(metars=[], n=30)
    original = assess.build(ctx)["stunden"]
    s = rohlauf.Speicher()
    t = ctx["now"].strftime("%Y-%m-%dT%H:%MZ")
    s.zugriff(ctx, "EDNH:vfr", ctx["now"]).merken(t)
    s.speichern(tmp_path)
    geladen = rohlauf.Speicher.laden(tmp_path)
    neu = geladen.zugriff(ctx, "EDNH:vfr", ctx["now"]).neu(t)
    codes = lambda hs: [(h["t"], trend._code(h)) for h in hs[2:]]       # die ersten Stunden haengen an Beobachtungen
    assert codes(neu) == codes(original)
    assert geladen.zugriff(ctx, "EDNH:vfr", ctx["now"]).neu("2020-01-01T00:00Z") is None
    inhalt = (tmp_path / rohlauf.DATEI).read_bytes()
    geladen.speichern(tmp_path)
    assert (tmp_path / rohlauf.DATEI).read_bytes() == inhalt              # gleicher Inhalt, gleicher Cache-Schluessel
