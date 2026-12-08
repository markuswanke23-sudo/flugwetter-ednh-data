"""HTTP-Abrufe mit Wiederholung (Backoff 1/3/9 s) und Fehlerzaehler fuer das Heartbeat."""
import json
import time
import urllib.request

UA = {"User-Agent": "flugwetter-ednh/1.0"}
BACKOFF = (1, 3, 9)
FAILS = {}          # quelle -> letzte Fehlermeldung
OKS = {}            # quelle -> Zeitstempel des letzten Erfolgs (Unix)


def log(*a):
    print(*a, flush=True)


def get(url, timeout=60, retries=3, source=None, headers=None):
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers={**UA, **(headers or {})})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = r.read()
            if source:
                OKS[source] = time.time()
                FAILS.pop(source, None)
            return data
        except Exception as e:  # noqa: BLE001
            last = e
            if i < retries - 1:
                time.sleep(BACKOFF[min(i, len(BACKOFF) - 1)])
    if source:
        FAILS[source] = repr(last)
    raise last


def get_json(url, timeout=60, retries=3, source=None, headers=None):
    return json.loads(get(url, timeout, retries, source, headers).decode("utf-8"))
