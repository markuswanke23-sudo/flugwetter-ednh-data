"""Reserve-Rechner auf der NAS: rechnet dieselbe Pipeline und veroeffentlicht NUR, wenn die Daten bei Cloudflare
aelter als 60 Minuten sind oder sich dort nicht abrufen lassen. Sonst tut er nichts.

- Code: bei jedem faelligen Lauf frisch aus dem oeffentlichen Daten-Repo (nur lesend, kein Commit). Ist GitHub nicht
  erreichbar, gilt der zuletzt geholte Stand.
- Der fremde Code laeuft als Benutzer ohne Rechte; das Schreib-Token liest nur dieser Waechter (Datei secret/token im Volume, 0600).
- Jeder Lauf schreibt eine Zeile nach protokoll.log, mit der Zahl der Eingriffe (Veroeffentlichungen) der letzten 24 h.
- Kein Healthchecks-Ping: der Alarm haengt an der Hauptpipeline (Daten-Worker).
- Doppelt veroeffentlichen kann er nicht: eine Sperrdatei hier, das Schreibtor im Cloudflare-Worker dort.

Aufruf:  python reserve.py            Dauerbetrieb (:05 und :35); die Datei state/jetzt loest sofort einen Lauf aus
         python reserve.py --einmal   ein Lauf
"""
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

DATEN_URL = os.environ.get("DATEN_URL", "https://flugwetter-ednh-daten.markus-wanke23.workers.dev").rstrip("/")
CODE_URL = os.environ.get("CODE_URL", "https://codeload.github.com/markuswanke23-sudo/flugwetter-ednh-data/tar.gz/refs/heads/main")
BASIS = Path(os.environ.get("RESERVE_DIR", "/reserve"))          # Freigabe: app/, secret/, protokoll.log
ZUSTAND = Path(os.environ.get("RESERVE_STATE", "/state"))        # Docker-Volume: Code, Pakete, Zwischenspeicher, Arbeitsordner
MIN_ALTER = 60
MINUTEN = (5, 35)
RECHNER_ID = 65534                                               # "nobody"
CACHES = ("model_cache.json", "model_cache_eu.json", "grid_cache.json", "model_partial.json", "plaetze_cache.json",
          "roh_laeufe.json.gz", "om_cache.json")
NETZ = (("DWD", "https://opendata.dwd.de/weather/nwp/v1/m/icon-d2/p/"),
        ("Open-Meteo", "https://api.open-meteo.com/v1/forecast?latitude=48&longitude=10.6&hourly=temperature_2m&forecast_days=1"),
        ("Cloudflare", DATEN_URL + "/status"),
        ("METAR", "https://aviationweather.gov/api/data/metar?ids=EDJA&format=json"),
        ("GitHub", CODE_URL))
UA = {"User-Agent": "flugwetter-ednh-reserve/1.0"}


def utc():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(text, basis=None):
    zeile = f"{utc()} {text}"
    print(zeile, flush=True)
    p = (basis or BASIS) / "protokoll.log"
    try:
        if p.exists() and p.stat().st_size > 1_000_000:
            os.replace(p, p.with_suffix(".log.1"))
        with open(p, "a", encoding="utf-8") as f:
            f.write(zeile + "\n")
    except OSError as e:
        print("Protokoll nicht schreibbar:", e, flush=True)


def abruf(url, daten=None, methode=None, kopf=None, timeout=30):
    """-> (HTTP-Status, Bytes). Netzfehler werfen."""
    r = urllib.request.Request(url, data=daten, method=methode, headers={**UA, **(kopf or {})})
    try:
        with urllib.request.urlopen(r, timeout=timeout) as a:
            return a.status, a.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def datenalter(holen=abruf, versuche=3, schlaf=time.sleep):
    """Alter der Daten bei Cloudflare in Minuten; None = nicht abrufbar oder noch nichts da."""
    for i in range(versuche):
        try:
            st, b = holen(DATEN_URL + "/status", timeout=8)
            if st == 200:
                a = json.loads(b).get("alter_min")
                return None if a is None else float(a)
        except Exception:  # noqa: BLE001
            pass
        if i + 1 < versuche:
            schlaf(5)
    return None


def faellig(alter):
    return alter is None or alter > MIN_ALTER


def alter_text(alter):
    return "unbekannt" if alter is None else f"{alter:.0f} min"


def geheim(name):
    try:
        return (ZUSTAND / "secret" / name).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def eingriffe(neu=False, jetzt=None):
    """Zahl der Veroeffentlichungen der Reserve in den letzten 24 h; neu=True zaehlt eine dazu."""
    jetzt = time.time() if jetzt is None else jetzt
    p = ZUSTAND / "eingriffe.json"
    try:
        liste = [t for t in json.loads(p.read_text()) if 0 <= jetzt - t < 86400]
    except (OSError, ValueError):
        liste = []
    if neu:
        liste.append(jetzt)
    try:
        ZUSTAND.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(liste))
    except OSError as e:
        print("Zaehler nicht schreibbar:", e, flush=True)
    return len(liste)


def naechster_lauf(jetzt):
    """Sekunden bis zur naechsten Minute aus MINUTEN."""
    s = jetzt.minute * 60 + jetzt.second
    return min((m * 60 - s) % 3600 or 3600 for m in MINUTEN)


# ---------------------------------------------------------------- Code und Pakete
def hole_code(ziel, holen=abruf):
    """Stand des Daten-Repos nach ziel/ entpacken. False, wenn nicht abrufbar (dann bleibt der alte Stand)."""
    try:
        st, b = holen(CODE_URL, timeout=60)
        if st != 200:
            raise OSError(f"HTTP {st}")
        neu = ziel.with_name(ziel.name + ".neu")
        shutil.rmtree(neu, ignore_errors=True)
        with tarfile.open(fileobj=io.BytesIO(b), mode="r:gz") as t:
            t.extractall(neu, filter="data")                      # keine Pfade ausserhalb, keine Geraetedateien
        wurzel = next(p for p in neu.iterdir() if p.is_dir())
        if not (wurzel / "dwd_icond2.py").exists():
            raise OSError("dwd_icond2.py fehlt")
        shutil.rmtree(ziel, ignore_errors=True)
        wurzel.rename(ziel)
        shutil.rmtree(neu, ignore_errors=True)
        return True
    except Exception as e:  # noqa: BLE001
        log(f"Code nicht geholt ({e}) - nehme den letzten Stand")
        return False


def pakete(code, ziel):
    """requirements.txt nach ziel/ installieren, nur wenn sie sich geaendert hat."""
    req = (code / "requirements.txt").read_bytes()
    marke, soll = ziel / ".stand", hashlib.sha256(req).hexdigest()
    if marke.exists() and marke.read_text() == soll:
        return
    log("Pakete werden installiert (requirements.txt neu)")
    shutil.rmtree(ziel, ignore_errors=True)
    subprocess.run([sys.executable, "-m", "pip", "install", "--no-cache-dir", "--quiet", "--target", str(ziel), "-r", str(code / "requirements.txt")],
                   check=True, timeout=1200)
    marke.write_text(soll)


# ---------------------------------------------------------------- Rechnen
def gehoert(pfad, uid):
    if not hasattr(os, "chown") or os.geteuid() != 0:
        return
    os.chown(pfad, uid, uid)
    for wurzel, ordner, dateien in os.walk(pfad):
        for n in ordner + dateien:
            os.chown(os.path.join(wurzel, n), uid, uid, follow_symlinks=False)


def rechne(code, arbeit, pkgs, cache):
    """Pipeline in einem frischen Arbeitsordner; -> Buendel (Bytes). Wirft bei Fehlern."""
    shutil.rmtree(arbeit, ignore_errors=True)
    shutil.copytree(code, arbeit)
    cache.mkdir(parents=True, exist_ok=True)
    for n in CACHES:
        if (cache / n).exists():
            shutil.copy2(cache / n, arbeit / n)
    gehoert(arbeit, RECHNER_ID)
    env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(pkgs), "HOME": str(arbeit), "TZ": "UTC", "PYTHONUNBUFFERED": "1", "LANG": "C.UTF-8"}
    als = {"user": RECHNER_ID, "group": RECHNER_ID, "extra_groups": []} if hasattr(os, "geteuid") and os.geteuid() == 0 else {}
    nice = ["nice", "-n", "10"] if shutil.which("nice") else []

    def lauf(*args, timeout):
        return subprocess.run([*nice, sys.executable, *args], cwd=arbeit, env=env, timeout=timeout, **als).returncode

    try:
        rc = lauf("dwd_icond2.py", ".", timeout=40 * 60)          # 0 ok, 2 Quelle ausgefallen (Datei trotzdem geschrieben), 1 nichts
    finally:
        for n in CACHES:                                          # auch nach Abbruch: Teil-Checkpoint behalten
            if (arbeit / n).exists():
                shutil.copy2(arbeit / n, cache / n)
    if rc not in (0, 2):
        raise RuntimeError(f"Berechnung fehlgeschlagen (Exit {rc})")
    if lauf("validate_output.py", ".", timeout=300) == 1:
        raise RuntimeError("Ausgabepruefung fehlgeschlagen")
    if lauf("veroeffentlichen.py", ".", "--nur-bauen", "buendel.bin", timeout=300) != 0:
        raise RuntimeError("Buendel nicht gebaut")
    return (arbeit / "buendel.bin").read_bytes()


def sende(daten, holen=abruf):
    """-> 'veröffentlicht' oder 'übersprungen' (der Speicher hat schon Neueres bzw. Frisches). Wirft bei Fehlern."""
    token = geheim("token")
    if not token:
        raise RuntimeError("secret/token fehlt")
    st, b = holen(DATEN_URL + "/buendel", daten=daten, methode="PUT", timeout=60,
                  kopf={"Authorization": "Bearer " + token, "Content-Type": "application/octet-stream"})
    if st == 200:
        return "veröffentlicht"
    if st == 409:
        return "übersprungen"
    raise RuntimeError(f"Hochladen HTTP {st}")


def berechne_buendel():
    code, pkgs = ZUSTAND / "code", ZUSTAND / "pkgs"
    hole_code(code)
    if not code.exists():
        raise RuntimeError("kein Code vorhanden")
    pakete(code, pkgs)
    return rechne(code, ZUSTAND / "arbeit", pkgs, ZUSTAND / "cache")


def lauf(alter_holen=datenalter, bauen=berechne_buendel, senden=sende):
    """Ein Lauf -> 'veröffentlicht' | 'übersprungen' | 'fehler'. Genau eine Ergebniszeile im Protokoll."""
    alter = alter_holen()
    if not faellig(alter):
        log(f"übersprungen - Datenalter vorher {alter_text(alter)} - Eingriffe letzte 24 h: {eingriffe()}")
        return "übersprungen"
    t0 = time.time()
    try:
        daten = bauen()
        jetzt = alter_holen()                                     # waehrend des Rechnens kann die Hauptpipeline geliefert haben
        erg = "übersprungen" if not faellig(jetzt) else senden(daten)
        dauer = f"{(time.time() - t0) / 60:.1f} min"
        spitze = ""
        try:
            import resource
            spitze = f", Speicherspitze {resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss // 1024} MB"
        except ImportError:
            pass
        n = eingriffe(neu=erg == "veröffentlicht")
        log(f"{erg} - Datenalter vorher {alter_text(alter)} - Eingriffe letzte 24 h: {n} (Rechenzeit {dauer}{spitze})")
        return erg
    except Exception as e:  # noqa: BLE001
        log(f"übersprungen (FEHLER: {type(e).__name__}: {str(e)[:200]}) - Datenalter vorher {alter_text(alter)} - Eingriffe letzte 24 h: {eingriffe()}")
        return "fehler"


# ---------------------------------------------------------------- Betrieb
def mit_sperre(funktion):
    """Nie zwei Laeufe gleichzeitig (Dauerbetrieb und --einmal). Ohne fcntl (Windows, nur Tests) ohne Sperre."""
    try:
        import fcntl
    except ImportError:
        return funktion()
    ZUSTAND.mkdir(parents=True, exist_ok=True)
    with open(ZUSTAND / "sperre", "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            log("übersprungen - ein Lauf ist schon aktiv")
            return "übersprungen"
        return funktion()


def uebernimm_token():
    """Die Rechte der Synology-Freigabe lassen sich aus dem Container nicht einschraenken. Eine dort abgelegte
    secret/token wandert deshalb in das eigene Volume (nur root) und verschwindet aus der Freigabe."""
    quelle = BASIS / "secret" / "token"
    try:
        wert = quelle.read_bytes().strip()
    except OSError:
        return
    if not wert:
        return
    ziel = ZUSTAND / "secret" / "token"
    try:
        ziel.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(ziel.parent, 0o700)
        neu = ziel.with_name("token.neu")
        with os.fdopen(os.open(neu, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
            f.write(wert)
        os.replace(neu, ziel)
        quelle.unlink()
    except OSError as e:
        log(f"Token nicht übernommen: {e}")
        return
    try:
        quelle.parent.rmdir()
    except OSError:
        pass
    log("Token in den geschützten Speicher übernommen, Datei aus der Freigabe entfernt")


def netz_pruefen():
    for name, url in NETZ:
        t0 = time.time()
        try:
            st, _ = abruf(url, timeout=30)
            log(f"Netz {name}: HTTP {st} in {time.time() - t0:.1f} s")
        except Exception as e:  # noqa: BLE001
            log(f"Netz {name}: FEHLER {type(e).__name__}")


def main(argv):
    ZUSTAND.mkdir(parents=True, exist_ok=True)
    os.chmod(ZUSTAND, 0o755)
    uebernimm_token()
    if "--einmal" in argv:
        return 1 if mit_sperre(lauf) == "fehler" else 0
    log(f"Start: Python {sys.version.split()[0]}, Token {'vorhanden' if geheim('token') else 'FEHLT'}")
    netz_pruefen()
    marke = BASIS / "jetzt"
    while True:
        mit_sperre(lauf)
        ende = time.time() + naechster_lauf(datetime.now(timezone.utc))
        while time.time() < ende:
            if marke.exists():
                try:
                    marke.unlink()
                except OSError:
                    pass
                log("Sofortlauf angefordert (Datei jetzt)")
                break
            time.sleep(10)
        uebernimm_token()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
