"""net.py: Verbindungs-Pool (Keep-Alive), Retry-After bei 429/503, Backoff, Fehlerzaehler."""
import threading
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import net


class _H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"          # Keep-Alive
    script = []                            # Liste von (status, headers) je Anfrage; danach 200
    ports = set()
    hits = 0

    def do_GET(self):  # noqa: N802
        cls = type(self)
        cls.hits += 1
        cls.ports.add(self.client_address[1])
        st, hd = cls.script.pop(0) if cls.script else (200, {})
        body = b"ok" if st == 200 else b"nein"
        self.send_response(st)
        for k, v in hd.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture()
def server(monkeypatch):
    _H.script, _H.ports, _H.hits = [], set(), 0
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    sleeps, clock = [], [1_800_000_000.0]
    monkeypatch.setattr(net, "_clock", lambda: clock[0])                                     # Fake-Uhr: sleep stellt sie vor
    monkeypatch.setattr(net, "_sleep", lambda s: (sleeps.append(s), clock.__setitem__(0, clock[0] + s)))
    monkeypatch.setattr(net, "_cooldown_until", 0.0)
    net.FAILS.clear()
    yield f"http://127.0.0.1:{srv.server_port}/x", sleeps
    srv.shutdown()


def test_keep_alive_eine_verbindung_fuer_viele_abrufe(server):
    url, _ = server
    for _ in range(20):
        assert net.get(url, 5) == b"ok"
    assert _H.hits == 20 and len(_H.ports) == 1       # nicht 20 Verbindungen


def test_retry_after_sekunden_wird_eingehalten(server):
    url, sleeps = server
    _H.script = [(429, {"Retry-After": "7"})]
    assert net.get(url, 5, source="t") == b"ok"
    assert _H.hits == 2 and sum(sleeps) == 7.0 and "t" not in net.FAILS       # 7 s gewartet (in 5-s-Schritten)


def test_retry_after_503_http_datum(server):
    url, sleeps = server
    _H.script = [(503, {"Retry-After": formatdate(1_800_000_000 + 30, usegmt=True)})]
    assert net.get(url, 5) == b"ok"
    assert 29 <= sum(sleeps) <= 31                     # Wartezeit ~30 s (in 5-s-Schritten)


def test_retry_after_wird_gekappt():
    assert net.retry_after_s("99999") == net.RETRY_AFTER_MAX
    assert net.retry_after_s("-5") == 0.0
    assert net.retry_after_s("quatsch") is None and net.retry_after_s(None) is None
    assert net.retry_after_s("12") == 12.0


def test_dauerhaft_gedrosselt_gibt_auf_und_meldet_fehler(server):
    url, _ = server
    _H.script = [(429, {"Retry-After": "1"})] * 50
    with pytest.raises(net.Throttled):
        net.get(url, 5, source="x")
    assert _H.hits == net.THROTTLE_RETRIES + 1 and "x" in net.FAILS


def test_serverfehler_backoff_und_erfolg(server):
    url, sleeps = server
    _H.script = [(500, {}), (500, {})]
    assert net.get(url, 5, retries=3) == b"ok"
    assert sleeps[:2] == [1, 3]                        # Backoff 1/3/9 wie zuvor


def test_404_nach_allen_versuchen_ist_fehler(server):
    url, _ = server
    _H.script = [(404, {})] * 3
    with pytest.raises(Exception):
        net.get(url, 5, retries=3, source="q")
    assert _H.hits == 3 and "q" in net.FAILS


def test_threads_teilen_die_drosselung(server):
    url, sleeps = server
    net._set_cooldown(10.0)                            # z. B. Antwort 429 eines Threads -> alle Threads warten
    waits = []
    t = [threading.Thread(target=lambda: waits.append(net.get(url, 5))) for _ in range(3)]
    [x.start() for x in t]
    [x.join() for x in t]
    assert waits == [b"ok"] * 3 and sum(sleeps) >= 10
