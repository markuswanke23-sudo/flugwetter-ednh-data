"""HTTP-Abrufe mit Keep-Alive/Connection-Pool, Wiederholung (Backoff 1/3/9 s), Retry-After bei 429/503 und Fehlerzaehler fuer das Heartbeat.

Jeder Thread hat eine eigene requests.Session (eigener Verbindungspool, Keep-Alive): die ~1400 Abrufe eines Modelllaufs gehen ueber
wenige, wiederverwendete TLS-Verbindungen statt je Datei ein neuer Verbindungsaufbau.
"""
import email.utils
import json
import threading
import time

import requests
from requests.adapters import HTTPAdapter

UA = {"User-Agent": "flugwetter-ednh/1.0"}
BACKOFF = (1, 3, 9)
FAILS = {}          # quelle -> letzte Fehlermeldung
OKS = {}            # quelle -> Zeitstempel des letzten Erfolgs (Unix)
THROTTLE_CODES = (429, 503)
RETRY_AFTER_MAX = 120       # s, laengere Wartezeiten des Servers werden gekappt
THROTTLE_RETRIES = 4        # zusaetzliche Versuche, die nur durch 429/503 verbraucht werden
POOL_SIZE = 8

_local = threading.local()
_cool_lock = threading.Lock()
_cooldown_until = 0.0       # gemeinsame Sperre: nach 429/503 warten ALLE Threads (Rate-Limit gilt je Server, nicht je Thread)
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


def _wait_cooldown():
    while True:
        with _cool_lock:
            d = _cooldown_until - _clock()
        if d <= 0:
            return
        _sleep(min(d, 5.0))


def _set_cooldown(sec):
    global _cooldown_until
    with _cool_lock:
        _cooldown_until = max(_cooldown_until, _clock() + sec)


class Throttled(Exception):
    def __init__(self, status, wait):
        super().__init__(f"HTTP {status} (Retry-After {wait:.0f} s)")
        self.status, self.wait = status, wait


def _fetch(url, timeout, headers):
    _wait_cooldown()
    r = session().get(url, timeout=timeout, headers=headers or None)
    try:
        if r.status_code in THROTTLE_CODES:
            wait = retry_after_s(r.headers.get("Retry-After"))
            raise Throttled(r.status_code, BACKOFF[0] if wait is None else wait)
        r.raise_for_status()
        return r.content
    finally:
        r.close()


def get(url, timeout=60, retries=3, source=None, headers=None):
    last, fails, throttled = None, 0, 0
    while fails < retries:
        try:
            data = _fetch(url, timeout, headers)
            if source:
                OKS[source] = time.time()
                FAILS.pop(source, None)
            return data
        except Throttled as e:
            last = e
            throttled += 1
            _set_cooldown(e.wait)                      # Server sagt: warten - fuer alle Threads
            if throttled > THROTTLE_RETRIES:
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
