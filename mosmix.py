"""DWD MOSMIX-L (Stationsvorhersage) fuer das Prognose-Log mitschreiben. Nur Log, keine Anzeige und keine Bewertung.

Quelle: Deutscher Wetterdienst, CC BY 4.0 (opendata.dwd.de, MOSMIX_L single_stations). Werte unveraendert in DWD-Einheiten:
VV Sicht m, wwM Nebelwahrscheinlichkeit %, N05 Bedeckung unter 500 ft %, N Gesamtbedeckung %, TTT und Td in K, FF Wind m/s.
MOSMIX-L erscheint viermal am Tag; gespeichert wird nur eine neue Ausgabe.
"""
import io
import re
import zipfile
from datetime import timedelta

import net
from fwutil import iso, parse_iso


def lesen(kmz, elemente, von, bis):
    """KMZ-Bytes -> (Ausgabezeit, {zeit: [Wert je Element oder None]}) fuer Zeitschritte in [von, bis]."""
    with zipfile.ZipFile(io.BytesIO(kmz)) as z:
        kml = z.read(z.namelist()[0]).decode("latin-1")
    stand = re.search(r"<dwd:IssueTime>(.*?)</dwd:IssueTime>", kml).group(1)
    zeiten = [parse_iso(t[:19] + "Z") for t in re.findall(r"<dwd:TimeStep>(.*?)</dwd:TimeStep>", kml)]
    werte = {m.group(1): m.group(2).split()
             for m in re.finditer(r'<dwd:Forecast dwd:elementName="([^"]+)">\s*<dwd:value>(.*?)</dwd:value>', kml, re.S)}

    def wert(name, i):
        roh = werte.get(name)
        if not roh or i >= len(roh) or roh[i] == "-":
            return None
        v = float(roh[i])
        return int(v) if v == int(v) else v

    return stand[:16] + "Z", {iso(t): [wert(e, i) for e in elemente] for i, t in enumerate(zeiten) if von <= t <= bis}


def fuers_log(cfg, now, vorher=None, holen=None):
    """-> {"stand", "elemente", "stationen": {id: {zeit: [..]}}} oder None, wenn keine neue Ausgabe vorliegt.
    vorher: Ausgabezeit des zuletzt gespeicherten Blocks. holen(url) -> bytes (fuer Tests)."""
    m = cfg.get("mosmix")
    if not m:
        return None
    holen = holen or (lambda url: net.get(url, 30, retries=2, source="mosmix"))
    von, bis = now.replace(minute=0, second=0, microsecond=0), now + timedelta(hours=m.get("stunden", 48))
    stationen, stand = {}, None
    for st in m["stationen"]:
        try:
            s, reihe = lesen(holen(m["url"].format(id=st)), m["elemente"], von, bis)
        except Exception as e:  # noqa: BLE001
            net.log("MOSMIX", st, "fehlgeschlagen:", e)
            continue
        if vorher is not None and s <= vorher:
            return None                      # dieselbe Ausgabe wie zuletzt: nichts Neues
        stationen[st], stand = reihe, max(stand or s, s)
    return {"stand": stand, "elemente": m["elemente"], "stationen": stationen} if stationen else None
