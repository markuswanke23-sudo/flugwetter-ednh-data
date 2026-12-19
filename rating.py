"""Zentrale Bewertungslogik (Ampel) fuer die Platzrunde in EDNH.

Eine einzige Stelle fuer Webapp, Home Assistant und NAS: Die Pipeline schreibt das Ergebnis ins JSON,
alle Oberflaechen zeigen es nur noch an.

Grundsaetze
 * Falsches Gruen ist schlimmer als falsches Rot: Gruen nur bei hoher Wahrscheinlichkeit UND ohne Widerspruch.
 * Jede Aussage hat eine Sicherheitsstufe (belegt / wahrscheinlich / unklar) und eine Begruendung.
 * Keine Scheingenauigkeit: Klassen und Wahrscheinlichkeiten, ab +3 h gerundet.
"""
import math
from datetime import timedelta

from fwconfig import NONE_FT
from fwutil import BERLIN, floor_hour, iso, parse_iso

LEVEL_NAMES = ["gruen", "gelb", "rot", "nacht", "unbekannt"]
LEVEL_TEXT = ["fliegbar", "eingeschränkt fliegbar", "nicht fliegbar", "Nacht"]


# ------------------------------------------------------------------ Verteilung
class Dist:
    """Verteilung einer Groesse: Histogramm ueber Klassen (edges) plus Punktmassen (atoms).
    Klassen: [lo, e0), [e0, e1), ..., [e_last, inf). Innerhalb einer Klasse gleichverteilt."""

    def __init__(self, edges, probs, atoms=None, lo=0.0):
        assert len(probs) == len(edges) + 1
        self.edges, self.p, self.atoms, self.lo = list(edges), [float(x) for x in probs], list(atoms or []), lo

    @classmethod
    def from_samples(cls, samples, edges, lo=0.0):
        vals = [s for s in samples if s is not None]
        if not vals:
            return None
        p = [0.0] * (len(edges) + 1)
        for v in vals:
            i = sum(1 for e in edges if v >= e)
            p[i] += 1.0 / len(vals)
        return cls(edges, p, lo=lo)

    @classmethod
    def point(cls, value, edges, lo=0.0):
        return cls(edges, [0.0] * (len(edges) + 1), [(value, 1.0)], lo=lo)

    def total(self):
        return sum(self.p) + sum(m for _, m in self.atoms)

    def _bin(self, i):
        a = self.lo if i == 0 else self.edges[i - 1]
        b = self.edges[i] if i < len(self.edges) else None
        return a, b

    def p_ge(self, x):
        tot = 0.0
        for i, pi in enumerate(self.p):
            a, b = self._bin(i)
            if b is None or x <= a:
                frac = 1.0
            elif x >= b:
                frac = 0.0
            else:
                frac = (b - x) / (b - a)
            tot += pi * frac
        atome = 0.0
        for v, m in self.atoms:                 # einfache Summe statt sum(): gleiche Rundung wie im Browser (regeln.js)
            if v >= x:
                atome += m
        tot += atome
        return min(1.0, max(0.0, tot))

    def cap(self, c):
        """Beobachtungs-Deckel: Wert = min(Wert, c). Masse oberhalb c wird zur Punktmasse bei c."""
        if c is None:
            return self
        if c >= self.edges[-1]:
            return self
        p, removed = [], 0.0
        for i, pi in enumerate(self.p):
            a, b = self._bin(i)
            if b is None:
                removed += pi
                p.append(0.0)
            elif a >= c:
                removed += pi
                p.append(0.0)
            elif b > c:
                keep = pi * (c - a) / (b - a)
                removed += pi - keep
                p.append(keep)
            else:
                p.append(pi)
        atoms = []
        for v, m in self.atoms:
            if v > c:
                removed += m
            else:
                atoms.append((v, m))
        if removed > 1e-12:
            atoms.append((c, removed))
        return Dist(self.edges, p, atoms, self.lo)

    def shift(self, delta):
        """Verteilung um delta verschieben (nicht unter 0). Die offene oberste Klasse ("keine Wolke" / freie Sicht) zaehlt beim Absenken
        als Punktmasse an der obersten Grenze, beim Anheben bleibt sie, wo sie ist."""
        if not delta:
            return self
        kappe = self.edges[-1]
        stuecke, atoms = [], []
        for i, pi in enumerate(self.p):
            if not pi:
                continue
            a, b = self._bin(i)
            if b is None:
                stuecke.append((a, None, pi)) if delta > 0 else atoms.append((max(0.0, kappe + delta), pi))
            else:
                stuecke.append((a + delta, b + delta, pi))
        for v, m in self.atoms:
            atoms.append((v if delta > 0 and v >= kappe else max(0.0, min(v, kappe) + delta), m))
        p = [0.0] * (len(self.edges) + 1)
        for a, b, m in stuecke:
            if b is None:
                p[-1] += m
                continue
            breite = b - a
            if a < 0:                                           # unter Null gibt es nicht
                atoms.append((0.0, m * min(1.0, -a / breite)))
            for j in range(len(p)):
                lo, hi = self._bin(j)
                anteil = max(0.0, min(b, b if hi is None else hi) - max(a, lo, 0.0))
                p[j] += m * anteil / breite
        return Dist(self.edges, p, atoms, self.lo)

    def mix(self, other, w):
        """w * self + (1 - w) * other (gleiche edges)"""
        p = [w * a + (1 - w) * b for a, b in zip(self.p, other.p)]
        atoms = [(v, m * w) for v, m in self.atoms] + [(v, m * (1 - w)) for v, m in other.atoms]
        return Dist(self.edges, p, atoms, self.lo)

    def quantile(self, q):
        """Wert, unterhalb dem Anteil q der Masse liegt (q klein = konservativ)."""
        items = []
        for i, pi in enumerate(self.p):
            a, b = self._bin(i)
            items.append((a, b if b is not None else a, pi))
        items += [(v, v, m) for v, m in self.atoms]
        items.sort(key=lambda x: (x[0], x[1]))
        acc = 0.0
        for a, b, m in items:
            if acc + m >= q and m > 0:
                return a + (b - a) * ((q - acc) / m if m else 0)
            acc += m
        return items[-1][1] if items else None


def pround(p, lead, cfg):
    """Wahrscheinlichkeit runden: ab runde_p_ab_lead_h auf 10-%-Schritte, sonst 5 %"""
    st = cfg["stufen"]
    step = st["runde_p_schritt"] if lead >= st["runde_p_ab_lead_h"] else 0.05
    return round(round(p / step) * step, 2)


def class_label(value, edges, fmt):
    i = sum(1 for e in edges if value >= e)
    lab = []
    for k in range(len(edges) + 1):
        if k == 0:
            lab.append(f"<{fmt(edges[0])}")
        elif k == len(edges):
            lab.append(f">{fmt(edges[-1])}")
        else:
            lab.append(f"{fmt(edges[k - 1])}–{fmt(edges[k])}")
    return lab[i]


def base_klasse(ft, cfg):
    if ft is None:
        return None
    if ft >= NONE_FT:
        return f">{int(cfg['klassen']['basis_ft'][-1])}"
    return class_label(ft, cfg["klassen"]["basis_ft"], lambda x: f"{int(x)}")


def vis_klasse(km, cfg):
    if km is None:
        return None
    e = cfg["klassen"]["sicht_anzeige_km"]
    return class_label(km, e, lambda x: f"{x:g}")


# ------------------------------------------------------------------ Wind
def runways(cfg):
    return [r for r in (cfg["platz"].get("rwy_kurs"), cfg["platz"].get("rwy_kurs2")) if r is not None]


def _wind_stufe(cfg, w, g, d):
    """-> (stufe, seitenwind, boeen, werte) eines Winds. Ohne Piste (Streckenmitte) zaehlt kein Seitenwind."""
    wc, rwys = cfg["platzrunde"]["wind"], runways(cfg)
    g = max(g if g is not None else w, w)
    xw = 0.0
    if rwys:
        d = d if isinstance(d, (int, float)) else rwys[0] + 90                      # "VRB": als voller Seitenwind rechnen
        xw = g * min(abs(math.sin(math.radians(d - r))) for r in rwys)              # zwei Pisten: die guenstigere
    werte = {"seitenwind": round(xw), "boeen": round(g), "spanne": round(g - w)}
    red = any(v > wc[f"{k}_kt"] for k, v in werte.items())
    yel = any(v > wc[f"{k}_gut_kt"] for k, v in werte.items())
    return 2 if red else 1 if yel else 0, xw, g, werte


def ens_stat(cfg, ens):
    """Ensemble-Laeufe [(wind, boe, richtung)] -> Haeufigkeiten {"n", "x": [[kt Seitenwind, Anzahl]], "g": [[kt Boeen, Anzahl]]}.
    Damit laesst sich der Anteil ueber jeder Grenze auch im Browser (eigene Minima) exakt nachrechnen."""
    if isinstance(ens, dict) or ens is None:
        return ens
    laeufe = [_wind_stufe(cfg, *m)[3] for m in ens if m[0] is not None]
    if not laeufe:
        return None
    def hist(k):
        h = {}
        for v in laeufe:
            h[v[k]] = h.get(v[k], 0) + 1
        return [[kt, h[kt]] for kt in sorted(h)]
    return {"n": len(laeufe), "x": hist("seitenwind"), "g": hist("boeen")}


def wind_probs(cfg, w, g, dirdeg, ens=None, obs=None, ens_zaehlt=True):
    """-> (p_gruen, p_nicht_rot, stufe, seitenwind, boeen, info) fuer den Wind, None ohne Modellwind.

    Basis = Modell (ICON-D2/EU) und Beobachtung (METAR: gilt, wenn mindestens die Haelfte der Meldungen darueber liegt).
    Grenzen je Kriterium (Seitenwind inkl. Boeen, Boeen gesamt, Boeenspanne): bis *_gut_kt gut, bis *_kt eingeschraenkt,
    darueber nicht fliegbar; verglichen wird auf ganze Knoten wie angezeigt, es zaehlt der schlechteste Wert.

    Ensemble ens = [(wind, boe, richtung)] je Lauf oder ens_stat(), nur Seitenwind und Boeen (die Spanne ist dort systematisch gross):
    p_gelb / p_rot = Anteil der Laeufe ueber der Gut- bzw. Eingeschraenkt-Grenze beim unguenstigsten Kriterium.
    ens_zaehlt (ab morgen): Stufe rot/gelb ab ensemble_anteil_status, Chance = Basis-Chance * (1 - abwertung_faktor * p_rot).
    Sonst (heute) aendert das Ensemble nichts und steht nur als Hinweis ab hinweis_ab_anteil in info["text"]."""
    wc = cfg["platzrunde"]["wind"]
    if w is None:
        return None
    l0, xw, g_, werte_modell = _wind_stufe(cfg, w, g, dirdeg)
    # Beobachtung: Grenze gilt als ueberschritten, wenn mindestens die Haelfte der aktuellen Meldungen darueber liegt
    meld = sorted(_wind_stufe(cfg, o["wspd"], o.get("wgst"), o.get("wdir"))[0] for o in obs or [] if isinstance(o.get("wspd"), (int, float)))
    basis = max(l0, meld[len(meld) // 2] if meld else 0)
    st = ens_stat(cfg, ens)
    p_gelb = p_rot = None
    ens_stufe, text = 0, None
    if st and st["n"] >= 10:
        def anteil(suffix):
            return max(sum(n for kt, n in st[h] if kt > wc[k + suffix]) for k, h in (("seitenwind", "x"), ("boeen", "g"))) / st["n"]
        p_gelb, p_rot = anteil("_gut_kt"), anteil("_kt")
        if ens_zaehlt:
            ab = wc["ensemble_anteil_status"]
            ens_stufe = 2 if p_rot >= ab else 1 if p_gelb >= ab else 0
        rot = ens_stufe == 2 or (not ens_stufe and p_rot >= wc["hinweis_ab_anteil"])       # welche Grenze gemeint ist
        p = p_rot if rot else p_gelb
        if p >= wc["hinweis_ab_anteil"]:
            text = f"{int(round(100 * p))} % der Ensemble-Mitglieder über der {'Rot' if rot else 'Gelb'}grenze (Seitenwind/Böen)"
    stufe = max(basis, ens_stufe)
    abwertung = 1 - wc["abwertung_faktor"] * p_rot if ens_zaehlt and p_rot is not None else 1.0
    pg = (1.0 - p_gelb if ens_zaehlt and p_gelb is not None else 1.0) if basis == 0 else 0.0
    pn = (1.0 if basis <= 1 else 0.0) * abwertung
    info = {"basis_stufe": basis, "ens_stufe": ens_stufe, "zaehlt": ens_zaehlt, "p_gelb": p_gelb, "p_rot": p_rot,
            "pn_basis": 1.0 if basis <= 1 else 0.0, "spanne": werte_modell["spanne"], "text": text}
    return pg, pn, stufe, round(xw), round(g_), info


# ------------------------------------------------------------------ Niederschlag und Gewitter
GEFRIEREND = ("gefrierender Niesel", "gefrierender Regen")
SCHNEE = ("Schneefall", "Schneeregen")


def niederschlag_art(cfg, wc, temp, mm, schnee_cm):
    """Art des Niederschlags aus Wettercode, sonst (bei Temperatur bis art_temp_bis_c) aus dem Schneefall des Modells; None = Regen."""
    n = cfg["platzrunde"]["niederschlag"]
    if wc in n["gefrierend_wettercodes"]:
        return GEFRIEREND[0] if wc < 60 else GEFRIEREND[1]
    if wc in n["schneeregen_wettercodes"]:
        return "Schneeregen"
    if wc in n["schnee_wettercodes"]:
        return "Schneefall"
    if temp is not None and temp <= n["art_temp_bis_c"] and mm and schnee_cm:
        return "Schneefall" if schnee_cm / 0.7 >= 0.8 * mm else "Schneeregen"      # 0,7 cm Schnee = 1 mm Wasser (Open-Meteo)
    return None


def niederschlag(cfg, r, schlecht=False):
    """Modellgroessen einer Stunde -> (stufe 0/1/2, [Begruendungen der hoechsten Stufe]). schlecht: Basis oder Sicht sind in dieser
    Stunde schon eingeschraenkt oder schlechter (dann ist eine hohe Niederschlagswahrscheinlichkeit allein rot).
    r = {"pp": Wahrscheinlichkeit %, "mm": Menge mm/h (Wasser), "wc": Wettercode (WMO), "cape": J/kg, "ts": METAR-Wettergruppe mit TS/FZ,
         "art": Niederschlagsart (niederschlag_art), None = Regen}.
    Fehlende Werte bleiben unbewertet."""
    n = cfg["platzrunde"]["niederschlag"]
    pp, mm, wc, cape, ts = (r or {}).get("pp"), (r or {}).get("mm"), (r or {}).get("wc"), (r or {}).get("cape"), (r or {}).get("ts")
    art = (r or {}).get("art")
    name = art[0].upper() + art[1:] if art else "Niederschlag"
    g = []
    if ts:
        g.append((2, "gewitter", f"Gewitter/gefrierender Niederschlag (METAR {ts})"))
    if wc is not None and n["gewitter_wettercode_ab"] <= wc <= n["gewitter_wettercode_bis"]:
        g.append((2, "gewitter", f"Gewitter in der Vorhersage (Wettercode {int(wc)})"))
    elif cape is not None and pp is not None and cape >= n["gewitter_cape_ab_jkg"] and pp >= n["gewitter_cape_ab_pct"]:
        g.append((2, "gewitter", f"Gewittergefahr (CAPE {int(round(cape))} J/kg, Niederschlag {int(round(pp))} %)"))
    schnee_rot = art in SCHNEE and mm is not None and mm >= n["schnee_rot_ab_mm_h"]
    if art in GEFRIEREND:
        g.append((2, "gefrierend", name))
    elif art in SCHNEE:
        g.append((2, "schnee", f"{name} {mm:.1f} mm/h".replace(".", ",")) if schnee_rot else (1, "schnee", name))
    if mm is not None and mm >= n["rot_ab_mm_h"] and not schnee_rot:
        g.append((2, "regen", f"{name} {mm:.1f} mm/h".replace(".", ",")))
    trocken = (mm is None or mm < n.get("trocken_unter_mm_h", 0.2)) and art not in SCHNEE and art not in GEFRIEREND
    gut_grenze = n.get("gut_bis_pct_trocken", n["gut_bis_pct"]) if trocken else n["gut_bis_pct"]
    if pp is not None and pp > gut_grenze:
        mit = schlecht or art in SCHNEE or art in GEFRIEREND or (mm is not None and mm >= n["niederschlag_rot_mit_pop_mm_h"])
        g.append((2 if pp > n["eingeschraenkt_bis_pct"] and mit else 1, "regen", f"{name} {int(round(pp))} %"))
    stufe = max((x[0] for x in g), default=0)
    return stufe, [{"art": a, "stufe": s, "text": t} for s, a, t in g if s == stufe]


def nebel_code(cfg, r):
    """Wettercode der Vorhersage, wenn er Nebel bedeutet (45, 48), sonst None."""
    n = cfg["platzrunde"].get("nebel")
    wc = (r or {}).get("wc")
    return int(wc) if n and wc is not None and int(wc) in n["wettercodes"] else None


# ------------------------------------------------------------------ Eingaben einer Stunde (auch fuer den Browser)
def _pack_dist(d):
    if d is None:
        return None
    out = {"p": [round(x, 6) for x in d.p]}
    if d.atoms:
        out["a"] = [[round(v, 4), round(m, 6)] for v, m in d.atoms]
    return out


def _unpack_dist(x, edges):
    return None if x is None else Dist(edges, x["p"], [tuple(a) for a in x.get("a", [])])


def eingaben(cfg, h):
    """Alles, was die Stufe einer Stunde bestimmt, als JSON. Pipeline und Browser (public/regeln.js) rechnen aus genau diesen Werten."""
    w = h.get("wind_in")
    wind = None
    if w and w.get("w") is not None:
        wind = {"m": [w["w"], w.get("g"), w.get("d")], "z": bool(w.get("zaehlt", True))}
        if w.get("obs"):
            wind["o"] = [[o.get("wspd"), o.get("wgst"), o.get("wdir")] for o in w["obs"] if isinstance(o.get("wspd"), (int, float))]
        ens = ens_stat(cfg, w.get("ens"))
        if ens:
            wind["e"] = ens
    nds = h.get("nds") or ({"pp": h["pp"]} if h.get("pp") is not None else {})
    e = {"l": h["lead"], "n": h["night"], "b": _pack_dist(h.get("base")), "v": _pack_dist(h.get("vis")), "w": wind,
         "r": {k: v for k, v in nds.items() if v is not None}}
    for key, name in (("konflikt", "k"), ("blocker", "s")):
        if h.get(key):
            e[name] = list(h[key])
    if h.get("nebel") is not None:
        e["f"] = h["nebel"]
        if h.get("nebel_text"):
            e["ft"] = h["nebel_text"]
    if h.get("belegt_ok"):
        e["ok"] = True
    for key, name in (("daten_fehlen", "x"), ("rot_vorher", "xr")):
        if h.get(key):
            e[name] = True
    if h.get("os") is not None:
        e["os"] = h["os"]
    for key in ("og", "kr"):
        if h.get(key):
            e[key] = True
    return e


def niederschlag_gruen_faktor(r, stufe_nds):
    """Stetiger Faktor auf p_gruen bei Niederschlag: 1 bei Gruen, 0 bei Rot/Schnee, bei Orange (Regen-PoP) stetig 1 - PoP."""
    if stufe_nds == 0:
        return 1.0
    if stufe_nds >= 2 or (r or {}).get("art") in SCHNEE:
        return 0.0
    pp = (r or {}).get("pp")
    return max(0.0, 1.0 - pp / 100.0) if pp is not None else 0.0


def niederschlag_faktor(cfg, r, gruende):
    """Faktor auf die Chance "mindestens eingeschraenkt": 0 bei den harten Regeln (Menge ab rot_ab_mm_h, Gewitter/gefrierend), sonst
    ab der Gut-Grenze der Niederschlagswahrscheinlichkeit stetig 1 - pop_abzug_faktor * PoP (keine Sprunggrenze)."""
    n = cfg["platzrunde"]["niederschlag"]
    pp, mm, art = (r or {}).get("pp"), (r or {}).get("mm"), (r or {}).get("art")
    hart = any(g["art"] in ("gewitter", "gefrierend") or (g["art"] == "schnee" and g["stufe"] == 2) for g in gruende)
    if hart or (mm is not None and mm >= n["rot_ab_mm_h"]):
        return 0.0
    trocken = (mm is None or mm < n.get("trocken_unter_mm_h", 0.2)) and art not in SCHNEE and art not in GEFRIEREND
    gut_grenze = n.get("gut_bis_pct_trocken", n["gut_bis_pct"]) if trocken else n["gut_bis_pct"]
    return 1.0 - n["pop_abzug_faktor"] * pp / 100.0 if pp is not None and pp > gut_grenze else 1.0


# ------------------------------------------------------------------ Zeitversatz der Vorhersage
def zeitversatz(cfg, stunden):
    """Ab dem Folgetag kann eine schlechte Phase frueher oder spaeter kommen: Stunden neben einer schlechteren Stufe bekommen einen
    gewichteten Randabzug auf die Chancen (p' = p - g * max(0, p - p_nachbar), der groesste zaehlt). Stufen bleiben unveraendert.
    Haben Stunde und Nachbar beide einen Niederschlagsabzug (dieselbe Front), zaehlt bei p_nicht_rot der groessere der beiden Abzuege,
    nicht beide nacheinander.
    stunden: Ausgaben von rate_hour, nach Zeit; Tage zaehlen ab der ersten Stunde. Gespiegelt in regeln.js."""
    z = cfg["stufen"].get("zeitversatz")
    if not z or not stunden:
        return stunden
    tag = lambda s: parse_iso(s).astimezone(BERLIN).date()
    erster = tag(stunden[0]["t"])
    roh = {parse_iso(h["t"]): (h["level"], h.get("p_gruen"), h.get("p_nicht_rot"), h.get("oe"), h.get("nds_f", 1) < 1) for h in stunden}
    for h in stunden:
        d = (tag(h["t"]) - erster).days
        if d < z["ab_tag"] or h["level"] >= 3:
            continue
        weite = z["stunden_weit"] if d >= z["weit_ab_tag"] else z["stunden"]
        t = parse_iso(h["t"])
        nachbarn = [(k, roh[t + timedelta(hours=s * k)]) for k in range(1, weite + 1) for s in (-1, 1) if t + timedelta(hours=s * k) in roh]

        def neu(stufe, wert, pos, oe):
            if wert is None:
                return wert
            abzug = 0.0
            for k, n in nachbarn:
                werte = (n[3] if oe and n[3] else n[:3])
                if stufe < werte[0] < 3 and werte[pos] is not None:
                    f = h.get("nds_f", 1)
                    basis = min(1.0, wert / f) if pos == 2 and 0 < f < 1 and n[4] else wert      # ohne eigenen Niederschlagsabzug
                    ziel = basis - z["gewicht"][k - 1] * max(0.0, basis - werte[pos])
                    abzug = max(abzug, wert - ziel)
            return round(wert - abzug, 2) if abzug else wert

        h["p_gruen"] = neu(h["level"], h.get("p_gruen"), 1, False)
        h["p_nicht_rot"] = neu(h["level"], h.get("p_nicht_rot"), 2, False)
        if h.get("oe"):
            h["oe"] = [h["oe"][0], neu(h["oe"][0], h["oe"][1], 1, True), neu(h["oe"][0], h["oe"][2], 2, True)]
    return stunden


# ------------------------------------------------------------------ Stundenbewertung
ART_RANG = {a: i for i, a in enumerate(("nacht", "gewitter", "gefrierend", "schnee", "basis", "sicht", "wind", "regen", "ens", "konflikt", "quelle", "daten", "unsicher"))}


def _sicherheit(p_claim, lead, cfg, belegt_ok):
    st = cfg["stufen"]
    if p_claim >= st["p_belegt_min"] and lead <= 1 and belegt_ok:
        return "belegt"
    if p_claim >= st.get("p_wahrscheinlich_min", 0.65):
        return "wahrscheinlich"
    return "unklar"


def rate_hour(cfg, h):
    """h: {'t', 'lead', 'base': Dist|None, 'vis': Dist|None, 'wind_in': {w,g,d,obs,ens,zaehlt}, 'nds': {pp,mm,wc,cape,ts}, 'night',
           'konflikt': [str], 'blocker': [str], 'belegt_ok': bool, 'os': Beobachtungsstufe, 'og': lokal belegt, 'kr': angehoben,
           'quelle_base', 'quelle_vis'} -> Bewertung. Die Ausgabe traegt unter 'e' die Eingaben (siehe eingaben())."""
    e = eingaben(cfg, h)
    fertig = h.get("wind") if "wind_in" not in h else None          # Tests: fertiges wind_probs()-Ergebnis
    out = bewerten(cfg, e, fertig)
    out = {"t": iso(h["t"]), **out, "quelle_basis": h.get("quelle_base"), "quelle_sicht": h.get("quelle_vis")}
    wind = e.get("w")
    if wind and wind.get("z") and wind.get("e") and out["level"] < 3:        # nicht bei Nacht oder unbekannt
        # fuer den Tendenzpfeil: dieselbe Stunde ohne Ensemble (sonst wechselt die Stufe allein durch den Tageswechsel)
        o = bewerten(cfg, {**e, "w": {**wind, "z": False}})
        if (o["level"], o["p_gruen"], o["p_nicht_rot"]) != (out["level"], out["p_gruen"], out["p_nicht_rot"]):
            out["oe"] = [o["level"], o["p_gruen"], o["p_nicht_rot"]]
    if out["level"] != 3:
        out["e"] = e
    return out


def p_ueber(dist, grenze, abschlag):
    """p_ge mit Abschlag fuer die Werte direkt ueber der Grenze: sie liegen nah am Minimum, "sicher" sind sie nicht. Betroffen ist der
    Teil der Klasse, in der die Grenze liegt, oberhalb der Grenze (liegt die Grenze auf einem Klassenrand: die ganze Klasse darueber)."""
    p = dist.p_ge(grenze)
    for i, pi in enumerate(dist.p):
        a, b = dist._bin(i)
        if b is not None and a <= grenze < b:
            p -= abschlag * pi * (b - grenze) / (b - a)
    return max(0.0, p)


def gemeinsam(cfg, *xs):
    """Chance, dass alle Kriterien zugleich erfuellt sind. Sie haengen zusammen, deshalb ist das reine Produkt zu streng: es wird um
    korrelation_rho * korrelation_anteil zum schwaechsten Kriterium gezogen. None = unbewertet. Gespiegelt in regeln.js."""
    r, kleinstes = 1.0, None
    for x in xs:
        if x is not None:
            r *= x
            kleinstes = x if kleinstes is None else min(kleinstes, x)
    k = cfg["stufen"].get("korrelation_rho", 0.0) * cfg["stufen"].get("korrelation_anteil", 0.0)
    return r if kleinstes is None else r + k * (kleinstes - r)


def bewerten(cfg, e, wind_fertig=None):
    """Eine Stunde aus ihren Eingaben bewerten (1:1 gespiegelt in flugwetter-app/public/regeln.js; Paritaetstest tests/paritaet.test.mjs)."""
    kl = cfg["klassen"]
    base, vis = _unpack_dist(e.get("b"), kl["basis_ft"]), _unpack_dist(e.get("v"), kl["sicht_km"])
    w = e.get("w")
    wind = wind_fertig
    if w:
        wind = wind_probs(cfg, *w["m"], w.get("e"), obs=[{"wspd": o[0], "wgst": o[1], "wdir": o[2]} for o in w.get("o", [])], ens_zaehlt=w["z"])
    h = {"lead": e["l"], "night": e["n"], "konflikt": e.get("k") or [], "blocker": e.get("s") or [], "belegt_ok": e.get("ok", False)}
    g, y = cfg["platzrunde"]["gruen"], cfg["platzrunde"]["gelb"]
    st = cfg["stufen"]
    lead = h["lead"]
    gruende, notes = [], []
    ab = kl.get("grenz_abschlag", 0.0)
    pbg = p_ueber(base, g["basis_agl_ft"], ab) if base else None
    pbn = p_ueber(base, y["basis_agl_ft"], ab) if base else None
    pvg = p_ueber(vis, g["sicht_km"], ab) if vis else None
    pvn = p_ueber(vis, y["sicht_km"], ab) if vis else None
    pwg, pwn = (wind[0], wind[1]) if wind else (None, None)

    # Chance (Ausgabe): mit Ensemble-Abwertung. Status: Wind zaehlt nur ueber seine Stufe (siehe wind_probs).
    stufe_wind = wind[2] if wind else None
    info = wind[5] if wind and len(wind) > 5 else None
    code = nebel_code(cfg, e.get("r"))
    nebel = e["f"] if "f" in e else 2 if code is not None else 0      # Klasse aus dem Punktescore, sonst allein der Wettercode
    schlecht = nebel == 2 or any(p is not None and p < st["p_nicht_rot_min"] for p in (pbg, pvg))
    stufe_nds, gruende_nds = niederschlag(cfg, e.get("r"), schlecht)
    f_nds = niederschlag_faktor(cfg, e.get("r"), gruende_nds)
    f_nds_g = niederschlag_gruen_faktor(e.get("r"), stufe_nds)
    p_green = gemeinsam(cfg, pbg, pvg, pwg, f_nds_g)
    p_nr = gemeinsam(cfg, pbn, pvn, pwn, f_nds)
    hart = cfg["platzrunde"]["niederschlag"]["p_nicht_rot_max_hart"] if stufe_nds == 2 else None
    if hart is not None:                                   # harte Rotregel: Zahl und Farbe passen zusammen
        p_nr = min(p_nr, hart)
    if nebel == 2:                                         # hohes Nebelrisiko: Sicht unter jedem Minimum, Rest-Unsicherheit bleibt
        p_green, p_nr = 0.0, min(p_nr, cfg["platzrunde"]["nebel"]["p_nicht_rot_max"])
    elif nebel == 1:
        p_green *= 0.5
    s_green = gemeinsam(cfg, pbg, pvg, None if stufe_wind is None else float(stufe_wind == 0), float(stufe_nds == 0))
    s_nr = gemeinsam(cfg, pbn, pvn, None if stufe_wind is None else float(stufe_wind <= 1), float(stufe_nds <= 1))

    if nebel == 2:
        s_green, s_nr = 0.0, 0.0
    elif nebel == 1:
        s_green = 0.0

    night = h["night"]
    unknown = []
    if base is None:
        unknown.append("Basis unbekannt (ICON-D2 nicht geladen oder Schicht fehlt)")
    if vis is None:
        unknown.append("Sicht unbekannt")
    if wind is None:
        unknown.append("Wind unbekannt")

    # Begruendungen je Groesse
    def comp(art, pg_, pn_, txt_g, txt_y, txt_r):
        if pg_ is None:
            return
        if pg_ >= st["p_gruen_min"]:
            return
        if pn_ < st["p_nicht_rot_min"]:
            gruende.append({"art": art, "stufe": 2, "text": txt_r})
        else:
            gruende.append({"art": art, "stufe": 1, "text": txt_y})

    qb = base.quantile(0.35) if base else None
    qv = vis.quantile(0.35) if vis else None
    bk = base_klasse(qb, cfg) if base else None
    vk = vis_klasse(qv, cfg) if vis else None
    comp("basis", pbg, pbn, "", f"Basis eher {bk} ft AGL (p ≥ {int(g['basis_agl_ft'])} ft: {int(round(100 * (pbg or 0)))} %)",
         f"Basis eher {bk} ft AGL (p ≥ {int(y['basis_agl_ft'])} ft: {int(round(100 * (pbn or 0)))} %)")
    comp("sicht", pvg, pvn, "", f"Sicht eher {vk} km (p ≥ {g['sicht_km']:g} km: {int(round(100 * (pvg or 0)))} %)",
         f"Sicht eher {vk} km (p ≥ {y['sicht_km']:g} km: {int(round(100 * (pvn or 0)))} %)")
    basis_wind = info["basis_stufe"] if info else stufe_wind
    if basis_wind:                                         # Modell/Beobachtung ueber der Grenze
        kopf = "Wind/Böen über Grenze" if basis_wind == 2 else "Wind/Böen grenzwertig"
        dazu = f", Böenspanne {info['spanne']} kt" if info and info["spanne"] > cfg["platzrunde"]["wind"]["spanne_gut_kt"] else ""
        gruende.append({"art": "wind", "stufe": basis_wind, "text": f"{kopf} (Seitenwind {wind[3]} kt, Böen {wind[4]} kt{dazu})"})
    if info and info["ens_stufe"]:                          # ab morgen: das Ensemble hebt die Stufe an
        gruende.append({"art": "ens", "stufe": info["ens_stufe"], "text": info["text"]})

    # Stufe
    if night in ("dunkel", "tag_ausserhalb", "nachtflugverbot"):
        level = 3
        ntxt = "außerhalb BCMT–ECET (Nacht)" if night == "dunkel" else "Tag (NVFR erst ab ECET)" if night == "tag_ausserhalb" else "EDJA Nachtflugverbot (ab 23:00 Uhr)"
        gruende = [{"art": "nacht", "stufe": 3, "text": ntxt}]
    else:
        if s_green >= st["p_gruen_min"] and not h.get("konflikt") and not h.get("blocker") and not unknown:
            level = 0
        elif s_nr >= st["p_nicht_rot_min"]:
            level = 1
        else:
            level = 2
        for u in unknown:
            gruende.append({"art": "daten", "stufe": 1, "text": u})
        for b in h.get("blocker") or []:
            gruende.append({"art": "quelle", "stufe": 1, "text": b})
        for k in h.get("konflikt") or []:
            gruende.append({"art": "konflikt", "stufe": 1, "text": k})
        if night == "teil":
            gruende.append({"art": "nacht", "stufe": 1, "text": "Teilstunde (Dämmerung: BCMT/ECET innerhalb der Stunde)"})
        gruende.extend(gruende_nds)
        if nebel:
            merkmale = e.get("ft") or (f"Wettercode {code}" if code is not None else "")
            gruende.append({"art": "sicht", "stufe": nebel, "text": ("Nebelrisiko hoch" if nebel == 2 else "Nebelrisiko erhöht") + (f" ({merkmale})" if merkmale else "")})
        if level == 0 and gruende:
            level = 1
        elif level == 0 and night == "teil":
            level = 1
        if level >= 1 and not gruende:
            gruende.append({"art": "unsicher", "stufe": 1, "text": f"Wahrscheinlichkeit für „fliegbar“ nur {int(round(100 * s_green))} %"})
        if level == 2 and not any(x["stufe"] == 2 for x in gruende):
            gruende.append({"art": "unsicher", "stufe": 2, "text": f"Wahrscheinlichkeit für „nicht rot“ nur {int(round(100 * s_nr))} %"})

    # Sicherheit
    if level == 3:
        sich = "belegt"
        p_claim = 1.0
    else:
        # Bei Gelb zaehlt die Sicherheit fuer "mindestens eingeschraenkt" (p_nr),
        # damit eine Chance auf Gruen (besser als Gelb) die Sicherheit nicht auf "unklar" drueckt.
        p_claim = s_green if level == 0 else (1 - s_nr) if level == 2 else s_nr
        sich = _sicherheit(p_claim, lead, cfg, h.get("belegt_ok", False))
        if h.get("konflikt") or h.get("blocker") or unknown:
            sich = "unklar"
        if level == 0 and sich == "unklar":
            level = 1
            gruende.append({"art": "unsicher", "stufe": 1, "text": "Sicherheit unklar"})
        # abgewertete Chance (Ensemble ab morgen) kann nur die Sicherheit auf "Tendenz" setzen, nicht die Stufe aendern
        if level < 2 and _sicherheit(p_green if level == 0 else p_nr, lead, cfg, h.get("belegt_ok", False)) == "unklar":
            sich = "unklar"

    if level != 3 and sich == "belegt":
        if (e.get("os") is not None and level != e["os"] and not e.get("og")) or (level == 0 and lead <= 1 and e.get("kr")):
            sich = "wahrscheinlich"

    fehlt = bool(e.get("x")) and level != 3                # Wind oder Niederschlag fehlen: nie besser als zuvor, Rot bleibt
    if fehlt:
        level = 2 if level == 2 or e.get("xr") else 4
        sich = "unklar"
        gruende = [x for x in gruende if x["art"] != "unsicher"]
        gruende.append({"art": "daten", "stufe": 2 if level == 2 else 1, "text": "Wind oder Niederschlag fehlen (Open-Meteo)"})

    if level == 2:                                         # rot (egal aus welcher Quelle): angezeigte Chance gedeckelt
        deckel = cfg["anzeige"]["chance_deckel_rot"] / 100.0
        p_green, p_nr = min(p_green, deckel), min(p_nr, deckel)

    gruende.sort(key=lambda x: (-x["stufe"], ART_RANG.get(x["art"], 99)))     # das begrenzende Kriterium zuerst

    out = {
        "lead_h": lead, "level": level, "level_name": LEVEL_NAMES[level],
        "sicherheit": sich, "nacht": night,
        "p_gruen": None if level >= 3 else pround(p_green, lead, cfg),
        "p_nicht_rot": None if level >= 3 else pround(p_nr, lead, cfg),
        "basis_klasse": bk, "sicht_klasse": vk,
        # Einzelgroessen mit Wahrscheinlichkeit (gleiche Rundung wie p_gruen: ab +3 h in 10-%-Schritten)
        "p_basis_ok": None if pbg is None or night == "dunkel" else pround(pbg, lead, cfg),
        "p_sicht_ok": None if pvg is None or night == "dunkel" else pround(pvg, lead, cfg),
        "p_wind_ok": None if pwg is None or night == "dunkel" else pround(pwg, lead, cfg),
        "grund": gruende,
    }
    if lead < st["runde_p_ab_lead_h"]:
        if qb is not None:
            out["basis_ft"] = None if qb >= cfg["klassen"].get("basis_genau_bis_ft", 3000) else int(round(qb / (500.0 if qb >= 3000 else 100.0)) * (500 if qb >= 3000 else 100))
        if qv is not None:
            out["sicht_km"] = round(qv * 2) / 2
    if wind:
        out["xw_kt"], out["boeen_kt"] = wind[3], wind[4]
    if info and info["p_gelb"] is not None and level < 3:
        # fuer die Anzeige (Tooltip) und das Kalibrierungs-Log
        out["ens_p_gelb"], out["ens_p_rot"] = round(info["p_gelb"], 2), round(info["p_rot"], 2)
        out["chance_basis"] = round(gemeinsam(cfg, pbn, pvn, info["pn_basis"]), 2)
        if info["text"]:
            out["ens_text"] = info["text"]
    r = e.get("r") or {}
    if r.get("pp") is not None:
        out["niederschlag_pct"] = int(round(r["pp"]))
    if r.get("mm"):
        out["niederschlag_mm"] = round(r["mm"], 1)
    if hart is not None and out["p_nicht_rot"] is not None:
        out["p_nicht_rot"] = min(out["p_nicht_rot"], hart)     # auch nach dem Runden
        out["max_nr"] = hart                                   # gilt auch nach dem Mischen mit der Klimatologie (Karte)
    if f_nds < 1:
        out["nds_f"] = round(f_nds, 3)                     # Niederschlagsfaktor in p_nicht_rot (Zeitversatz, Fensterchance)
    return out


# ------------------------------------------------------------------ Fenster
_RANK = {"belegt": 2, "wahrscheinlich": 1, "unklar": 0}


def _blocks(hours, ok):
    """zusammenhaengende Bloecke aufeinanderfolgender Stunden mit ok(h)"""
    blocks, cur = [], []
    for h in hours:
        if ok(h) and (not cur or h["_t"] - cur[-1]["_t"] == timedelta(hours=1)):
            cur.append(h)
        else:
            if cur:
                blocks.append(cur)
            cur = [h] if ok(h) else []
    if cur:
        blocks.append(cur)
    return blocks


def window_p(ps, method="mittel"):
    """Wahrscheinlichkeit fuer ein Flugfenster: Mittelwert der Stunden (mittel), geo_min_produkt oder Produkt."""
    if not ps:
        return 0.0
    if method == "mittel":
        return sum(ps) / len(ps)
    mn, pr = min(ps), math.prod(ps)
    return math.sqrt(mn * pr) if method == "geo_min_produkt" else pr


def _fmt_block(b, key, cfg):
    ps = [x[key] if x[key] is not None else 0.0 for x in b]
    p = window_p(ps, cfg["fenster"]["p_methode"])
    s = min(b, key=lambda x: _RANK[x["sicherheit"]])["sicherheit"]
    return {"von": iso(b[0]["_t"]), "bis": iso(b[-1]["_t"] + timedelta(hours=1)), "stunden": len(b), "p": round(round(p / 0.05) * 0.05, 2), "sicherheit": s}


def compute_windows(hours, now, cfg, active_states=("tag",)):
    """Fenster je lokalem Tag. hours = Liste von rate_hour()-Ergebnissen (mit '_t' = datetime UTC).
    Nur volle aktive Stunden (Standard: 'tag' zwischen BCMT und ECET; NVFR: 'nvfr'); vergangene Stunden zaehlen nicht."""
    days = {}
    for h in hours:
        d = h["_t"].astimezone(BERLIN).date().isoformat()
        days.setdefault(d, []).append(h)
    res = []
    for d in sorted(days)[: cfg["fenster"]["max_tage"]]:
        hs = sorted([h for h in days[d] if h["nacht"] in active_states and h["_t"] + timedelta(hours=1) > now], key=lambda x: x["_t"])
        gr = _blocks(hs, lambda h: h["level"] == 0)
        ge = _blocks(hs, lambda h: h["level"] <= 1)
        deckel = cfg["fenster"].get("laenge_deckel_h", 3)          # ueber 3 Std. zaehlt die Laenge nicht mehr, dann die Chance

        def rang(b, key):
            return (min(len(b), deckel) * sum(h[key] or 0 for h in b) / len(b), -b[0]["lead_h"])

        bg = max(gr, key=lambda b: rang(b, "p_gruen")) if gr else None
        be = max(ge, key=lambda b: rang(b, "p_nicht_rot")) if ge else None
        # Wahrscheinlichkeit, ueberhaupt >= 1 gruene bzw. nicht-rote Stunde zu bekommen (komonoton: max)
        p_any = max((h["p_gruen"] or 0) for h in hs) if hs else 0.0
        p_any_y = max((h["p_nicht_rot"] or 0) for h in hs) if hs else 0.0
        # Stunden ohne Wind/Niederschlag: der Tag ist dann hoechstens eingeschraenkt; "offen" = sie koennten noch ein Fenster tragen
        unbekannt = sum(1 for h in hs if h["level"] == 4)
        min_h = cfg["fenster"].get("mindestlaenge_h", 2)
        offen = bool(unbekannt) and any(len(b) >= min_h for b in _blocks(hs, lambda h: h["level"] in (0, 1, 4)))
        res.append({
            "datum": d, "stunden_tag": len(hs), "n_unbekannt": unbekannt, "offen": offen,
            "gruen": _fmt_block(bg, "p_gruen", cfg) if bg else None,
            "gelb_oder_besser": _fmt_block(be, "p_nicht_rot", cfg) if be else None,
            "p_irgendwann_gruen": round(round(p_any / 0.1) * 0.1, 1),
            "p_irgendwann_gelb": round(round(p_any_y / 0.1) * 0.1, 1),
            "n_gruen": sum(1 for h in hs if h["level"] == 0), "n_gelb": sum(1 for h in hs if h["level"] == 1), "n_rot": sum(1 for h in hs if h["level"] == 2),
        })
    return res


def day_level(w, min_h=2):
    """Tagesstufe = Stufe des besten Fensters (wie fwutil.bestesFenster): gruener Abschnitt ab min_h Stunden, sonst
    nicht-roter Abschnitt ab min_h, sonst rot (ein kuerzeres Fenster lohnt nicht)."""
    g, y = w["gruen"], w["gelb_oder_besser"]
    if g and g["stunden"] >= min_h and not w.get("n_unbekannt"):
        return 0
    if (g and g["stunden"] >= min_h) or (y and y["stunden"] >= min_h):
        return 1
    return 4 if w.get("offen") else 2
