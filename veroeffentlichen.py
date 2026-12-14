"""Laedt die fertigen Datendateien als EIN Buendel in den Cloudflare-Speicher (Worker worker/daten).

Aufruf:  python veroeffentlichen.py [Verzeichnis]                 baut und sendet (DATEN_URL, DATEN_TOKEN oder DATEN_TOKEN_FILE)
         python veroeffentlichen.py [Verzeichnis] --nur-bauen X   schreibt nur das Buendel nach X (NAS-Reserve sendet selbst)

Exit-Code: 0 gesendet, nichts zu tun (ohne Token) oder der Speicher hat schon Neueres; 1 Fehler. Das Token wird nie ausgegeben.
Buendel: 4 Byte Kopflaenge (big endian), Kopf als JSON, danach die Dateien (icond2.json zuerst).
"""
import glob
import json
import os
import struct
import sys
import time

import requests

HAUPTDATEI = "icond2.json"


def baue(verz="."):
    """-> (Bytes, Kopf). Wirft, wenn icond2.json fehlt oder unbrauchbar ist; ungueltige Platzdateien werden ausgelassen."""
    with open(os.path.join(verz, HAUPTDATEI), "rb") as f:
        haupt = f.read()
    doc = json.loads(haupt.decode("utf-8"))
    g = doc.get("generated_at")
    if not g or not doc.get("bewertung"):
        raise ValueError("icond2.json ohne generated_at oder bewertung")
    teile = [(HAUPTDATEI, haupt)]
    for ordner in ("plaetze", "warnungen"):
        for p in sorted(glob.glob(os.path.join(verz, ordner, "*.json"))):
            with open(p, "rb") as f:
                b = f.read()
            try:
                json.loads(b.decode("utf-8"))
            except ValueError:
                continue
            teile.append((ordner + "/" + os.path.basename(p), b))
    dateien, start = {}, 0
    for name, b in teile:
        dateien[name] = [start, len(b)]
        start += len(b)
    kopf = {"v": 1, "generated_at": g, "regel_version": (doc.get("bewertung") or {}).get("regel_version"), "dateien": dateien}
    k = json.dumps(kopf, separators=(",", ":")).encode("utf-8")
    return struct.pack(">I", len(k)) + k + b"".join(b for _, b in teile), kopf


def sende(url, token, daten, versuche=3, put=None, schlaf=time.sleep):
    """-> (Status, Antwort). 'ok' | 'nicht_noetig' (409: Speicher ist schon neuer bzw. frisch) | 'fehler'"""
    put = put or requests.put
    letzter = "kein Versuch"
    for i in range(versuche):
        try:
            r = put(url.rstrip("/") + "/buendel", data=daten, timeout=60,
                    headers={"Authorization": "Bearer " + token, "Content-Type": "application/octet-stream", "User-Agent": "flugwetter-ednh/1.0"})
            text = r.text[:200]
            if r.status_code == 200:
                return "ok", text
            if r.status_code == 409:
                return "nicht_noetig", text
            letzter = f"HTTP {r.status_code} {text}"
            if r.status_code in (400, 401, 403, 413):      # aendert sich durch Wiederholen nicht
                break
        except requests.RequestException as e:
            letzter = type(e).__name__
        if i + 1 < versuche:
            schlaf(3 * (i + 1))
    return "fehler", letzter


def lese_token(env=os.environ):
    t = (env.get("DATEN_TOKEN") or "").strip()
    pfad = env.get("DATEN_TOKEN_FILE")
    if not t and pfad and os.path.exists(pfad):
        with open(pfad, encoding="utf-8") as f:
            t = f.read().strip()
    return t


def main(argv, env=os.environ):
    ziel = argv[argv.index("--nur-bauen") + 1] if "--nur-bauen" in argv else None
    args = [a for a in argv if not a.startswith("--") and a != ziel]
    verz = args[0] if args else "."
    if ziel is None and (not env.get("DATEN_URL") or not lese_token(env)):
        print("DATEN_URL oder Token nicht gesetzt - keine Veroeffentlichung bei Cloudflare")
        return 0
    try:
        daten, kopf = baue(verz)
    except Exception as e:  # noqa: BLE001
        print("::error::Buendel nicht gebaut:", e)
        return 1
    if ziel:
        with open(ziel, "wb") as f:
            f.write(daten)
        return 0
    st, antwort = sende(env["DATEN_URL"], lese_token(env), daten)
    print(f"Cloudflare: {st} - Stand {kopf['generated_at']}, {len(kopf['dateien'])} Dateien, {len(daten) // 1024} KB")
    if st == "fehler":
        print("::error::Veroeffentlichung bei Cloudflare fehlgeschlagen:", antwort)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
