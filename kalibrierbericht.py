"""Trefferquote der Vorhersage (nur Bericht, nicht in der Anzeige). Woechentlich als kalibrierung/kalibrierung-<Datum>.md.

Vorhersage  forecast_log.json: p_gruen und p_nicht_rot je Stunde.
            heute     = gleicher Kalendertag wie die Ausgabe, Vorlauf 1-12 h (Vorlauf 0 kennt das METAR schon und zaehlt nicht)
            folgetage = Vortag oder frueher (nur hier zaehlt das ECMWF-Ensemble)
Wahrheit    am Platz  = Webcam oder METAR des Platzes
            Nachbarn  = METAR der Umgebung. Teils zirkulaer: dieselben Meldungen begrenzen die Vorhersage bis +12 h.
            Bewertet wird mit den Schwellen der Bewertung (Sicht, Basis, Wind). Niederschlag und Gewitter fehlen in der Wahrheit (PoP hat eine eigene Tabelle).
Eine Trefferquote steht erst da, wenn der Bereich verifikation.min_stunden_je_bucket verschiedene Stunden hat.
"""
import json
import os
import re
from datetime import date, timedelta
from zoneinfo import ZoneInfo

import metarlib as ml
import niederschlag_wahr
import rating
from fwutil import parse_iso

REF_FELDER = ("t", "vis_km", "basis_ft", "wdir", "wspd_kt", "boe_kt", "quelle")
BUCKETS = ("0-20", "20-40", "40-60", "60-80", "80-100")
FAKTOREN = (0.0, 0.25, 0.5, 0.75, 1.0)
BERLIN = ZoneInfo("Europe/Berlin")
ORDNER = "kalibrierung"
HORIZONTE = (("heute", "Heute (Vorlauf 1-12 h)"), ("folgetage", "Folgetage (Vorhersage vom Vortag oder früher)"))
STUFEN = (("nicht_rot", "p_nicht_rot", "Chance mind. eingeschränkt"), ("gruen", "p_gruen", "Chance fliegbar"))
ORTE = (("platz", "Wahrheit am Platz (Webcam, METAR am Platz)"), ("nachbarn", "Wahrheit Nachbar-METAR (teils zirkulär)"))


def stunde(t):
    """naechste volle Stunde (UTC) als Schluessel: METAR um :50 gehoert zur folgenden Stunde"""
    return int((parse_iso(t).timestamp() + 1800) // 3600)


def stufe(ref, cfg):
    """0 fliegbar, 1 eingeschraenkt, 2 nicht fliegbar nach den Schwellen der Bewertung; None ohne Sicht und Basis."""
    vis, base = ref.get("vis_km"), ref.get("basis_ft")
    if vis is None and base is None:
        return None
    s = ml.level_of(vis, base, cfg)
    if ref.get("wdir") not in (None, "VRB"):
        return max(s, rating.wind_probs(cfg, ref.get("wspd_kt"), ref.get("boe_kt"), ref.get("wdir"))[2])
    if ref.get("wspd_kt") is not None:                       # Richtung unbekannt: nur Boeengrenzen pruefbar
        w, boe = cfg["platzrunde"]["wind"], max(ref.get("boe_kt") or 0, ref["wspd_kt"])
        return max(s, 2 if boe > w["boeen_kt"] else 1 if boe > w.get("boeen_gut_kt", w["boeen_kt"]) else 0)
    return s


def fliegbar(ref, cfg):
    """True, wenn mindestens eingeschraenkt fliegbar; None, wenn unbekannt."""
    s = stufe(ref, cfg)
    return None if s is None else s < 2


def wahrheit(flog, verif, cfg):
    """{Stunde: {"nicht_rot": bool, "gruen": bool|None, "herkunft": 'log'|'ersatz'|'webcam', "ort": 'platz'|'nachbarn'}}
    'ersatz': nur Sicht/Basis aus verification.json; 'webcam': offen oder zu, ohne Gruen/Gelb."""
    platz = cfg["platz"].get("icao")
    out = {}

    def setze(k, s, herkunft, ort):
        out[k] = {"nicht_rot": s < 2, "gruen": s == 0, "herkunft": herkunft, "ort": ort}

    for T, s in ((verif or {}).get("stunden") or {}).items():
        obs, wahr = s.get("obs"), s.get("wahr")
        if obs:
            st = stufe({"vis_km": obs.get("vis"), "basis_ft": obs.get("base")}, cfg)
            if st is not None:
                setze(stunde(T), st, "ersatz", "nachbarn")
        if wahr in ("offen", "zu"):
            out[stunde(T)] = {"nicht_rot": wahr == "offen", "gruen": False if wahr == "zu" else None, "herkunft": "webcam", "ort": "platz"}
    for e in flog:
        ref = e.get("ref")
        if not ref or not ref.get("t"):
            continue
        k = stunde(ref["t"])
        st = stufe(ref, cfg)
        if st is not None and (out.get(k) or {}).get("herkunft") != "webcam":
            setze(k, st, "log", "platz" if platz in (ref.get("quelle") or []) else "nachbarn")
    return out


def faktoren(paare):
    """Brier-Score je moeglichem abwertung_faktor ueber die Stunden mit p_rot > 0. paare = [(Basis-Chance, p_rot, fliegbar)]"""
    p = [x for x in paare if x[1] > 0]
    return {"n": len(p), "brier": {f: (sum((b * (1 - f * r) - (1.0 if ok else 0.0)) ** 2 for b, r, ok in p) / len(p) if p else None) for f in FAKTOREN}}


def tabelle(paare, min_stunden):
    """paare = [(Chance, eingetroffen, Stunde)] -> je Chance-Bereich Anzahl, Stunden, Mittel und (bei genug Stunden) Trefferquote"""
    zeilen = []
    for i, name in enumerate(BUCKETS):
        b = [x for x in paare if min(int(x[0] * 5 + 1e-9), 4) == i]
        st = len({x[2] for x in b})
        zeilen.append({"bucket": name, "n": len(b), "stunden": st, "chance_mittel": sum(x[0] for x in b) / len(b) if b else None,
                       "treffer": sum(1 for x in b if x[1]) / len(b) if b and st >= min_stunden else None})
    brier = sum((p - (1.0 if ok else 0.0)) ** 2 for p, ok, _ in paare) / len(paare) if paare else None
    return {"n": len(paare), "stunden": len({x[2] for x in paare}), "zeilen": zeilen, "brier": brier}


REGEN_BUCKETS = ((0, 20), (21, 40), (41, 60), (61, 80), (81, 100))


def regen_auswerten(flog, min_stunden):
    """Niederschlagswahrscheinlichkeit (niederschlag_pct im Log, Vorlauf ab 1 h) gegen das METAR-Wetter der Referenzplaetze."""
    wahr = {stunde(r["t"]): r["n_regen"] / r["n_wx"] for r in (e.get("ref") for e in flog) if r and r.get("t") and r.get("n_wx")}
    paare = []
    for e in flog:
        for h in e["hours"]:
            k = stunde(h["t"])
            if h.get("niederschlag_pct") is None or k not in wahr or (parse_iso(h["t"]) - parse_iso(e["issued"])).total_seconds() < 1800:
                continue
            paare.append((h["niederschlag_pct"], wahr[k], k))
    zeilen = []
    for a, b in REGEN_BUCKETS:
        teil = [x for x in paare if a <= x[0] <= b]
        st = len({x[2] for x in teil})
        zeilen.append({"bucket": f"{a}-{b}", "n": len(teil), "stunden": st, "pop_mittel": sum(x[0] for x in teil) / len(teil) if teil else None,
                       "gemeldet": 100 * sum(x[1] for x in teil) / len(teil) if teil and st >= min_stunden else None})
    return {"n": len(paare), "stunden": len({x[2] for x in paare}), "zeilen": zeilen}


def pop_gegen_menge(flog, beob, min_stunden):
    """PoP im Log (Vorlauf ab 1 h) gegen gefallenen Niederschlag je Quelle. Die Vorhersage einer Stunde nimmt den hoeheren Wert von
    Stundenanfang und -ende, deshalb zaehlt die groessere Menge der Stunde davor und danach."""
    out = {}
    for quelle in ("station", "radar"):
        mengen = {stunde(t): mm for t, mm in (beob or {}).get(quelle, {}).items()}
        paare = []
        for e in flog:
            for h in e["hours"]:
                k = stunde(h["t"])
                werte = [mengen[x] for x in (k, k + 1) if x in mengen]
                if h.get("niederschlag_pct") is None or len(werte) < 2 or (parse_iso(h["t"]) - parse_iso(e["issued"])).total_seconds() < 1800:
                    continue
                paare.append((h["niederschlag_pct"], max(werte), k))
        zeilen = []
        for a, b in REGEN_BUCKETS:
            teil = [x for x in paare if a <= x[0] <= b]
            st = len({x[2] for x in teil})
            genug = bool(teil) and st >= min_stunden
            zeilen.append({"bucket": f"{a}-{b}", "n": len(teil), "stunden": st, "pop_mittel": sum(x[0] for x in teil) / len(teil) if teil else None,
                           "ab01": 100 * sum(x[1] >= 0.1 for x in teil) / len(teil) if genug else None,
                           "ab03": 100 * sum(x[1] >= 0.3 for x in teil) / len(teil) if genug else None})
        out[quelle] = {"n": len(paare), "stunden": len({x[2] for x in paare}), "zeilen": zeilen}
    return out


def auswerten(flog, verif, cfg, beob=None):
    w = wahrheit(flog, verif, cfg)
    min_stunden = cfg.get("verifikation", {}).get("min_stunden_je_bucket", 20)
    paare = {(h, s, o): [] for h, _ in HORIZONTE for s, _, _ in STUFEN for o, _ in ORTE}
    ensemble, ens_stunden = [], set()                 # (Basis-Chance, p_rot, fliegbar): nur Folgetage, nur dort zaehlt es
    stunden, herkunft = set(), {}
    for e in flog:
        ausgabe = parse_iso(e["issued"])
        for h in e["hours"]:
            if h.get("p_nicht_rot") is None or h.get("level") == 3:
                continue
            lead = round((parse_iso(h["t"]) - ausgabe).total_seconds() / 3600)
            k = stunde(h["t"])
            if lead < 1 or k not in w:
                continue
            morgen = parse_iso(h["t"]).astimezone(BERLIN).date() > ausgabe.astimezone(BERLIN).date()
            if not morgen and lead > 12:
                continue
            wk = w[k]
            if morgen and h.get("ens_p_rot") is not None and h.get("chance_basis") is not None:
                ensemble.append((h["chance_basis"], h["ens_p_rot"], wk["nicht_rot"]))
                if h["ens_p_rot"] > 0:
                    ens_stunden.add(k)
            for s, feld, _ in STUFEN:
                if h.get(feld) is not None and wk[s] is not None:
                    paare[("folgetage" if morgen else "heute", s, wk["ort"])].append((h[feld], wk[s], k))
            if k not in stunden:
                stunden.add(k)
                herkunft[wk["herkunft"]] = herkunft.get(wk["herkunft"], 0) + 1
    mit_ref = [e["ref"] for e in flog if e.get("ref")]
    fehlt = [f for f in REF_FELDER if not any(f in r for r in mit_ref)]   # Feld vorhanden, Wert darf fehlen (keine Boeen)
    return {"stunden": len(stunden), "herkunft": herkunft, "min_stunden": min_stunden, "regen": regen_auswerten(flog, min_stunden),
            "menge": pop_gegen_menge(flog, beob, min_stunden), "stationsname": (beob or {}).get("stationsname", "DWD"),
            "tabellen": {k: tabelle(v, min_stunden) for k, v in paare.items()},
            "ensemble": {**faktoren(ensemble), "stunden": len(ens_stunden)},
            "eintraege": len(flog), "eintraege_mit_ref": len(mit_ref), "fehlende_felder": fehlt,
            "zeitraum": (min(e["issued"] for e in flog)[:10], max(e["issued"] for e in flog)[:10]) if flog else None}


def bericht(r):
    """Markdown"""
    pz = lambda x: "-" if x is None else f"{x * 100:.0f} %"
    h = r["herkunft"]
    z = [f"Ausgaben im Log: {r['eintraege']}" + (f" ({r['zeitraum'][0]} bis {r['zeitraum'][1]})" if r["zeitraum"] else "")
         + f", davon {r['eintraege_mit_ref']} mit Referenzbeobachtung.",
         f"Geprüfte Stunden: {r['stunden']} (Referenz: {h.get('log', 0)} voll, {h.get('ersatz', 0)} nur Sicht/Basis, {h.get('webcam', 0)} Webcam).",
         f"Trefferquote erst ab {r['min_stunden']} verschiedenen Stunden je Bereich; darunter „zu wenig“.",
         "Niederschlag und Gewitter sind in der Wahrheit der Trefferquote nicht enthalten (eigene Tabelle unten)."]
    if r["fehlende_felder"]:
        z.append("Im Log fehlen (noch) diese Referenzfelder: " + ", ".join("ref." + f for f in r["fehlende_felder"]) + ".")
    belegt = False
    for hk, htitel in HORIZONTE:
        z += ["", f"## {htitel}"]
        for ok, otitel in ORTE:
            z += ["", f"### {otitel}"]
            if not any(r["tabellen"][(hk, s, ok)]["n"] for s, _, _ in STUFEN):
                z += ["", "Keine Daten."]
                continue
            for s, _, stitel in STUFEN:
                t = r["tabellen"][(hk, s, ok)]
                if not t["n"]:
                    continue
                z += ["", f"**{stitel}** – {t['n']} Vorhersagen zu {t['stunden']} Stunden, Brier-Score "
                      + ("-" if t["brier"] is None else f"{t['brier']:.3f}") + " (0 = perfekt, 0,25 = Münzwurf)", "",
                      "| Chance | Vorhersagen | Stunden | Chance im Mittel | eingetroffen |", "|---|---|---|---|---|"]
                for x in t["zeilen"]:
                    if x["treffer"] is not None:
                        belegt = True
                    quote = pz(x["treffer"]) if x["treffer"] is not None else "zu wenig" if x["n"] else "-"
                    z.append(f"| {x['bucket']} % | {x['n']} | {x['stunden']} | {pz(x['chance_mittel'])} | {quote} |")
    ns = r["regen"]
    z += ["", "## Niederschlag: Wahrscheinlichkeit gegen METAR-Wetter der Referenzplätze", "", f"{ns['n']} Vorhersagen zu {ns['stunden']} Stunden."]
    if ns["n"]:
        z += ["", "| PoP | Vorhersagen | Stunden | PoP im Mittel | Plätze mit Niederschlag |", "|---|---|---|---|---|"]
        for x in ns["zeilen"]:
            quote = f"{x['gemeldet']:.0f} %" if x["gemeldet"] is not None else "zu wenig" if x["n"] else "-"
            z.append(f"| {x['bucket']} % | {x['n']} | {x['stunden']} | " + ("-" if x["pop_mittel"] is None else f"{x['pop_mittel']:.0f} %") + f" | {quote} |")
    for quelle, titel in (("station", f"DWD-Station {r['stationsname']}"), ("radar", "Radar RADOLAN RW am Platz")):
        m = r["menge"][quelle]
        z += ["", f"## Niederschlag: Wahrscheinlichkeit gegen {titel}", "",
              f"{m['n']} Vorhersagen zu {m['stunden']} Stunden. Ereignis: Menge in der Stunde davor oder danach."]
        if m["n"]:
            z += ["", "| PoP | Vorhersagen | Stunden | PoP im Mittel | ab 0,1 mm/h | ab 0,3 mm/h |", "|---|---|---|---|---|---|"]
            for x in m["zeilen"]:
                q = lambda v: f"{v:.0f} %" if v is not None else "zu wenig" if x["n"] else "-"
                z.append(f"| {x['bucket']} % | {x['n']} | {x['stunden']} | " + ("-" if x["pop_mittel"] is None else f"{x['pop_mittel']:.0f} %")
                         + f" | {q(x['ab01'])} | {q(x['ab03'])} |")
        else:
            z += ["", "Noch nicht belegt: keine Daten."]
    z += ["", "Quelle Niederschlag: Deutscher Wetterdienst, CC BY 4.0."]
    e = r["ensemble"]
    z += ["", "## Ensemble-Mitglieder (Folgetage, Stunden mit Mitgliedern über der Rotgrenze)", "",
          f"{e['n']} Vorhersagen zu {e['stunden']} Stunden."]
    if e["stunden"] >= r["min_stunden"]:
        z.append("Brier-Score je `abwertung_faktor` (kleiner ist besser): " + " · ".join(f"{f:g}: {b:.3f}" for f, b in e["brier"].items()))
    else:
        z.append("Zu wenig für einen Vergleich der Abwertungsfaktoren.")
    z += ["", "**Stand: " + ("einzelne Bereiche haben genug Stunden, insgesamt noch nicht belegt." if belegt else "noch nicht belegt.") + "**"]
    return "\n".join(z)


def lade(ordner, name, default):
    try:
        with open(os.path.join(ordner, name), encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def faellig(ordner, heute, tage=7):
    """True, wenn es keinen Bericht gibt, der juenger als tage ist."""
    try:
        namen = os.listdir(os.path.join(ordner, ORDNER))
    except FileNotFoundError:
        return True
    daten = [date.fromisoformat(m.group(1)) for m in (re.fullmatch(r"kalibrierung-(\d{4}-\d{2}-\d{2})\.md", n) for n in namen) if m]
    return not daten or heute - max(daten) >= timedelta(days=tage)


def schreiben(ordner, cfg, heute):
    """-> Pfad des Berichts oder None ohne Log."""
    flog = lade(ordner, "forecast_log.json", [])
    if not flog:
        return None
    os.makedirs(os.path.join(ordner, ORDNER), exist_ok=True)
    pfad = os.path.join(ordner, ORDNER, f"kalibrierung-{heute.isoformat()}.md")
    r = auswerten(flog, lade(ordner, "verification.json", {}), cfg, niederschlag_wahr.lade(ordner))
    text = f"# Trefferquote der Vorhersage, Stand {heute.strftime('%d.%m.%Y')}\n\n" + bericht(r) + "\n"
    with open(pfad, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    return pfad
