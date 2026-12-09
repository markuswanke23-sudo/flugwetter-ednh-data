"""Auswertung des Schattenvergleichs CLC>=50%-Basis (unser Verfahren) gegen das DWD-Feld CEILING (ceiling_compare.json).

  python pipeline/auswerten_ceiling.py [Pfad/zu/ceiling_compare.json]   (Standard: ./ceiling_compare.json, sonst data-repo/ceiling_compare.json)
  Im Datenrepo (flache Struktur): python auswerten_ceiling.py

Je Vorlaufbereich: Anzahl Vergleiche, Medianabweichung CEILING - CLC (nur wo beide eine Wolke unter 8100 ft melden), Anteil gleicher Basisklasse
(Klassengrenzen aus flugwetter_config.json), Anteil 'keine Wolke' uebereinstimmend und die fuer die Platzrunde entscheidenden Faelle
(Schwelle gruen/gelb aus der Konfiguration): CEILING ZUGLEICH unter / CLC ueber der Schwelle und umgekehrt.
Gelesen wird die MEDIAN-Spalte der 9 Kernpunkte (ceil_med/clc_med) und die MIN-Spalte (ceil_min/clc_min)."""
import json
import sys
from bisect import bisect_right
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import fwconfig  # noqa: E402

NONE_FT = 9999
BUCKETS = ((0, 6), (6, 12), (12, 24), (24, 49))


def klasse(ft, edges):
    return len(edges) + 1 if ft is None else bisect_right(edges, ft) if ft < NONE_FT else len(edges) + 1


def summarize(entries, cfg, col="med"):
    """-> {(von, bis): Kennzahlen} fuer die Spalte 'med' oder 'min'."""
    edges = cfg["klassen"]["basis_ft"]
    thr = (cfg["platzrunde"]["gelb"]["basis_agl_ft"], cfg["platzrunde"]["gruen"]["basis_agl_ft"])
    out = {}
    for lo, hi in BUCKETS:
        pairs = [(st[f"clc_{col}"], st[f"ceil_{col}"]) for e in entries for st in e.get("steps", [])
                 if lo <= st["s"] < hi and st.get(f"clc_{col}") is not None and st.get(f"ceil_{col}") is not None]
        if not pairs:
            continue
        both = [(a, b) for a, b in pairs if a < NONE_FT and b < NONE_FT]
        diffs = sorted(b - a for a, b in both)
        k = {"n": len(pairs), "n_beide_wolke": len(both),
             "median_diff_ft": diffs[len(diffs) // 2] if diffs else None,
             "gleiche_klasse": sum(klasse(a, edges) == klasse(b, edges) for a, b in pairs) / len(pairs),
             "keine_wolke_gleich": sum((a >= NONE_FT) == (b >= NONE_FT) for a, b in pairs) / len(pairs)}
        for name, t in zip(("gelb", "gruen"), thr):
            k[f"ceiling_schlechter_{name}"] = sum(b < t <= a for a, b in pairs)     # CEILING unter der Schwelle, CLC darueber
            k[f"ceiling_besser_{name}"] = sum(a < t <= b for a, b in pairs)         # CLC unter der Schwelle, CEILING darueber
        out[(lo, hi)] = k
    return out


def main(argv):
    path = Path(argv[0]) if argv else next((q for q in (Path("ceiling_compare.json"), HERE.parent / "data-repo" / "ceiling_compare.json") if q.exists()), Path("ceiling_compare.json"))
    entries = json.load(open(path, encoding="utf-8"))
    cfg = fwconfig.load()
    print(f"{len(entries)} Modelllaeufe, {sum(len(e['steps']) for e in entries)} Vergleichsschritte ({entries[0]['run']} .. {entries[-1]['run']})" if entries else "keine Daten")
    for col in ("med", "min"):
        print(f"\n== Spalte {col} der 9 Kernpunkte ==")
        for (lo, hi), k in summarize(entries, cfg, col).items():
            md = "-" if k["median_diff_ft"] is None else f"{k['median_diff_ft']:+d} ft"
            print(f"+{lo:>2}..{hi - 1:>2} h  n={k['n']:>4}  Median(CEILING-CLC)={md:>9}  gleiche Klasse {k['gleiche_klasse']:.0%}  "
                  f"keine Wolke gleich {k['keine_wolke_gleich']:.0%}  CEILING schlechter als Schwelle: gelb {k['ceiling_schlechter_gelb']} / gruen {k['ceiling_schlechter_gruen']}  "
                  f"besser: gelb {k['ceiling_besser_gelb']} / gruen {k['ceiling_besser_gruen']}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
