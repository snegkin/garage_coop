"""Пульт: кнопки и команды (app/module_remote.py), экран у модулей."""
import datetime as dt
import re

import pytest

from app import module_remote
from app.models import GarageModule, ModuleButton, ModuleCommand
from app.module_kinds import KINDS

from tests.conftest import login
from tests.test_garage_modules import _module, _pair, _sync, garage  # noqa: F401 — фикстура

CODE = "560,1690,4500,9000:" + "3201010" * 5
STATE = {"alarms": [], "learning": 0}
BLE = {"on": True, "paired": True, "connected": True, "pairing": 0}


def _form(**changes):
    values = {k: ("1" if v else "") if isinstance(v, bool) else str(v) for k, v in KINDS["remote"].defaults().items()}
    return {**values, **changes}


@pytest.fixture()
def token(client, db, garage):  # noqa: F811
    login(client, "owner", "pass12345")
    page = client.post(f"/garage-modules/garage/{garage.id}/add", data={"kind": "remote"}, follow_redirects=True).get_data(as_text=True)
    token = _pair(client, re.search(r"user-select-all\">([A-Z0-9]{8})<", page).group(1), kind="remote").get_json()["token"]
    _sync(client, token, state=STATE, board="esp32")
    return token


@pytest.fixture()
def url(db, token):
    return f"/garage-modules/{_module(db).id}"


def _done(client, token, number, error="", result=None, **extra):
    item = {"id": number, "error": error, **({"result": result} if result else {})}
    return _sync(client, token, state=STATE, board="esp32", commands={"done": number, "results": [item]}, **extra).get_json()


def _record(client, token, url, name="Холод 24°", device="Кондиционер", code=CODE):
    assert client.post(f"{url}/buttons", data={"device": device, "name": name}).status_code == 200
    command = _sync(client, token, state=STATE).get_json()["commands"][-1]
    assert command["op"] == "learn"
    return _done(client, token, command["id"], result=code)


def test_record_and_press(client, db, token, url):
    assert "Записать кнопки" in client.get(f"{url}/status").get_json()["html"]
    answer = client.post(f"{url}/buttons", data={"device": " Кондиционер ", "name": "Холод  24°"}).get_json()
    assert "начнёт слушать" in answer["buttons_html"] and "не записана" not in answer["buttons_html"]
    command = _sync(client, token, state=STATE).get_json()["commands"][0]
    _sync(client, token, state={**STATE, "learning": command["id"]})
    assert "Нажмите кнопку на родном пульте" in client.get(f"{url}/status").get_json()["buttons_html"]
    assert "commands" not in _done(client, token, command["id"], result=CODE)
    button = db.query(ModuleButton).one()
    db.refresh(button)
    assert (button.device, button.name, button.code) == ("Кондиционер", "Холод 24°", CODE)

    page = client.post(f"{url}/press", data={"button": button.id}).get_json()["html"]
    assert "Холод 24°" in page and "передаётся модулю" in page
    sent = _sync(client, token, state=STATE).get_json()["commands"]
    assert [(c["op"], c["code"], c["name"]) for c in sent] == [("ir", CODE, "Холод 24°")] and sent[0]["id"] > command["id"]
    assert _sync(client, token, state=STATE).get_json()["commands"] == sent       # ответ потерялся — повторить
    assert "commands" not in _done(client, token, sent[0]["id"])
    assert "передаётся модулю" not in client.get(f"{url}/status").get_json()["html"]
    # номера не повторяются, даже когда очередь опустела: иначе модуль сочтёт команду уже выполненной
    client.post(f"{url}/press", data={"button": button.id})
    assert _sync(client, token, state=STATE).get_json()["commands"][0]["id"] > sent[0]["id"]


def test_press_expires(client, db, token, url):
    _record(client, token, url)
    button = db.query(ModuleButton).one()
    client.post(f"{url}/press", data={"button": button.id})
    db.query(ModuleCommand).one().created_at -= dt.timedelta(seconds=61)
    db.commit()
    assert "команда отменена" in client.get(f"{url}/status").get_json()["html"]
    assert "commands" not in _sync(client, token, state=STATE).get_json()
    assert db.query(ModuleCommand).count() == 0
    assert "команда отменена" in client.get(f"{url}/status").get_json()["html"]
    client.post(f"{url}/press", data={"button": button.id})
    assert "команда отменена" not in client.get(f"{url}/status").get_json()["html"]
    _module(db).seen_at -= dt.timedelta(minutes=5)
    db.commit()
    answer = client.post(f"{url}/press", data={"button": button.id})
    assert answer.status_code == 409 and "не на связи" in answer.get_json()["error"]
    assert client.post(f"{url}/buttons", data={"device": "а", "name": "б"}).status_code == 409
    assert db.query(ModuleButton).count() == 1


@pytest.mark.parametrize("error, code, text", [
    ("timeout", None, "Сигнала не было"), ("noise", None, "не разобрать"), ("", None, "не разобрать"),
    ("", "<b>", "не разобрать"), ("", "560:" + "g" * 20, "не разобрать"), ("", "560:" + "0" * 1300, "не разобрать")])
def test_record_failed(client, db, token, url, error, code, text):
    client.post(f"{url}/buttons", data={"device": "Телевизор", "name": "Питание"})
    number = _sync(client, token, state=STATE).get_json()["commands"][0]["id"]
    _done(client, token, number, error=error, result=code)
    answer = client.get(f"{url}/status").get_json()
    assert text in answer["buttons_html"] and "не записана" in answer["buttons_html"] and "/press" not in answer["html"]
    button = db.query(ModuleButton).one()
    assert button.code is None and client.post(f"{url}/press", data={"button": button.id}).status_code == 404


def test_rerecord_keeps_old_code_until_done(client, db, token, url):
    _record(client, token, url)
    button = db.query(ModuleButton).one()
    client.post(f"{url}/buttons/learn", data={"button": button.id})
    client.post(f"{url}/buttons/learn", data={"button": button.id})
    commands = _sync(client, token, state=STATE).get_json()["commands"]
    assert len(commands) == 1       # записывается одна кнопка за раз
    _done(client, token, commands[0]["id"], error="timeout")
    db.refresh(button)
    assert button.code == CODE


def test_rename_and_delete(client, db, token, url):
    _record(client, token, url)
    button = db.query(ModuleButton).one()
    assert client.post(f"{url}/buttons", data={"button": button.id, "device": "Кондиционер", "name": ""}).status_code == 400
    page = client.post(f"{url}/buttons", data={"button": button.id, "device": "Спальня", "name": "<i>"}).get_json()["html"]
    assert "Спальня" in page and "&lt;i&gt;" in page and "<i>" not in page
    client.post(f"{url}/press", data={"button": button.id})
    client.post(f"{url}/buttons/delete", data={"button": button.id})
    assert not db.query(ModuleButton).count() and not db.query(ModuleCommand).count()


def test_queue_limit(client, db, token, url):
    _record(client, token, url)
    button = db.query(ModuleButton).one()
    answers = [client.post(f"{url}/press", data={"button": button.id}).status_code for _i in range(module_remote.MAX_QUEUE + 1)]
    assert answers == [200] * module_remote.MAX_QUEUE + [409]
    ids = [c["id"] for c in _sync(client, token, state=STATE).get_json()["commands"]]
    assert ids == sorted(ids) and len(ids) == module_remote.MAX_QUEUE
    assert [c["id"] for c in _done(client, token, ids[3])["commands"]] == ids[4:]


def test_bluetooth(client, db, token, url):
    page = client.get(f"/garages/{_module(db).garage_id}?tab=modules").get_data(as_text=True)
    assert 'name="bluetooth"' in page and "Bluetooth:" not in page
    _sync(client, token, state={**STATE, "ble": BLE})
    page = client.get(f"{url}/status").get_json()["html"]
    assert all(f'data-key="{key}"' in page for key in module_remote.KEYS)
    client.post(f"{url}/press", data={"key": "volume_up"})
    command = _sync(client, token, state=STATE).get_json()["commands"][0]
    assert (command["op"], command["page"], command["usage"]) == ("key", 12, 0xE9)
    _done(client, token, command["id"], error="ble")
    _sync(client, token, state={**STATE, "ble": {**BLE, "connected": False}})
    page = client.get(f"{url}/status").get_json()["html"]
    assert "не подключён по Bluetooth" in page and "выключен или далеко" in page and "data-key" not in page
    assert client.post(f"{url}/press", data={"key": "sudo"}).status_code == 404
    for op in ("pair", "forget"):
        client.post(f"{url}/bluetooth/{op}")
        command = _sync(client, token, state=STATE).get_json()["commands"][0]
        assert command["op"] == op
        _done(client, token, command["id"])
    _sync(client, token, state={**STATE, "ble": {**BLE, "pairing": 90}})
    assert "«Garage remote»" in client.get(f"{url}/status").get_json()["html"]


def test_no_bluetooth_on_s2(client, db, token, url):
    client.post(f"{url}/settings", data=_form(bluetooth="1"))
    _sync(client, token, state=STATE, board="s2mini")
    assert 'name="bluetooth"' not in client.get(f"/garages/{_module(db).garage_id}?tab=modules").get_data(as_text=True)
    form = {k: v for k, v in _form().items() if k not in ("bluetooth", "ble_name")}
    assert client.post(f"{url}/settings", data=form).status_code == 200
    assert _sync(client, token, state=STATE, board="s2mini").get_json()["config"]["bluetooth"] is False


def test_only_owner_presses(client, db, token, url):
    _record(client, token, url)
    button = db.query(ModuleButton).one().id
    client.post("/auth/logout")
    client.get("/auth/logout")
    login(client, "chair", "pass12345")
    for path in ("press", "buttons", "buttons/learn", "buttons/delete", "bluetooth/pair"):
        assert client.post(f"{url}/{path}", data={"button": button}).status_code == 403, path


def test_foreign_button_and_other_kinds(client, db, garage, token, url):  # noqa: F811
    _record(client, token, url)
    button = db.query(ModuleButton).one()
    first = button.module_id
    for kind in ("remote", "boiler"):
        client.post(f"/garage-modules/garage/{garage.id}/add", data={"kind": kind})
    others = {m.kind: m.id for m in db.query(GarageModule).filter(GarageModule.id != first)}
    db.query(GarageModule).update({"seen_at": dt.datetime.utcnow()})
    db.commit()
    for other in others.values():
        assert client.post(f"/garage-modules/{other}/press", data={"button": button.id}).status_code == 404
    client.post(f"{url}/delete")
    assert not db.query(ModuleButton).count()


def test_broken_report_is_ignored(client, db, token, url):
    _record(client, token, url)
    for commands in ("x", {"done": "5"}, {"done": 1, "results": [None, {"id": "a"}, {"id": 1, "error": {}}]}, {"results": 3}):
        assert _sync(client, token, state={**STATE, "ble": "x", "learning": "y"}, commands=commands).status_code == 200


def test_poll_is_faster(client, db, token, url):
    _module(db).viewed_at = None
    db.commit()
    assert _sync(client, token, state=STATE).get_json()["poll"] == 10
    client.get(f"{url}/status")
    assert _sync(client, token, state=STATE).get_json()["poll"] == 1


def test_screen_settings(client, db, token, url):
    assert client.post(f"{url}/settings", data=_form(display="ssd1306_spi", display_off="10", display_flip="1")).status_code == 200
    config = _sync(client, token, state=STATE).get_json()["config"]
    assert (config["display"], config["display_off"], config["display_flip"]) == ("ssd1306_spi", 10, True)
    assert client.post(f"{url}/settings", data=_form(display="tv")).status_code == 400
    boiler = KINDS["boiler"]
    form = {k: ("1" if v else "") if isinstance(v, bool) else str(v) for k, v in boiler.defaults().items()}
    values, error = boiler.parse_form({**form, "display": "sh1106_i2c"}, boiler.defaults(), "c6")
    assert error is None and values["display"] == "none"        # выводы экрана там заняты реле
