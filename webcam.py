"""Webcam-Auswertung (nur bei Tageslicht). Es werden Merkmale gespeichert, keine Bildarchive (hoechstens wenige Beispielbilder je Tag).

Physik: Der Kontrast eines fernen Ziels faellt mit der Entfernung d wie T = exp(-sigma*d), sigma = 3.912/Sicht (Koschmieder).
Gemessen wird das Verhaeltnis  T = Kantendichte(Fernzone jetzt) / Kantendichte(Fernzone bei Klarluft, gleiche Sonnenhoehe).
Die Klarluft-Referenz baut sich selbst auf: nur Aufnahmen, bei denen alle Nachbarstationen >= 8 km und keine tiefe Basis melden.
Ohne bestaetigte Landmarke (bekannte Entfernung) ist die absolute Sicht NICHT berechenbar -> nur 'relative' Aussage, die nie fuer Gruen zaehlt.
Nachts/Daemmerung: keine Auswertung.
"""
import hashlib
import io
import json
import math
import os
from datetime import timedelta

import numpy as np

import net
from fwutil import iso, parse_iso, sun_elevation

DEFAULT_LANDMARKS = {
    "_hinweis": ("Vom Fluglehrer/Piloten zu bestaetigen: Welche Ziele sind im Fernbereich der Webcam zu sehen und wie weit sind sie (km)? "
                 "Solange 'bestaetigt' false ist, wird aus der Webcam keine absolute Sicht abgeleitet und sie zaehlt nie als Beleg fuer Gruen. "
                 "Koordinaten sind Pixel im 1920x1080-Bild: [x0, y0, x1, y1]."),
    "bild": [1920, 1080],
    "fern": [
        {"name": "Waldrand links (nah)", "roi": [860, 400, 1060, 540], "entfernung_km": 0.635, "bestaetigt": True,
         "quelle": "Angabe Betreiber 2026-12-08: ca. 635 m bis zum linken Rand des Waldes; ROI aus Nachtbild geschaetzt, bitte am Tagbild pruefen"},
        {"name": "Höhenrücken / Strommast rechts (1,6 km)", "roi": [1580, 418, 1900, 438], "entfernung_km": 1.6, "bestaetigt": True,
         "quelle": "Angabe Betreiber 2026-12-19: ca. 1,6 km bis Strommast/Hoehenruecken rechts hinter den Haeusern; ROI am Tagbild 2026-12-19 geprueft"},
        {"name": "Erstes Haus neben Wald (1,0 km)", "roi": [1540, 415, 1880, 465], "entfernung_km": 1.0, "bestaetigt": True,
         "quelle": "Angabe Betreiber 2026-12-18: ca. 1,0 km bis zum ersten Haus rechts neben dem Wald; ROI am Tagbild 2026-12-18 geprueft (ohne Vordergrund)"}
    ],
    "himmel": {"roi": [900, 40, 1920, 380]},
    "maskiert": [{"name": "Hallenwand/Terrasse (nah)", "roi": [0, 0, 900, 1080]}],
}


def load_landmarks(cfg, outdir):
    p = os.path.join(outdir, cfg["webcam"]["landmarken_datei"])
    if not os.path.exists(p):
        with open(p, "w", encoding="utf-8") as f:
            json.dump(DEFAULT_LANDMARKS, f, ensure_ascii=False, indent=1)
        return DEFAULT_LANDMARKS
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return DEFAULT_LANDMARKS


def _crop(arr, roi):
    h, w = arr.shape[:2]
    x0, y0, x1, y1 = roi
    sx, sy = w / 1920.0, h / 1080.0
    return arr[int(y0 * sy): int(y1 * sy), int(x0 * sx): int(x1 * sx)]


def edge_density(gray):
    """mittlerer Gradientbetrag, normiert auf die mittlere Helligkeit (unempfindlich gegen Belichtung)"""
    if gray.size < 100:
        return None
    gx = np.abs(np.diff(gray, axis=1))[:-1, :]
    gy = np.abs(np.diff(gray, axis=0))[:, :-1]
    g = np.hypot(gx, gy)
    return float(g.mean() / (gray.mean() + 10.0))


def features(rgb, lm):
    """rgb: HxWx3 uint8 -> Merkmale. Rein, testbar."""
    arr = rgb.astype(np.float32)
    gray = arr.mean(axis=2)
    out = {"hell": round(float(gray.mean()), 1)}
    sky = _crop(arr, lm["himmel"]["roi"])
    if sky.size:
        r, g, b = sky[..., 0].mean(), sky[..., 1].mean(), sky[..., 2].mean()
        out["himmel_hell"] = round(float((r + g + b) / 3), 1)
        out["himmel_blau"] = round(float(b - r), 1)            # blauer Himmel: deutlich > 0 und hell
        out["himmel_streuung"] = round(float(sky.mean(axis=2).std()), 1)
    for i, z in enumerate(lm.get("fern", [])):
        out[f"kante_{i}"] = edge_density(_crop(gray, z["roi"]))
    return out


def blue_sky(f):
    return bool(f.get("himmel_hell", 0) > 110 and f.get("himmel_blau", 0) > 15 and f.get("himmel_streuung", 99) < 40)


def sun_bin(el):
    return int(max(0, min(60, el)) // 5) * 5


def reference(hist, binkey, idx, p, min_n):
    """p-Perzentil der Kantendichte aus Klarluft-Aufnahmen gleicher Sonnenhoehen-Klasse (Fallback +-5 Grad); (wert, n)."""
    vals = [h.get(f"kante_{idx}") for h in hist if h.get("klarluft") and h.get("bin") == binkey and h.get(f"kante_{idx}") is not None]
    if len(vals) < min_n:
        nachbar = [h.get(f"kante_{idx}") for h in hist if h.get("klarluft") and h.get("bin") is not None
                   and abs(h.get("bin") - binkey) <= 5 and h.get(f"kante_{idx}") is not None]
        if len(nachbar) >= min_n:
            return float(np.percentile(nachbar, p)), len(nachbar)
        return None, len(vals)
    return float(np.percentile(vals, p)), len(vals)


def vis_from_ratio(ratio, d_km):
    """Koschmieder: V = 3.912*d / -ln(T). ratio >= 1 -> keine Daempfung nachweisbar -> Untergrenze V >= 3.9*d/0.1 (>10*d), hier 'mind. d*10'."""
    t = max(1e-3, min(1.0, ratio))
    if t >= 0.9:
        return None, d_km * 10.0     # unbestimmt, aber mindestens deutlich weiter als das Ziel
    return 3.912 * d_km / -math.log(t), None


def klass(v_km):
    for lim, name in ((1, "<1"), (2, "1-2"), (5, "2-5"), (8, "5-8")):
        if v_km < lim:
            return name
    return ">8"


def evaluate(cfg, now, outdir, klarluft, fetch_image=None):
    """-> ctx['webcam']. fetch_image() -> (bytes, last_modified_dt|None); austauschbar fuer Tests."""
    from PIL import Image
    wc = cfg["webcam"]
    el = sun_elevation(now, cfg["platz"]["lat"], cfg["platz"]["lon"])
    base = {"tag": False, "sonne_grad": round(el, 1)}
    if el < wc["tag_sonnenhoehe_grad_min"]:
        return {**base, "hinweis": "keine Webcam-Auswertung (Dunkelheit/Daemmerung)"}
    lm = load_landmarks(cfg, outdir)
    try:
        raw, lastmod = (fetch_image or _fetch)(wc)
    except Exception as e:  # noqa: BLE001
        return {**base, "tag": True, "fehler": repr(e)[:120]}
    img = Image.open(io.BytesIO(raw)).convert("RGB")
    if img.width > 1920:
        img = img.resize((1920, int(img.height * 1920 / img.width)))
    rgb = np.asarray(img)
    age = None if lastmod is None else max(0, int((now - lastmod).total_seconds() / 60))
    f = features(rgb, lm)
    digest = hashlib.sha1(raw).hexdigest()[:12]
    p = os.path.join(outdir, "webcam_features.json")
    try:
        hist = json.load(open(p, encoding="utf-8"))
    except Exception:  # noqa: BLE001
        hist = []
    res = {**base, "tag": True, "alter_min": age, "merkmale": f, "blauer_himmel": blue_sky(f)}
    if f["himmel_hell"] < wc["tag_helligkeit_min"]:
        return {**res, "hinweis": "Bild zu dunkel", "tag": False}
    # Dasselbe Bild in zwei Laeufen kurz hintereinander ist normal (die Kamera liefert nur alle paar Minuten): erst wenn es
    # laenger als max_alter_min unveraendert ist, gilt die Kamera als eingefroren. hist haelt die erste Sichtung.
    doppelt = bool(hist) and hist[-1].get("sha") == digest
    if doppelt and (iso(now - timedelta(minutes=wc.get("max_alter_min", 30))) > hist[-1]["t"]):
        return {**res, "hinweis": "Bild unveraendert seit letzter Aufnahme (Kamera eingefroren?)", "alter_min": 999}
    if age is not None and age > wc.get("max_alter_min", 30):
        return {**res, "hinweis": f"Bild {age} min alt"}
    binkey = sun_bin(el)
    entry = {"t": iso(now), "bin": binkey, "sha": digest, "klarluft": bool(klarluft), **{k: v for k, v in f.items() if k.startswith("kante_")},
             "himmel_blau": f.get("himmel_blau")}
    if not doppelt:
        hist.append(entry)
    cut = iso(now - timedelta(days=wc.get("merkmale_aufbewahren_tage", 21)))
    hist = [h for h in hist if h["t"] >= cut]
    _examples(cfg, now, outdir, img)

    ratios, ok = [], False
    for i, z in enumerate(lm.get("fern", [])):
        ref, n = reference(hist[:-1], binkey, i, wc["ref_perzentil"], wc["ref_min_n"])
        res["ref_n"] = max(n, res.get("ref_n", 0))
        if ref and f.get(f"kante_{i}") is not None:
            ok = True
            ratios.append((f[f"kante_{i}"] / ref, z))
    res["ref_ok"] = ok
    if not ok:
        with open(p, "w", encoding="utf-8") as fh:
            json.dump(hist, fh)
    if ok:
        conf = [(r, z) for r, z in ratios if z.get("bestaetigt") and z.get("entfernung_km")]
        if conf:
            res.update(_claim(conf, wc))
            if res.get("sicht_klasse"):
                entry["sicht_klasse"] = res["sicht_klasse"]          # fuer Verifikation/Lernen (nur absolute Klassen)
        else:
            # ohne bestaetigte Landmarke nur relativ: schlechtes Verhaeltnis = schlecht, gutes Verhaeltnis zaehlt NICHT als Beleg
            ratio = max(r for r, _ in ratios)
            res.update({"verhaeltnis": round(ratio, 2), "absolut": False, "hinweis": "Landmarke nicht bestaetigt: nur relative Aussage"})
            if ratio < 0.3:
                res.update({"sicht_klasse": "<2", "konfidenz": "niedrig"})
    with open(p, "w", encoding="utf-8") as fh:
        json.dump(hist, fh)
    return res


def _claim(conf, wc):
    """Aussage aus bestaetigten Landmarken. Ein NAHES Ziel kann nur schlechte Sicht und eine Untergrenze belegen:
    Ist der Kontrast kaum geschwaecht, ist die Sicht nur 'mindestens zuverlaessig_faktor x Entfernung' (Rauschen verhindert mehr).
    Ergebnis: sicht_klasse (nur wenn belastbar) und/oder sicht_min_km (Untergrenze)."""
    fac = wc.get("zuverlaessig_faktor", 5.0)
    best = None
    for ratio, z in conf:
        d = z["entfernung_km"]
        v_est, vmin = vis_from_ratio(ratio, d)
        v_est = vmin if v_est is None else v_est
        v_rel = fac * d
        limit = v_est >= v_rel
        v_claim = min(v_est, v_rel)
        cand = {"verhaeltnis": round(ratio, 2), "absolut": True, "konfidenz": "mittel", "ziel_km": d, "ziel_name": z.get("name"),
                "sicht_min_km": round(v_claim, 1), "nur_untergrenze": limit, "_rel": v_rel}
        if not limit or v_rel >= 5.0:
            cand["sicht_klasse"] = klass(v_claim)
        if best is None or v_rel > best["_rel"]:
            best = cand
    best.pop("_rel")
    return best


def _fetch(wc):
    import email.utils
    from datetime import datetime, timezone
    import urllib.request
    req = urllib.request.Request(wc["url"], headers=net.UA)
    with urllib.request.urlopen(req, timeout=40) as r:
        raw = r.read()
        lm = r.headers.get("Last-Modified")
    net.OKS["webcam"] = __import__("time").time()
    t = None
    if lm:
        t = email.utils.parsedate_to_datetime(lm).astimezone(timezone.utc)
    return raw, t


def _examples(cfg, now, outdir, img):
    """hoechstens 'beispiele_pro_tag' verkleinerte Beispielbilder, aelter als 'beispiele_aufbewahren_tage' werden geloescht"""
    from zoneinfo import ZoneInfo
    wc = cfg["webcam"]
    d = os.path.join(outdir, "webcam")
    os.makedirs(d, exist_ok=True)
    loc = now.astimezone(ZoneInfo("Europe/Berlin"))
    for hm in wc["beispiel_zeiten_lokal"]:
        h, m = map(int, hm.split(":"))
        t0 = loc.replace(hour=h, minute=m, second=0, microsecond=0)
        if 0 <= (loc - t0).total_seconds() < 30 * 60:
            fn = os.path.join(d, f"{loc:%Y%m%d}_{h:02d}{m:02d}.jpg")
            if not os.path.exists(fn):
                small = img.copy()
                small.thumbnail((640, 360))
                small.save(fn, "JPEG", quality=60)
    cutoff = (loc - timedelta(days=wc["beispiele_aufbewahren_tage"])).strftime("%Y%m%d")
    for fn in os.listdir(d):
        if fn[:8].isdigit() and fn[:8] < cutoff:
            os.remove(os.path.join(d, fn))
