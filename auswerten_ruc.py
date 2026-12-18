"""Auswertung des Schattenvergleichs ICON-D2-RUC gegen ICON-D2 (ruc_compare.json) und optional gegen Nachbar-METAR (forecast_log.json).

  python pipeline/auswerten_ruc.py [Pfad/zu/ruc_compare.json] [Pfad/zu/forecast_log.json]
  Standard: ./ruc_compare.json, sonst data-repo/ruc_compare.json (analog forecast_log.json).

Liefert drei Kennzahl-Bloecke:
1. RUC vs. ICON-D2 je Vorlaufbereich (+0..5, +6..11, +12..17, +18..27 h) fuer Median und Minimum der 9 Kernpunkte.
2. Run-to-Run-Stabilitaet von RUC: wie oft kippt die Basis-Stufe (rot/gelb/gruen) fuer denselben Zielzeitpunkt zwischen zwei stuendlichen Laeufen?
3. Treffervergleich gegen Nachbar-METAR-Basis (ref.basis_ft aus forecast_log.json) fuer exakt dieselben Zielstunden."""
import json
import sys
from bisect import bisect_right
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import fwconfig  # noqa: E402

NONE_FT = 9999
BUCKETS = ((0, 6), (6, 12), (12, 18), (18, 28))


def klasse(ft, edges):
    return len(edges) + 1 if ft is None else bisect_right(edges, ft) if ft < NONE_FT else len(edges) + 1


def stufe_basis(ft, cfg):
    """Basis-Stufe (rot/gelb/gruen) nach Platzrunden-Schwellen."""
    if ft is None:
        return None
    if ft >= cfg["platzrunde"]["gruen"]["basis_agl_ft"]:
        return "gruen"
    if ft >= cfg["platzrunde"]["gelb"]["basis_agl_ft"]:
        return "gelb"
    return "rot"


def summarize(entries, cfg, col="med"):
    """-> {(von, bis): Kennzahlen} fuer RUC vs. ICON-D2 in der Spalte 'med' oder 'min'."""
    edges = cfg["klassen"]["basis_ft"]
    thr = (cfg["platzrunde"]["gelb"]["basis_agl_ft"], cfg["platzrunde"]["gruen"]["basis_agl_ft"])
    out = {}
    for lo, hi in BUCKETS:
        pairs = [(st[f"d2_{col}"], st[f"ruc_{col}"]) for e in entries for st in e.get("steps", [])
                 if lo <= st["s"] < hi and st.get(f"d2_{col}") is not None and st.get(f"ruc_{col}") is not None]
        if not pairs:
            continue
        both = [(a, b) for a, b in pairs if a < NONE_FT and b < NONE_FT]
        diffs = sorted(b - a for a, b in both)
        k = {"n": len(pairs), "n_beide_wolke": len(both),
             "median_diff_ft": diffs[len(diffs) // 2] if diffs else None,
             "gleiche_klasse": sum(klasse(a, edges) == klasse(b, edges) for a, b in pairs) / len(pairs),
             "keine_wolke_gleich": sum((a >= NONE_FT) == (b >= NONE_FT) for a, b in pairs) / len(pairs)}
        for name, t in zip(("gelb", "gruen"), thr):
            k[f"ruc_schlechter_{name}"] = sum(b < t <= a for a, b in pairs)
            k[f"ruc_besser_{name}"] = sum(a < t <= b for a, b in pairs)
        out[(lo, hi)] = k
    return out


def stability(entries, cfg, col="med"):
    """Run-to-Run-Stabilitaet aufeinanderfolgender RUC-Laeufe fuer denselben Zielzeitpunkt t.
    -> {'n': Vergleiche, 'wechsel': Stufenwechsel, 'wechsel_rate': Anteil, 'sprung_gruen_rot': direkte Wechsel gruen<->rot}."""
    ordered = sorted(entries, key=lambda e: e.get("run", ""))
    n = wechsel = direkt = 0
    for prev, cur in zip(ordered, ordered[1:]):
        pmap = {st["t"]: st.get(f"ruc_{col}") for st in prev.get("steps", []) if st.get("t")}
        for st in cur.get("steps", []):
            t = st.get("t")
            if t not in pmap:
                continue
            s1, s2 = stufe_basis(pmap[t], cfg), stufe_basis(st.get(f"ruc_{col}"), cfg)
            if s1 is None or s2 is None:
                continue
            n += 1
            if s1 != s2:
                wechsel += 1
                if {s1, s2} == {"gruen", "rot"}:
                    direkt += 1
    return {"n": n, "wechsel": wechsel, "wechsel_rate": wechsel / n if n else None, "sprung_gruen_rot": direkt}


def _parse_utc(ts):
    return datetime.strptime(ts[:16] + "Z", "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc)


def obs_by_hour(forecast_log):
    """Extrahiert beobachtete Umgebungs-Basis (ft AGL, aus forecast_log.json -> ref.basis_ft) je voller UTC-Stunde."""
    by_h = {}
    for e in forecast_log or []:
        ref = e.get("ref") or {}
        if not ref.get("t") or ref.get("basis_ft") is None:
            continue
        dt = _parse_utc(ref["t"])
        rounded = (dt + timedelta(minutes=30)).replace(minute=0, second=0, microsecond=0)
        dist = abs((dt - rounded).total_seconds())
        if dist > 35 * 60:
            continue
        key = rounded.strftime("%Y-%m-%dT%H:00Z")
        if key not in by_h or dist < by_h[key][0]:
            by_h[key] = (dist, float(ref["basis_ft"]))
    return {k: v[1] for k, v in by_h.items()}


def compare_with_obs(entries, obs_map, cfg, col="med"):
    """Vergleicht RUC und ICON-D2 gegen beobachtete Umgebungs-Basis je Vorlaufbereich."""
    out = {}
    if not obs_map:
        return out
    for lo, hi in BUCKETS:
        rows = []
        for e in entries:
            for st in e.get("steps", []):
                t = st.get("t")
                if not (lo <= st["s"] < hi) or t not in obs_map:
                    continue
                r, d = st.get(f"ruc_{col}"), st.get(f"d2_{col}")
                if r is None or d is None:
                    continue
                rows.append((obs_map[t], r, d))
        if not rows:
            continue

        def metrics(vals):
            hit = fg = fr = 0
            errs = []
            for ob, mod in vals:
                so, sm = stufe_basis(ob, cfg), stufe_basis(mod, cfg)
                if so == sm:
                    hit += 1
                if sm == "gruen" and so == "rot":
                    fg += 1
                if sm == "rot" and so == "gruen":
                    fr += 1
                if ob < 5000 and mod < NONE_FT:
                    errs.append(abs(min(mod, 5000) - ob))
            return {"treffer": hit / len(vals), "falsch_gruen": fg / len(vals), "falsch_rot": fr / len(vals),
                    "mae_ft": round(sum(errs) / len(errs)) if errs else None, "n_wolke": len(errs)}

        out[(lo, hi)] = {"n": len(rows),
                         "ruc": metrics([(o, r) for o, r, _ in rows]),
                         "d2": metrics([(o, d) for o, _, d in rows])}
    return out


def _find(arg, name):
    if arg:
        return Path(arg)
    return next((q for q in (Path(name), HERE.parent / "data-repo" / name) if q.exists()), Path(name))


def main(argv):
    path = _find(argv[0] if argv else None, "ruc_compare.json")
    entries = json.load(open(path, encoding="utf-8"))
    cfg = fwconfig.load()
    print(f"{len(entries)} RUC-Laeufe, {sum(len(e['steps']) for e in entries)} Schritte ({entries[0]['run']} .. {entries[-1]['run']})" if entries else "keine Daten")
    if not entries:
        return 0
    for col in ("med", "min"):
        print(f"\n== RUC vs. ICON-D2 ({col} der 9 Kernpunkte) ==")
        for (lo, hi), k in summarize(entries, cfg, col).items():
            md = "-" if k["median_diff_ft"] is None else f"{k['median_diff_ft']:+d} ft"
            print(f"+{lo:>2}..{hi - 1:>2} h  n={k['n']:>4}  Median(RUC-D2)={md:>9}  gleiche Klasse {k['gleiche_klasse']:.0%}  "
                  f"RUC schlechter: gelb {k['ruc_schlechter_gelb']} / gruen {k['ruc_schlechter_gruen']}  "
                  f"besser: gelb {k['ruc_besser_gelb']} / gruen {k['ruc_besser_gruen']}")
    st = stability(entries, cfg, "med")
    if st["n"]:
        print(f"\n== Run-to-Run-Stabilitaet RUC (med) ==\n"
              f"n={st['n']}  Stufenwechsel: {st['wechsel']} ({st['wechsel_rate']:.1%})  direkt gruen<->rot: {st['sprung_gruen_rot']}")
    flog_path = _find(argv[1] if len(argv) > 1 else None, "forecast_log.json")
    if flog_path.exists():
        obs = obs_by_hour(json.load(open(flog_path, encoding="utf-8")))
        cmp = compare_with_obs(entries, obs, cfg, "med")
        if cmp:
            print("\n== Treffervergleich gegen Nachbar-METAR (med, gleiche Zielstunden) ==")
            for (lo, hi), m in cmp.items():
                r, d = m["ruc"], m["d2"]
                rmae = "-" if r["mae_ft"] is None else f"{r['mae_ft']} ft"
                dmae = "-" if d["mae_ft"] is None else f"{d['mae_ft']} ft"
                print(f"+{lo:>2}..{hi - 1:>2} h  n={m['n']:>4}  "
                      f"RUC: Treffer {r['treffer']:.0%} / falsch-gruen {r['falsch_gruen']:.1%} / MAE {rmae:>7}  |  "
                      f"D2: Treffer {d['treffer']:.0%} / falsch-gruen {d['falsch_gruen']:.1%} / MAE {dmae:>7}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
