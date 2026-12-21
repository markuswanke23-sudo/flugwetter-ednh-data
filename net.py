"""HTTP-Abrufe mit Keep-Alive/Connection-Pool, Wiederholung (Backoff 1/3/9 s), Retry-After bei 429/503 und Fehlerzaehler fuer das Heartbeat.

Jeder Thread hat eine eigene requests.Session (eigener Verbindungspool, Keep-Alive): die ~1400 Abrufe eines Modelllaufs gehen ueber
wenige, wiederverwendete TLS-Verbindungen statt je Datei ein neuer Verbindungsaufbau.
"""
import email.utils
import json
import threading
import time
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter

UA = {"User-Agent": "flugwetter-ednh/1.0"}
BACKOFF = (1, 3, 9)
FAILS = {}          # quelle -> letzte Fehlermeldung
OKS = {}            # quelle -> Zeitstempel des letzten Erfolgs (Unix)
THROTTLE_CODES = (429, 503)
RETRY_AFTER_MAX = 120       # s, laengere Wartezeiten des Servers werden gekappt
THROTTLE_RETRIES = 4        # zusaetzliche Versuche, die nur durch 429/503 verbraucht werden
WAIT_BUDGET_S = 240         # s Drosselungs-Wartezeit je Server ohne einen Erfolg dazwischen, danach ein Versuch je Abruf ohne Warten
POOL_SIZE = 8

_local = threading.local()
_cool_lock = threading.Lock()
_cooldown = {}              # server -> Sperre bis: nach 429/503 warten ALLE Threads (Rate-Limit gilt je Server, nicht je Thread)
_waited = {}                # server -> seit dem letzten Erfolg verhaengte Wartezeit
_sleep = time.sleep         # fuer Tests ersetzbar
_clock = time.time


def log(*a):
    print(*a, flush=True)


def session():
    s = getattr(_local, "session", None)
    if s is None:
        s = requests.Session()
        ad = HTTPAdapter(pool_connections=4, pool_maxsize=POOL_SIZE, max_retries=0)
        s.mount("https://", ad)
        s.mount("http://", ad)
        s.headers.update(UA)
        _local.session = s
    return s


def retry_after_s(value, now=None):
    """'Retry-After' (Sekunden oder HTTP-Datum) -> Wartezeit in s (0..RETRY_AFTER_MAX); None bei fehlendem/ungueltigem Wert."""
    if value is None:
        return None
    value = str(value).strip()
    try:
        sec = float(value)
    except ValueError:
        try:
            dt = email.utils.parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        sec = dt.timestamp() - (_clock() if now is None else now)
    return max(0.0, min(sec, float(RETRY_AFTER_MAX)))


def _wait_cooldown(host):
    while True:
        with _cool_lock:
            d = _cooldown.get(host, 0.0) - _clock()
        if d <= 0:
            return
        _sleep(min(d, 5.0))


def _set_cooldown(host, sec):
    """Sperre fuer den Server setzen. False, wenn sein Wartebudget aufgebraucht ist (dann nicht weiter warten): sonst wartet
    bei einem dauerhaft drosselnden Server jeder Abruf erneut und der Lauf laeuft in die Zeitgrenze des Workflows."""
    with _cool_lock:
        bisher = max(_cooldown.get(host, 0.0), _clock())
        bis = max(bisher, _clock() + sec)
        dazu = bis - bisher
        if dazu > 0 and _waited.get(host, 0.0) + dazu > WAIT_BUDGET_S:
            return False
        _waited[host] = _waited.get(host, 0.0) + max(0.0, dazu)
        _cooldown[host] = bis
        return True


class Throttled(Exception):
    def __init__(self, status, wait, grund=""):
        super().__init__(f"HTTP {status} (Retry-After {wait:.0f} s)" + (f": {grund}" if grund else ""))
        self.status, self.wait = status, wait


def _grund(r):
    """Begruendung einer Drosselung (Open-Meteo: {"reason": "Daily API request limit exceeded..."}), fuer das Log."""
    try:
        return str(r.json().get("reason", ""))[:120]
    except Exception:  # noqa: BLE001
        return ""


def _fetch(url, timeout, headers):
    _wait_cooldown(urlsplit(url).netloc)
    r = session().get(url, timeout=timeout, headers=headers or None)
    try:
        if r.status_code in THROTTLE_CODES:
            wait = retry_after_s(r.headers.get("Retry-After"))
            raise Throttled(r.status_code, BACKOFF[0] if wait is None else wait, _grund(r))
        r.raise_for_status()
        return r.content
    finally:
        r.close()


def get(url, timeout=60, retries=3, source=None, headers=None):
    last, fails, throttled = None, 0, 0
    host = urlsplit(url).netloc
    while fails < retries:
        try:
            data = _fetch(url, timeout, headers)
            with _cool_lock:
                _waited.pop(host, None)
            if source:
                OKS[source] = time.time()
                FAILS.pop(source, None)
            return data
        except Throttled as e:
            last = e
            throttled += 1
            if throttled > THROTTLE_RETRIES:
                break
            if not _set_cooldown(host, e.wait):        # Server sagt: warten - fuer alle Threads dieses Servers
                log(f"{host}: dauerhaft gedrosselt, Wartebudget {WAIT_BUDGET_S} s aufgebraucht - Abruf aufgegeben")
                break
        except Exception as e:  # noqa: BLE001
            last = e
            fails += 1
            if fails < retries:
                _sleep(BACKOFF[min(fails - 1, len(BACKOFF) - 1)])
    if source:
        FAILS[source] = repr(last)
    raise last


def get_json(url, timeout=60, retries=3, source=None, headers=None):
    return json.loads(get(url, timeout, retries, source, headers).decode("utf-8"))
