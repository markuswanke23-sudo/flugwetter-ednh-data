"""Pilot-Rueckmeldungen ("Jetzt am Platz: fliegbar / eingeschraenkt fliegbar / nicht fliegbar", optional Sicht/Basis grob).

Weg (keine neuen Server, keine Geheimnisse im Browser): Die Webapp oeffnet ein vorbefuelltes GitHub-Issue im Datenrepo
(Label 'feedback'); der Pilot bestaetigt mit einem Klick (eigenes GitHub-Konto). Die Pipeline liest die Issues (oeffentliche API,
im Workflow mit GITHUB_TOKEN) und schreibt sie nach feedback.json. Zeitstempel = Erstellzeit des Issues (nicht manipulierbar).
Titelformat:  FB platzrunde=moeglich sicht=5-8 basis=1500-3000
"""
import json
import os
import re
from datetime import timedelta

import net
from fwutil import iso, parse_iso

PR = {"moeglich", "eingeschraenkt", "nicht_moeglich"}
SICHT = {"<1", "1-2", "2-5", "5-8", ">8"}
BASIS = {"<500", "500-1000", "1000-1500", "1500-3000", ">3000"}


def parse_title(title):
    if not title.startswith("FB "):
        return None
    kv = dict(re.findall(r"(\w+)=(\S+)", title))
    if kv.get("platzrunde") not in PR:
        return None
    out = {"platzrunde": kv["platzrunde"]}
    if kv.get("sicht") in SICHT:
        out["sicht"] = kv["sicht"]
    if kv.get("basis") in BASIS:
        out["basis"] = kv["basis"]
    return out


def fetch(cfg, outdir, now):
    """Neue Rueckmeldungen holen, mit bestehender feedback.json vereinigen (30 Tage). Gibt die Liste zurueck."""
    p = os.path.join(outdir, "feedback.json")
    try:
        have = json.load(open(p, encoding="utf-8"))
    except Exception:  # noqa: BLE001
        have = []
    repo = cfg.get("feedback", {}).get("github_repo")
    if repo:
        hdr = {"Accept": "application/vnd.github+json"}
        if os.environ.get("GITHUB_TOKEN"):
            hdr["Authorization"] = "Bearer " + os.environ["GITHUB_TOKEN"]
        try:
            issues = net.get_json(f"https://api.github.com/repos/{repo}/issues?labels=feedback&state=all&per_page=50&sort=created&direction=desc",
                                  30, retries=2, source="feedback", headers=hdr)
            seen = {h["nr"] for h in have}
            for it in issues:
                if it.get("pull_request") or it["number"] in seen:
                    continue
                d = parse_title(it.get("title", ""))
                if d:
                    have.append({"nr": it["number"], "t": iso(parse_iso(it["created_at"])), **d})
        except Exception as e:  # noqa: BLE001
            net.log("Feedback-Abruf fehlgeschlagen:", e)
    cut = iso(now - timedelta(days=cfg.get("feedback", {}).get("aufbewahren_tage", 30)))
    have = sorted([h for h in have if h["t"] >= cut], key=lambda h: h["t"])
    with open(p, "w", encoding="utf-8") as f:
        json.dump(have, f, ensure_ascii=False)
    return have
