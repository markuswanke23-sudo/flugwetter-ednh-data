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
from fwutil import BERLIN, floor_hour, iso

LEVEL_NAMES = ["gruen", "gelb", "rot", "nacht"]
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
        tot += sum(m for v, m in self.atoms if v >= x)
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
def wind_probs(cfg, w, g, dirdeg, ens=None, obs=None, ens_zaehlt=True):
    """-> (p_gruen, p_nicht_rot, stufe, seitenwind, boeen, info) fuer den Wind, None ohne Modellwind.

    Basis = Modell (ICON-D2/EU) und Beobachtung (METAR: gilt, wenn mindestens die Haelfte der Meldungen darueber liegt).
    Grenzen je Kriterium (Seitenwind inkl. Boeen, Boeen gesamt, Boeenspanne): bis *_gut_kt gut, bis *_kt eingeschraenkt,
    darueber nicht fliegbar; verglichen wird auf ganze Knoten wie angezeigt, es zaehlt der schlechteste Wert.

    Ensemble ens = [(wind, boe, richtung)] je Lauf, nur Seitenwind und Boeen (die Spanne ist dort systematisch gross):
    p_gelb / p_rot = Anteil der Laeufe ueber der Gut- bzw. Eingeschraenkt-Grenze beim unguenstigsten Kriterium.
    ens_zaehlt (ab morgen): Stufe rot/gelb ab ensemble_anteil_status, Chance = Basis-Chance * (1 - abwertung_faktor * p_rot).
    Sonst (heute) aendert das Ensemble nichts und steht nur als Hinweis ab hinweis_ab_anteil in info["text"]."""
    wc = cfg["platzrunde"]["wind"]
    rwys = [cfg["platz"]["rwy_kurs"]] + ([cfg["platz"]["rwy_kurs2"]] if cfg["platz"].get("rwy_kurs2") is not None else [])

    def lvl(w_, g_, d_):
        g_ = max(g_ if g_ is not None else w_, w_)
        d_ = d_ if isinstance(d_, (int, float)) else rwys[0] + 90                   # "VRB": als voller Seitenwind rechnen
        xw = g_ * min(abs(math.sin(math.radians(d_ - r))) for r in rwys)            # zwei Pisten: die guenstigere
        werte = {"seitenwind": round(xw), "boeen": round(g_), "spanne": round(g_ - w_)}
        red = any(v > wc[f"{k}_kt"] for k, v in werte.items())
        yel = any(v > wc[f"{k}_gut_kt"] for k, v in werte.items())
        return 2 if red else 1 if yel else 0, xw, g_, werte

    if w is None:
        return None
    l0, xw, g_, werte_modell = lvl(w, g, dirdeg)
    # Beobachtung: Grenze gilt als ueberschritten, wenn mindestens die Haelfte der aktuellen Meldungen darueber liegt
    meld = sorted(lvl(o["wspd"], o.get("wgst"), o.get("wdir"))[0] for o in obs or [] if isinstance(o.get("wspd"), (int, float)))
    basis = max(l0, meld[len(meld) // 2] if meld else 0)
    laeufe = [lvl(*m)[3] for m in ens or [] if m[0] is not None]
    p_gelb = p_rot = None
    ens_stufe, text = 0, None
    if len(laeufe) >= 10:
        def anteil(suffix):
            return max(sum(1 for v in laeufe if v[k] > wc[k + suffix]) for k in ("seitenwind", "boeen")) / len(laeufe)
        p_gelb, p_rot = anteil("_gut_kt"), anteil("_kt")
        if ens_zaehlt:
            ab = wc["ensemble_anteil_status"]
            ens_stufe = 2 if p_rot >= ab else 1 if p_gelb >= ab else 0
        p = p_rot if ens_stufe == 2 else p_gelb
        if p >= wc["hinweis_ab_anteil"]:
            text = f"ECMWF-Läufe: {int(round(100 * p))} % über Grenze"
    stufe = max(basis, ens_stufe)
    abwertung = 1 - wc["abwertung_faktor"] * p_rot if ens_zaehlt and p_rot is not None else 1.0
    pg = (1.0 if stufe == 0 else 0.0) * abwertung
    pn = (1.0 if basis <= 1 else 0.0) * abwertung
    info = {"basis_stufe": basis, "ens_stufe": ens_stufe, "zaehlt": ens_zaehlt, "p_gelb": p_gelb, "p_rot": p_rot,
            "pn_basis": 1.0 if basis <= 1 else 0.0, "spanne": werte_modell["spanne"], "text": text}
    return pg, pn, stufe, round(xw), round(g_), info


# ------------------------------------------------------------------ Stundenbewertung
def _sicherheit(p_claim, lead, cfg, belegt_ok):
    st = cfg["stufen"]
    if p_claim >= st["p_belegt_min"] and lead <= 1 and belegt_ok:
        return "belegt"
    if p_claim >= 0.65:
        return "wahrscheinlich"
    return "unklar"


def rate_hour(cfg, h):
    """h: {'t', 'lead', 'base': Dist|None, 'vis': Dist|None, 'wind': (pg,png,lvl,xw,g)|None, 'pp', 'night',
           'konflikt': [str], 'blocker': [str], 'belegt_ok': bool, 'quelle_base', 'quelle_vis'} -> Bewertung"""
    g, y = cfg["platzrunde"]["gruen"], cfg["platzrunde"]["gelb"]
    st = cfg["stufen"]
    lead = h["lead"]
    gruende, notes = [], []
    base, vis, wind = h.get("base"), h.get("vis"), h.get("wind")
    pbg = base.p_ge(g["basis_agl_ft"]) if base else None
    pbn = base.p_ge(y["basis_agl_ft"]) if base else None
    pvg = vis.p_ge(g["sicht_km"]) if vis else None
    pvn = vis.p_ge(y["sicht_km"]) if vis else None
    pwg, pwn = (wind[0], wind[1]) if wind else (None, None)

    def prod(*xs):
        r = 1.0
        for x in xs:
            if x is not None:
                r *= x
        return r

    # Chance (Ausgabe): mit Ensemble-Abwertung. Status: Wind zaehlt nur ueber seine Stufe (siehe wind_probs).
    p_green = prod(pbg, pvg, pwg)
    p_nr = prod(pbn, pvn, pwn)
    stufe_wind = wind[2] if wind else None
    info = wind[5] if wind and len(wind) > 5 else None
    s_green = prod(pbg, pvg, None if stufe_wind is None else float(stufe_wind == 0))
    s_nr = prod(pbn, pvn, None if stufe_wind is None else float(stufe_wind <= 1))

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

    qb = base.quantile(0.25) if base else None
    qv = vis.quantile(0.25) if vis else None
    bk = base_klasse(qb, cfg) if base else None
    vk = vis_klasse(qv, cfg) if vis else None
    comp("basis", pbg, pbn, "", f"Basis eher {bk} ft AGL (p ≥ {int(g['basis_agl_ft'])} ft: {int(round(100 * (pbg or 0)))} %)",
         f"Basis eher {bk} ft AGL (p ≥ {int(y['basis_agl_ft'])} ft: {int(round(100 * (pbn or 0)))} %)")
    comp("sicht", pvg, pvn, "", f"Sicht eher {vk} km (p ≥ {g['sicht_km']:g} km: {int(round(100 * (pvg or 0)))} %)",
         f"Sicht eher {vk} km (p ≥ {y['sicht_km']:g} km: {int(round(100 * (pvn or 0)))} %)")
    basis_wind = info["basis_stufe"] if info else stufe_wind
    if basis_wind:                                         # Modell/Beobachtung ueber der Grenze
        kopf = "Wind/Böen über Minimum" if basis_wind == 2 else "Wind/Böen grenzwertig"
        dazu = f", Böenspanne {info['spanne']} kt" if info and info["spanne"] > cfg["platzrunde"]["wind"]["spanne_gut_kt"] else ""
        gruende.append({"art": "wind", "stufe": basis_wind, "text": f"{kopf} (Seitenwind {wind[3]} kt, Böen {wind[4]} kt{dazu})"})
    if info and info["ens_stufe"]:                          # ab morgen: das Ensemble hebt die Stufe an
        gruende.append({"art": "wind", "stufe": info["ens_stufe"], "text": info["text"]})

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
        pp = h.get("pp")
        if pp is not None and pp >= cfg["platzrunde"]["niederschlag_gelb_pct"]:
            gruende.append({"art": "regen", "stufe": 1, "text": f"Niederschlag {int(pp)} %"})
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

    if night != "dunkel" and info and info["zaehlt"] and info["text"] and not info["ens_stufe"] and level < 3:
        gruende.append({"art": "wind", "stufe": 0, "text": info["text"]})      # Anteil unter der Schwelle: nur nennen

    if level == 2:                                         # rot (egal aus welcher Quelle): angezeigte Chance gedeckelt
        deckel = cfg["anzeige"]["chance_deckel_rot"] / 100.0
        p_green, p_nr = min(p_green, deckel), min(p_nr, deckel)

    out = {
        "t": iso(h["t"]), "lead_h": lead, "level": level, "level_name": LEVEL_NAMES[level],
        "sicherheit": sich, "nacht": night,
        "p_gruen": None if night in ("dunkel", "tag_ausserhalb", "nachtflugverbot") else pround(p_green, lead, cfg),
        "p_nicht_rot": None if night in ("dunkel", "tag_ausserhalb", "nachtflugverbot") else pround(p_nr, lead, cfg),
        "basis_klasse": bk, "sicht_klasse": vk,
        # Einzelgroessen mit Wahrscheinlichkeit (gleiche Rundung wie p_gruen: ab +3 h in 10-%-Schritten)
        "p_basis_ok": None if pbg is None or night == "dunkel" else pround(pbg, lead, cfg),
        "p_sicht_ok": None if pvg is None or night == "dunkel" else pround(pvg, lead, cfg),
        "p_wind_ok": None if pwg is None or night == "dunkel" else pround(pwg, lead, cfg),
        "grund": gruende, "quelle_basis": h.get("quelle_base"), "quelle_sicht": h.get("quelle_vis"),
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
        out["chance_basis"] = round(prod(pbn, pvn, info["pn_basis"]), 2)
        if info["text"]:
            out["ens_text"] = info["text"]
    if h.get("pp") is not None:
        out["niederschlag_pct"] = int(h["pp"])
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
        bg = max(gr, key=lambda b: (len(b), -b[0]["lead_h"])) if gr else None
        be = max(ge, key=lambda b: (len(b), -b[0]["lead_h"])) if ge else None
        # Wahrscheinlichkeit, ueberhaupt >= 1 gruene bzw. nicht-rote Stunde zu bekommen (komonoton: max)
        p_any = max((h["p_gruen"] or 0) for h in hs) if hs else 0.0
        p_any_y = max((h["p_nicht_rot"] or 0) for h in hs) if hs else 0.0
        res.append({
            "datum": d, "stunden_tag": len(hs),
            "gruen": _fmt_block(bg, "p_gruen", cfg) if bg else None,
            "gelb_oder_besser": _fmt_block(be, "p_nicht_rot", cfg) if be else None,
            "p_irgendwann_gruen": round(round(p_any / 0.1) * 0.1, 1),
            "p_irgendwann_gelb": round(round(p_any_y / 0.1) * 0.1, 1),
            "n_gruen": sum(1 for h in hs if h["level"] == 0), "n_gelb": sum(1 for h in hs if h["level"] == 1), "n_rot": sum(1 for h in hs if h["level"] == 2),
        })
    return res


def day_level(w, min_green_h=2):
    """Tagesstufe aus dem Fenster: gruen = zusammenhaengendes gruenes Fenster >= min_green_h, gelb = irgendein nicht-rotes Fenster"""
    if w["gruen"] and w["gruen"]["stunden"] >= min_green_h:
        return 0
    if w["gruen"] or w["gelb_oder_besser"]:
        return 1
    return 2
