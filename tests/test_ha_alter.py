"""HA-Paket ha/flugwetter_alter.yaml: Sensor-Bug (nicht lesbar darf nie 'alles gut' heissen), Schwellen, alert-Umstellung."""
import json
import os
import re
from datetime import datetime, timedelta, timezone

import pytest

import fwconfig

yaml = pytest.importorskip("yaml")
jinja2 = pytest.importorskip("jinja2")

HERE = os.path.dirname(__file__)
PKG = os.path.join(HERE, "..", "ha", "flugwetter_alter.yaml")
STAND = "sensor.flugwetter_icon_d2_stand"
NOW = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(scope="module")
def pkg():
    with open(PKG, encoding="utf-8") as f:
        return yaml.safe_load(f)


def _tmpl(pkg, section, name):
    for e in pkg["template"]:
        for s in e.get(section, []):
            if s["name"] == name:
                return s["state"]
    raise KeyError(name)


def render(src, states, attrs=None):
    env = jinja2.Environment()
    def as_ts(v, default=None):
        try:
            return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
        except ValueError:
            if default is None:
                raise
            return default
    env.globals.update(states=lambda i: states.get(i, "unknown"), now=lambda: NOW, as_timestamp=as_ts,
                       state_attr=lambda i, a: (attrs or {}).get((i, a)))
    return env.from_string(src).render().strip()


def stand_vor(min_):
    return (NOW - timedelta(minutes=min_)).strftime("%Y-%m-%dT%H:%M:%SZ")


def alter(pkg, stand):
    return render(_tmpl(pkg, "sensor", "Flugwetter ICON-D2 Alter"), {STAND: stand})


@pytest.mark.parametrize("stand", ["unknown", "unavailable", "none", ""])
def test_nicht_lesbarer_stand_ist_999_nie_0(pkg, stand):
    assert alter(pkg, stand) == "999"


def test_alter_in_minuten(pkg):
    assert alter(pkg, stand_vor(100)) == "100"
    assert alter(pkg, stand_vor(0)) == "0"
    assert float(alter(pkg, "kaputt")) >= 180          # unlesbarer Zeitstempel zaehlt als sehr alt


def _bin(pkg, name, stand_min=None, stand="x", info=None, krit=None):
    st = {STAND: stand_vor(stand_min) if stand_min is not None else stand,
          "sensor.flugwetter_icon_d2_alter": alter(pkg, stand_vor(stand_min) if stand_min is not None else stand)}
    if info is not None:
        st["sensor.flugwetter_schwelle_info"] = str(info)
    if krit is not None:
        st["sensor.flugwetter_schwelle_kritisch"] = str(krit)
    return render(_tmpl(pkg, "binary_sensor", name), st) == "True"


@pytest.mark.parametrize("min_,info,krit", [(30, False, False), (94, False, False), (95, True, False), (179, True, False),
                                            (180, False, True), (400, False, True)])
def test_info_ab_95_kritisch_ab_180(pkg, min_, info, krit):
    assert _bin(pkg, "Flugwetter Daten Info", min_) is info
    assert _bin(pkg, "Flugwetter Daten Kritisch", min_) is krit


@pytest.mark.parametrize("stand", ["unavailable", "unknown"])
def test_unavailable_und_unknown_loesen_kritisch_aus(pkg, stand):
    assert _bin(pkg, "Flugwetter Daten Kritisch", stand=stand) is True
    assert _bin(pkg, "Flugwetter Daten Info", stand=stand) is False      # nicht doppelt melden


def test_schwellen_kommen_aus_der_rest_quelle(pkg):
    assert _bin(pkg, "Flugwetter Daten Info", 40, info=30, krit=60) is True
    assert _bin(pkg, "Flugwetter Daten Kritisch", 70, info=30, krit=60) is True


def test_standardschwellen_entsprechen_der_konfiguration(pkg):
    cfg = fwconfig.load()["betrieb"]
    txt = open(PKG, encoding="utf-8").read()
    assert re.search(r"'ha_info_min', (\d+)\)", txt).group(1) == str(cfg["ha_info_min"])
    assert re.search(r"'alter_veraltet_min', (\d+)\)", txt).group(1) == str(cfg["alter_veraltet_min"])
    assert cfg["ha_info_min"] == 95 and cfg["alter_veraltet_min"] == 180


def test_quellenstatus_sensor(pkg):
    src = _tmpl(pkg, "binary_sensor", "Flugwetter Quellen Ausfall")
    assert render(src, {"sensor.flugwetter_quellenstatus": "kritisch"}) == "True"
    for s in ("ok", "degradiert", "unknown", "unavailable"):
        assert render(src, {"sensor.flugwetter_quellenstatus": s}) == "False"


def test_alert_statt_automation_mit_entwarnung(pkg):
    assert "automation" not in pkg and "alert" in pkg
    a = pkg["alert"]
    assert {"flugwetter_daten_info", "flugwetter_daten_kritisch", "flugwetter_quellen_ausfall"} <= set(a)
    assert "done_message" in a["flugwetter_daten_kritisch"] and "done_message" in a["flugwetter_quellen_ausfall"]
    assert all(v["state"] == "on" and v["notifiers"] for v in a.values())


def test_kein_float_0_default(pkg):
    assert "float(0)" not in open(PKG, encoding="utf-8").read()


def test_zweiter_sensor_fuer_heartbeat(pkg):
    names = [s["name"] for r in pkg["rest"] for s in r["sensor"]]
    assert "Flugwetter Quellenstatus" in names
    hb = [s for r in pkg["rest"] for s in r["sensor"] if s["name"] == "Flugwetter Quellenstatus"][0]
    assert "heartbeat" in hb["value_template"] and "ausgefallen" in hb["json_attributes"]


def test_hinweis_wenn_eine_nebenquelle_fehlt(pkg):
    src = _tmpl(pkg, "binary_sensor", "Flugwetter Quellen Eingeschraenkt")
    assert render(src, {"sensor.flugwetter_quellenstatus": "degradiert"}) == "True"
    for s in ("ok", "kritisch", "unknown", "unavailable"):
        assert render(src, {"sensor.flugwetter_quellenstatus": s}) == "False"
    a = pkg["alert"]["flugwetter_quellen_eingeschraenkt"]
    assert a["repeat"] == 1440 and a["notifiers"]
    hb = [s for r in pkg["rest"] for s in r["sensor"] if s["name"] == "Flugwetter Quellenstatus"][0]
    assert "fehlend" in hb["json_attributes"]


def test_stand_ist_der_aelteste_eingang(pkg):
    sensor = next(s for r in pkg["rest"] for s in r["sensor"] if s["name"] == "Flugwetter ICON-D2 Stand")
    stand = lambda daten: jinja2.Environment().from_string(sensor["value_template"]).render(value_json=daten).strip()
    g = "2026-12-12T12:00:00Z"
    assert stand({"generated_at": g, "bewertung": {"om_stand": "2026-12-12T09:00Z"}}) == "2026-12-12T09:00Z"
    assert stand({"generated_at": g, "bewertung": {"om_stand": None}}) == g
    assert stand({}) == "unknown"
