"""Prueft die Ausgabedateien der Pipeline vor dem Commit (Workflow update.yml, Schritt "Ausgabe pruefen").

Aufruf:  python validate_output.py [Verzeichnis] [--list Datei]

- Jede vorhandene Datendatei muss gueltiges JSON sein.
- icond2.json muss zusaetzlich 'generated_at' (parsbar) und 'bewertung' (Objekt) enthalten.
- Nur gepruefte, gueltige Dateien werden in die --list-Datei geschrieben; nur diese werden committet.
Exit-Code: 0 alles in Ordnung, 1 icond2.json ungueltig oder fehlt (der Workflow meldet den Lauf dann als fehlgeschlagen),
2 eine Hilfsdatei war ungueltig (sie wird nicht committet, icond2.json aber schon).
"""
import glob
import json
import os
import sys
from datetime import datetime

# EINZIGE Liste der Dateien, die der Bot committen darf (alles andere sind Code und gehoert in manuelle Commits).
DATA_FILES = [
    "icond2.json", "forecast_log.json", "verification.json", "model_compare.json", "calibration.json",
    "learn_log.json", "satellite_log.json", "webcam_features.json", "webcam_landmarks.json",
    "ceiling_compare.json", "ruc_compare.json", "trend_log.json", "niederschlag_beob.json",
]
MAIN = "icond2.json"


def check_icond2(doc):
    """Liste der Fehler (leer = gueltig)."""
    if not isinstance(doc, dict):
        return ["Wurzel ist kein Objekt"]
    errs = []
    g = doc.get("generated_at")
    if not g:
        errs.append("generated_at fehlt")
    else:
        try:
            datetime.strptime(str(g), "%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            errs.append(f"generated_at nicht lesbar: {g!r}")
    if not isinstance(doc.get("bewertung"), dict) or not doc["bewertung"]:
        errs.append("bewertung fehlt oder leer")
    return errs


def validate(outdir="."):
    """-> (gueltige Dateien, {Datei: Fehler})"""
    good, bad = [], {}
    for name in DATA_FILES:
        p = os.path.join(outdir, name)
        if not os.path.exists(p):
            if name == MAIN:
                bad[name] = ["Datei fehlt"]
            continue
        try:
            with open(p, encoding="utf-8") as f:
                doc = json.load(f)
        except Exception as e:  # noqa: BLE001
            bad[name] = [f"kein gueltiges JSON: {e}"]
            continue
        errs = check_icond2(doc) if name == MAIN else []
        if errs:
            bad[name] = errs
        else:
            good.append(name)
    for p in sorted(glob.glob(os.path.join(outdir, "kalibrierung", "kalibrierung-*.md"))):     # Wochenbericht (Text)
        if os.path.getsize(p):
            good.append("kalibrierung/" + os.path.basename(p))
    return good, bad


def main(argv):
    args = [a for a in argv if not a.startswith("--")]
    listfile = argv[argv.index("--list") + 1] if "--list" in argv else None
    if listfile in args:
        args.remove(listfile)
    outdir = args[0] if args else "."
    good, bad = validate(outdir)
    for n in good:
        print("OK", n)
    for n, errs in bad.items():
        print(f"::error file={n}::{n} wird nicht committet: {'; '.join(errs)}")
    if listfile:
        with open(listfile, "w", encoding="utf-8") as f:
            f.write("\n".join(good) + ("\n" if good else ""))
    if MAIN in bad:
        return 1
    return 2 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
