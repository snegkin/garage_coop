"""Погодный модуль: app/module_kinds.py (WEATHER), app/weather_history.py."""
import re

import pytest

from app import notifications, weather_history as wh
from app.models import GarageModule
from app.module_kinds import KINDS

from tests.conftest import login
from tests.test_garage_modules import _module, _pair, _sync, garage  # noqa: F401 — фикстура

WEATHER = KINDS["weather"]


def _state(**extra):
    return {"t": -3.4, "h": 81, "p": 997.5, "chip": "BME280", "alarms": [], **extra}


def _nm(**extra):
    return {"every": 10, "result": "ok", "ago": 60, "text": "OK", "command": "", "commands": 0, **extra}


def _form(**changes):
    values = {k: ("1" if v else "") if isinstance(v, bool) else str(v) for k, v in WEATHER.defaults().items()}
    return {**values, **changes}


@pytest.fixture()
def token(client, garage):  # noqa: F811
    login(client, "owner", "pass12345")
    page = client.post(f"/garage-modules/garage/{garage.id}/add", data={"kind": "weather"},
                       follow_redirects=True).get_data(as_text=True)
    code = re.search(r"user-select-all\">([A-Z0-9]{8})<", page).group(1)
    assert _pair(client, code, kind="boiler").status_code == 409
    return _pair(client, code, kind="weather").get_json()["token"]


def _page(client, db):
    return client.get(f"/garage-modules/{_module(db).id}/status").get_json()["html"]


def test_readings_and_page(client, db, garage, token):  # noqa: F811
    _sync(client, token, state=_state())
    page = _page(client, db)
    assert "-3,4 °C" in page and "81 %" in page and "748 мм рт. ст." in page and "narodmon" not in page
    full = client.get(f"/garages/{garage.id}?tab=modules").get_data(as_text=True)
    assert "/manual" not in full and "moduleSettings" in full        # управлять вручную нечем
    assert client.post(f"/garage-modules/{_module(db).id}/manual", data={"hours": "1"}).status_code == 404
    _sync(client, token, state=_state(chip="BMP280", h=None))
    assert "Влажность" not in _page(client, db)
    history = client.get(f"/garage-modules/{_module(db).id}/history").get_json()
    assert [c["unit"] for c in history["charts"]] == ["°C", "%", "мм рт. ст."]
    assert [c["from_zero"] for c in history["charts"]] == [True, True, False]


def test_narodmon_settings_and_result(client, db, token):
    url = f"/garage-modules/{_module(db).id}/settings"
    assert client.post(url, data=_form(narodmon="1", nm_every="4")).status_code == 400
    assert client.post(url, data=_form(narodmon="1", nm_every="5", nm_name="Гараж", t_zero="-0,5")).status_code == 200
    config = _sync(client, token, state=_state()).get_json()["config"]
    assert (config["narodmon"], config["nm_every"], config["nm_name"], config["t_zero"]) == (True, 5, "Гараж", -0.5)
    page = _page(client, db)
    assert "A0B1C2D3E4F5" in page and "ещё не отправлялось" in page
    _sync(client, token, state=_state(nm=_nm()))
    assert "показания приняты" in _page(client, db)
    _sync(client, token, state=_state(nm=_nm(result="error", text="<b>BAD</b>")))
    page = _page(client, db)
    assert "показания не приняты" in page and "<b>BAD" not in page


def test_narodmon_command_in_journal(client, db, token):
    _sync(client, token, state=_state(nm=_nm()))
    _sync(client, token, state=_state(nm=_nm(command="reboot=1", commands=1)))
    _sync(client, token, state=_state(nm=_nm(command="reboot=1", commands=1)))
    _sync(client, token, state=_state(nm=_nm()))                     # перезагрузился, счёт с нуля
    texts = [e["text"] for e in client.get(f"/garage-modules/{_module(db).id}/history").get_json()["events"]]
    assert [t for t in texts if "narodmon" in t] == ["Команда с narodmon.ru: reboot=1 — команды выключены"]
    assert "команды" not in wh.label("command", "reboot=1", {"nm_commands": True}, {})[0]


def test_lost_sensor_notifies(client, db, token, monkeypatch):
    sent = []
    monkeypatch.setattr(notifications, "after_commit", lambda _f, _user, _kind, subject, body, _url: sent.append((subject, body)))
    _sync(client, token, state=_state())
    _sync(client, token, state={"alarms": ["sensor"]})
    assert len(sent) == 1 and "датчик погоды не отвечает" in sent[0][0] and "теплоносител" not in sent[0][1]
    page = _page(client, db)
    assert "Датчик погоды не отвечает" in page and "—" in page


@pytest.mark.parametrize("junk", [{"nm": 5}, {"nm": {"every": "x", "ago": -1, "result": [], "text": 7, "commands": None}},
                                  {"t": "1", "h": 500, "p": [], "chip": {}, "alarms": 3}])
def test_junk(client, db, token, junk):
    client.post(f"/garage-modules/{_module(db).id}/settings", data=_form(narodmon="1"))
    assert _sync(client, token, state=_state(**junk)).status_code == 200
    assert _page(client, db)


def test_auto_update_any_time(client, db, token):
    from tests.test_garage_modules import _image
    from app.models import ModuleFirmware
    client.post(f"/garage-modules/{_module(db).id}/settings", data=_form(auto_update="1"))
    db.add(ModuleFirmware(kind="weather", version="1.1.0", size=1, image=_image("weather"), sha256="0" * 64))
    db.commit()
    assert _sync(client, token, state=_state()).get_json()["update"]["version"] == "1.1.0"


def test_guide(client, db, garage):  # noqa: F811
    login(client, "stranger", "pass12345")
    page = client.get("/garage-modules/build/weather").get_data(as_text=True)
    assert "BME280" in page and "SDA" in page and "не загрузил администратор" in page
    assert client.get("/garage-modules/build/weather/low.svg").status_code == 404


def test_pins_match_guide():
    import pathlib
    root = pathlib.Path(__file__).resolve().parent.parent
    source = (root / "firmware/modules/weather/main.cpp").read_text(encoding="utf-8")
    guide = (root / "app/templates/garage_modules/_build_weather.html").read_text(encoding="utf-8")
    sda, scl = re.search(r"PIN_SDA = (\d+), PIN_SCL = (\d+)", source).groups()
    assert f'"{sda}", "SDA (SDI)"' in guide and f'"{scl}", "SCL (SCK)"' in guide


def test_two_kinds_side_by_side(client, db, garage, token):  # noqa: F811
    client.post(f"/garage-modules/garage/{garage.id}/add", data={"kind": "boiler"})
    assert {m.kind for m in db.query(GarageModule)} == {"weather", "boiler"}
    page = client.get(f"/garages/{garage.id}?tab=modules").get_data(as_text=True)
    assert "/build/weather" in page and "/build/boiler?" in page


def test_sleeping_module_is_not_lost(client, db, token):
    import datetime as dt
    module = _module(db)

    def silent(minutes):
        db.expire_all()
        module.seen_at = dt.datetime.utcnow() - dt.timedelta(minutes=minutes)
        db.commit()

    _sync(client, token, state=_state(sleep=15, bat=3.92))
    silent(20)
    page = _page(client, db)
    assert "на связи" in page and "просыпается раз в 15 мин" in page and "3,92 В" in page
    _sync(client, token, state=_state(sleep=15, bat=3.91))
    silent(40)
    assert "нет связи" in _page(client, db)
    _sync(client, token, state=_state())                             # сон выключили
    silent(3)
    assert "нет связи" in _page(client, db)
    _sync(client, token, state=_state(sleep=15, bat=3.9))
    data = client.get(f"/garage-modules/{module.id}/history").get_json()
    # после 20 минут сна — ничего; время связи тест двигает назад, поэтому порядок не важен
    assert sorted(e["text"] for e in data["events"] if "вязь" in e["text"]) == ["Связь появилась"] * 2 + ["Связь пропала"] * 2
    assert [c["unit"] for c in data["charts"]][-1] == "В"


def test_rare_points_are_joined():
    from app import module_history as mh
    samples = [(at, {"t": 1}) for at in (0, 900, 1800, 7200)]
    get = [lambda d: d["t"]]
    assert mh.thin(samples, get, 7200)[1][0].count(None) == 3
    assert mh.thin(samples, get, 7200, 33 * 60)[1][0].count(None) == 1


def test_low_battery(client, db, token, monkeypatch):
    sent = []
    monkeypatch.setattr(notifications, "after_commit", lambda _f, _user, _kind, subject, body, _url: sent.append((subject, body)))
    _sync(client, token, state=_state(bat=3.35, alarms=["battery"]))
    assert "батарея садится" in sent[0][0] and sent[0][1] == "Напряжение батареи: 3,35 В."
    assert not WEATHER.is_idle(WEATHER.clean_state(_state(alarms=["battery"])))


def test_power_sources(client, db, token):
    from app.module_kinds import WEATHER_ADC_MAX
    url = f"/garage-modules/{_module(db).id}/settings"
    source = next(f for f in WEATHER.fields if f.key == "battery")
    top = {"liion": 5.0, "krona": 9.9, "lead": 14.8}                 # самое большое, что бывает; 5 — от USB
    for name, values in source.presets.items():
        assert top[name] / (1 + values["battery_top"] / values["battery_bottom"]) <= WEATHER_ADC_MAX, name
        form = _form(sleep="1", battery=name, **{k: str(v) for k, v in values.items()})
        assert client.post(url, data=form).status_code == 200, name
    assert client.post(url, data=_form(battery="lead", battery_low="12", battery_stop="12")).status_code == 400
    bad = client.post(url, data=_form(battery="lead", battery_low="12", battery_stop="11"))     # резисторы от 18650
    assert bad.status_code == 400 and "5.0 В" in bad.get_json()["error"]
    page = client.get(f"/garages/{_module(db).garage_id}?tab=modules").get_data(as_text=True)
    assert "data-presets=" in page and "&#34;lead&#34;" in page


def test_flat_battery(client, db, token):
    _sync(client, token, state=_state(sleep=15, bat=11.5, alarms=["battery_off"]))
    page = _page(client, db)
    assert "Батарея разряжена" in page and "11,50 В" in page
    assert not WEATHER.is_idle(WEATHER.clean_state(_state(alarms=["battery_off"])))
