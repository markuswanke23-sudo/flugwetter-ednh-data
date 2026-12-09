"""Synthetischer DWD-Opendata-Server fuer die Tests (ersetzt net.get): echte GRIB2-Nachrichten (eccodes), deterministische Werte."""
import re
import zlib
from collections import Counter

import eccodes as ec
import numpy as np

RUN = "2026-12-09T06%3A00"
RUN_EU = "2026-12-09T00%3A00"
_PAT = re.compile(r"/p/(?P<name>[A-Z]+)/(?:lvt1/150/lv1/(?P<lev>\d+)/)?r/(?P<run>[^/]+)/s/PT(?P<step>\d+)H00M\.grib2")


class Kill(BaseException):
    """Simuliert Abbruch/Timeout des Laufs (wird von 'except Exception' nicht verschluckt)."""


class FakeDWD:
    def __init__(self, ni=20, nj=20, overcast=False, fail=None, kill_after=None):
        self.ni, self.nj, self.overcast = ni, nj, overcast
        self.fail = dict(fail or {})              # Teilzeichenkette der URL -> Anzahl Abrufe, die scheitern (-1 = immer)
        self.kill_after = kill_after              # nach so vielen CLC-Abrufen: Kill
        self.urls = []
        self._clc = 0

    @property
    def n(self):
        return self.ni * self.nj

    def count(self, name):
        return Counter(m["name"] for m in (_PAT.search(u) for u in self.urls) if m)[name]

    def _msg(self, values):
        g = ec.codes_grib_new_from_samples("regular_ll_sfc_grib2")
        ec.codes_set(g, "Ni", self.ni)
        ec.codes_set(g, "Nj", self.nj)
        ec.codes_set_values(g, np.asarray(values, dtype=float))
        b = ec.codes_get_message(g)
        ec.codes_release(g)
        return b

    def values(self, kind, name, lev, step):
        i = np.arange(self.n)
        if name == "CLAT":
            return 47.5 + (i // self.ni) * 0.05
        if name == "CLON":
            return 10.0 + (i % self.ni) * 0.05
        rng = np.random.RandomState(zlib.crc32(f"{kind}|{name}|{lev}|{step}".encode()))
        if name == "HHL":
            return 500.0 + (80 - lev) * 200.0 + rng.uniform(0, 50, self.n)
        if name == "CLC":
            return np.full(self.n, 100.0) if self.overcast else rng.uniform(0, 60, self.n)
        return rng.uniform(0, 100, self.n)          # CLCL, CLCT

    def __call__(self, url, timeout=60, retries=3, source=None, headers=None):
        if url.endswith("/r/"):
            return f'<a href="{RUN_EU if "icon-eu" in url else RUN}/">x</a>'.encode()
        m = _PAT.search(url)
        assert m, url
        self.urls.append(url)
        for pat, left in list(self.fail.items()):
            if pat in url and left != 0:
                self.fail[pat] = left - 1 if left > 0 else -1
                raise OSError("simulierter Abruffehler " + pat)
        if m["name"] == "CLC":
            self._clc += 1
            if self.kill_after is not None and self._clc > self.kill_after:
                raise Kill()
        kind = "eu" if "icon-eu" in url else "d2"
        return self._msg(self.values(kind, m["name"], int(m["lev"] or 0), int(m["step"])))
