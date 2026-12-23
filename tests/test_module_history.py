"""Графики и журнал модулей автоматики: app/module_history.py, app/boiler_history.py."""
import datetime as dt
import pathlib
import sqlite3

import pytest

from app import boiler_history as bh
from app import device_api, garage_modules, module_history
from app.module_kinds import KINDS

from tests.conftest import login
from tests.test_garage_modules import SENSOR, _form, _module, _state, _sync, garage, token  # noqa: F401 — фикстуры

CONFIG = KINDS["boiler"].defaults()


@pytest.fixture()
def clock(monkeypatch):
    """Время сервера, которое двигает тест."""
    class Clock(dt.datetime):
        now_ = dt.datetime.utcnow().replace(second=0, microsecond=0)

        @classmethod
        def utcnow(cls):
            return cls.now_
    fake = type("dt", (), {"datetime": Clock, "timedelta": dt.timedelta, "timezone": dt.timezone})
    monkeypatch.setattr(device_api, "dt", fake)
    monkeypatch.setattr(garage_modules, "dt", fake)
    return Clock


def _history(client, db, **period):
    return client.get(f"/garage-modules/{_module(db).id}/history", query_string=period).get_json()


def _texts(data):
    return [e["text"] for e in data["events"]]


def test_switches_and_alarms_are_logged(client, db, token, clock):  # noqa: F811
    client.post(f"/garage-modules/{_module(db).id}/settings", data=_form(pumps="1", pump2_name="Второй этаж"))
    _sync(client, token, state=_state(fan=0, pump_on=False, pumps=[False]))
    clock.now_ += dt.timedelta(seconds=20)
    _sync(client, token, state=_state(fan=2, pump_on=True, pumps=[True], alarms=["overheat"]))
    clock.now_ += dt.timedelta(seconds=20)
    _sync(client, token, state=_state(fan=0, pump_on=True, pumps=[False]))
    data = _history(client, db)
    assert _texts(data) == ["Калорифер: Норм", "Насос: вкл", "Второй этаж: вкл", "Перегрев теплоносителя",
                            "Калорифер: выкл", "Второй этаж: выкл", "Прошло: Перегрев теплоносителя"]
    assert [e["kind"] for e in data["events"]] == ["on", "on", "on", "alarm", "off", "off", "info"]
    assert len(data["times"]) == 1                             # точка в минуту, события — все


def test_firing_from_start_to_cooling(client, db, token, clock):  # noqa: F811
    started = clock.now_
    for t in [20] * 5 + list(range(20, 90, 2)) + [88, 90, 86, 88] * 10 + list(range(88, 50, -1)):
        _sync(client, token, state=_state(t, fan=0, pump_on=False))
        clock.now_ += dt.timedelta(minutes=1)
    data = _history(client, db)
    assert _texts(data) == ["Начало топки", "Выход на режим", "Котёл остывает"]
    start = data["events"][0]["at"] / 1000 - module_history.epoch(started)
    assert 4 * 60 <= start <= 6 * 60                           # с начала подъёма, а не когда стало ясно


def test_warming_a_sensor_by_hand_is_not_firing():
    recent = [(60 * i, {"t": t}) for i, t in enumerate((22, 22, 26, 31, 34, 33))]
    assert bh.next_phase(None, recent, CONFIG) is None


def test_lost_link_leaves_a_gap(client, db, token, clock):  # noqa: F811
    _sync(client, token, state=_state())
    clock.now_ += dt.timedelta(minutes=30)
    _sync(client, token, state=_state(), version="1.0.1")
    data = _history(client, db)
    assert _texts(data) == ["Связь пропала", "Связь появилась", "Прошивка 1.0.1"]
    assert data["charts"][0]["lines"][0]["values"] == [64.5, None, 64.5]


def test_only_the_asked_period(client, db, token, clock):  # noqa: F811
    for fan in (0, 1, 2, 3):
        _sync(client, token, state=_state(fan=fan))
        clock.now_ += dt.timedelta(minutes=1)
    whole = _history(client, db)
    assert len(whole["events"]) == 3 and not whole["empty"]
    moment = whole["events"][1]["at"]
    part = _history(client, db, **{"from": moment - 20000, "to": moment + 20000})
    assert part["times"] == [moment] and _texts(part) == ["Калорифер: Норм"]
    assert _history(client, db, **{"from": "x", "to": 5})["times"] == []


def test_older_than_a_week_is_dropped(client, app, db, token, clock):  # noqa: F811
    _sync(client, token, state=_state(fan=0))
    clock.now_ += dt.timedelta(seconds=60)
    _sync(client, token, state=_state(fan=1))
    clock.now_ += dt.timedelta(days=8)
    _sync(client, token, state=_state(fan=1))
    path = pathlib.Path(app.config["MODULE_HISTORY_FOLDER"]) / "history.db"
    with sqlite3.connect(path) as raw:
        assert raw.execute("SELECT COUNT(*) FROM sample").fetchone() == (1,)
        assert raw.execute("SELECT code FROM event WHERE code = 'fan'").fetchall() == []
    client.post(f"/garage-modules/{_module(db).id}/delete")    # номер модуля может достаться другому
    with sqlite3.connect(path) as raw:
        assert raw.execute("SELECT COUNT(*) FROM sample").fetchone() == raw.execute("SELECT COUNT(*) FROM event").fetchone() == (0,)


def test_week_is_averaged(app):
    samples = [(60 * i, {"v": i % 7}) for i in range(7 * 24 * 60)]
    times, (line,) = module_history.thin(samples, [lambda d: d["v"]], 7 * 24 * 3600)
    assert len(times) <= module_history.MAX_POINTS and None not in line and 2.9 < sum(line) / len(line) < 3.1


def test_pressure_chart(client, db, token, clock):  # noqa: F811
    client.post(f"/garage-modules/{_module(db).id}/settings",
                data=_form(pressure_sensors="2", flow_sensor="pulse", sensor1_id=SENSOR, sensor1_place="supply"))
    _sync(client, token, state=_state(ps=[0.8, None], dp=0.05, pump_on=True, flow=12.5))
    temps, bars, flow = _history(client, db)["charts"]
    assert [line["name"] for line in temps["lines"]] == ["Теплоноситель"]
    assert [(line["name"], line["values"]) for line in bars["lines"]] == [
        ("До фильтра", [0.8]), ("После фильтра", [None]), ("Перепад на фильтре", [0.05])]
    assert flow["unit"] == "л/мин" and flow["lines"][0]["values"] == [12.5]


def test_history_is_private_and_not_required(client, app, db, token):  # noqa: F811
    folder = pathlib.Path(app.config["MODULE_HISTORY_FOLDER"])
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "history.db").write_bytes(b"not a database" * 100)
    assert _sync(client, token, state=_state()).status_code == 200    # файл испорчен — обмен работает
    _sync(client, token, state=_state())
    assert len(_history(client, db)["times"]) == 1                    # и история начата заново
    url = f"/garage-modules/{_module(db).id}/history"
    login(client, "stranger", "pass12345")
    assert client.get(url).status_code == 403


def test_history_is_not_backed_up(monkeypatch):
    monkeypatch.syspath_prepend(str(pathlib.Path(__file__).resolve().parent.parent / "scripts"))
    import backup_offsite
    assert "module_history" not in backup_offsite.DATA_DIRS
