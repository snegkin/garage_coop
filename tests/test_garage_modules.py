"""
Автоматика гаражей: вкладка у гаража (app/garage_modules.py), API модуля
(app/device_api.py), настройки видов (app/module_kinds.py), прошивки.
"""
import datetime as dt
import io
import json
import re

import pytest

from app.i18n import TRANSLATIONS
from app.models import AuditLog, Cooperative, GarageModule, ModuleFirmware, RoleEnum
from app.module_kinds import KINDS

from tests.conftest import login, make_garage, make_ownership, make_person, make_user

SENSOR = "28ff641e8216c3a1"


@pytest.fixture()
def garage(db):
    db.add(Cooperative(full_name="ГСК «Тест»", inn="7610037501", kpp="761001001", ogrn="1027600000000",
                       disabled_features="+garage_modules"))
    garage = make_garage(db, "7")
    owner = make_person(db, "Хозяин Гаража")
    make_ownership(db, garage, owner)
    make_user(db, "owner", "pass12345", person=owner)
    make_user(db, "stranger", "pass12345", person=make_person(db, "Чужой Человек"))
    make_user(db, "chair", "pass12345", role=RoleEnum.CHAIRMAN, person=make_person(db, "Председатель Тест"))
    make_user(db, "admin2", "pass12345", role=RoleEnum.CHAIRMAN, person=make_person(db, "Админ Тест"), is_admin=True)
    db.commit()
    return garage


def _add(client, garage):
    """Добавить модуль, вернуть его код привязки со страницы."""
    page = client.post(f"/garage-modules/garage/{garage.id}/add", data={"kind": "boiler"},
                       follow_redirects=True).get_data(as_text=True)
    return re.search(r"user-select-all\">([A-Z0-9]{8})<", page).group(1)


def _pair(client, code, kind="boiler", version="1.0.0"):
    return client.post("/device-api/pair", json={"code": code, "uid": "a0b1c2d3e4f5", "kind": kind, "version": version})


def _sync(client, token, **data):
    body = {"version": "1.0.0", "config_rev": 0, "rssi": -60, "state": {}, **data}
    return client.post("/device-api/sync", json=body, headers={"Authorization": f"Bearer {token}"})


def _state(t=64.5, **extra):
    return {"t": t, "fan": 1, "rate": 1.5, "pump_on": True, "alarms": [], "sensors": [{"id": SENSOR, "t": t}], **extra}


@pytest.fixture()
def token(client, garage):
    login(client, "owner", "pass12345")
    return _pair(client, _add(client, garage)).get_json()["token"]


def _form(**changes):
    values = {k: ("1" if v else "") if isinstance(v, bool) else str(v) for k, v in KINDS["boiler"].defaults().items()}
    return {**values, **changes}


def _module(db):
    module = db.query(GarageModule).one()
    db.refresh(module)
    return module


def test_section_off_by_default(client, db, garage):
    db.query(Cooperative).one().disabled_features = None
    db.commit()
    login(client, "owner", "pass12345")
    assert "tab=modules" not in client.get(f"/garages/{garage.id}").get_data(as_text=True)
    assert client.post("/device-api/pair", json={}).status_code == 404


def test_only_owner_and_admin_see_and_control(client, db, garage, token):
    module_id = _module(db).id
    urls = [("get", f"/garage-modules/{module_id}/status"), ("post", f"/garage-modules/{module_id}/settings"),
            ("post", f"/garage-modules/{module_id}/manual"), ("post", f"/garage-modules/{module_id}/code"),
            ("post", f"/garage-modules/{module_id}/update"), ("post", f"/garage-modules/{module_id}/delete"),
            ("post", f"/garage-modules/garage/{garage.id}/add")]
    for username in ("stranger", "chair"):
        client.get("/auth/logout")
        client.post("/auth/logout")
        login(client, username, "pass12345")
        for method, url in urls:
            assert getattr(client, method)(url).status_code == 403, (username, url)
    assert "tab=modules" not in client.get(f"/garages/{garage.id}?tab=modules").get_data(as_text=True)
    client.post("/auth/logout")
    client.get("/auth/logout")
    login(client, "admin2", "pass12345")
    assert client.get(f"/garage-modules/{module_id}/status").status_code == 200


def test_pairing_code_is_one_time(client, db, garage):
    login(client, "owner", "pass12345")
    code = _add(client, garage)
    assert code not in (_module(db).pair_code_hash or "")
    assert _pair(client, "WRONGCOD").status_code == 403
    assert _pair(client, "").status_code == 403
    assert _pair(client, code, kind="gate").status_code == 409
    answer = _pair(client, code.lower())
    assert answer.status_code == 200
    assert answer.get_json()["token"] not in _module(db).token_hash
    assert _pair(client, code).status_code == 403
    page = client.get(f"/garages/{garage.id}?tab=modules").get_data(as_text=True)
    assert code not in page


def test_pairing_shows_cyrillic_address(client, garage):
    site = "https://" + "гм-восход.рф".encode("idna").decode()
    client.post("/auth/login", data={"username": "owner", "password": "pass12345"}, base_url=site)
    client.post(f"/garage-modules/garage/{garage.id}/add", data={"kind": "boiler"}, base_url=site)
    page = client.get(f"/garages/{garage.id}?tab=modules", base_url=site).get_data(as_text=True)
    assert "адрес сайта гм-восход.рф и код" in page


def test_expired_code(client, db, garage):
    login(client, "owner", "pass12345")
    code = _add(client, garage)
    _module(db).pair_expires_at = dt.datetime.utcnow() - dt.timedelta(minutes=1)
    db.commit()
    assert _pair(client, code).status_code == 403


def test_new_code_replaces_board_only_after_pairing(client, db, garage, token):
    client.post(f"/garage-modules/{_module(db).id}/code")
    assert _sync(client, token).status_code == 200
    page = client.get(f"/garages/{garage.id}?tab=modules").get_data(as_text=True)
    code = re.search(r"user-select-all\">([A-Z0-9]{8})<", page).group(1)
    fresh = _pair(client, code).get_json()["token"]
    assert _sync(client, token).status_code == 401
    assert _sync(client, fresh).status_code == 200


def test_sync_needs_token(client, garage):
    assert client.post("/device-api/sync", json={}).status_code == 401
    assert _sync(client, "nope").status_code == 401


def test_config_goes_once_until_changed(client, db, token):
    answer = _sync(client, token).get_json()
    assert answer["config"]["speeds"] == 3
    assert [answer["config"][f"stage{i}_on"] for i in (1, 2, 3)] == [60, 75, 100]
    assert answer["poll"] == 20
    rev = answer["config_rev"]
    assert "config" not in _sync(client, token, config_rev=rev).get_json()

    module = _module(db)
    saved = client.post(f"/garage-modules/{module.id}/settings",
                        data=_form(stage1_on="62,5", speeds="4", stage4_name="Турбо", module_name="Котёл у ворот"))
    assert saved.status_code == 200
    assert "не дошли" in saved.get_json()["html"]
    assert "Турбо" in saved.get_json()["manual_html"]
    answer = _sync(client, token, config_rev=rev).get_json()
    assert answer["config"]["stage1_on"] == 62.5 and answer["config"]["speeds"] == 4
    _sync(client, token, config_rev=answer["config_rev"], state=_state())
    status = client.get(f"/garage-modules/{module.id}/status").get_json()["html"]
    assert "не дошли" not in status and "64,5" in status and "1,5 °C/мин" in status
    # то же самое ещё раз — новой версии настроек нет
    client.post(f"/garage-modules/{module.id}/settings", data=_form(stage1_on="62,5", speeds="4", stage4_name="Турбо"))
    assert _module(db).config_rev == answer["config_rev"]


@pytest.mark.parametrize("bad", [
    {"stage2_on": "61"},                       # меньше гистерезиса от первой
    {"stage2_on": "50"}, {"overheat": "130"}, {"stage1_on": "горячо"}, {"stage1_on": "nan"}, {"speeds": "0"},
    {"speeds": "6"}, {"lead": "-1"}, {"rate_fast": "0,4"}, {"runaway_hold": "9999"}, {"fail_stage": "6"}, {"frost": "15", "pump_target": "20"},
])
def test_bad_settings_are_refused(client, db, token, bad):
    module = _module(db)
    answer = client.post(f"/garage-modules/{module.id}/settings", data=_form(**bad))
    assert answer.status_code == 400 and answer.get_json()["error"]
    assert _module(db).config_rev == 1


def test_heater_and_radiator_sensors(client, db, token):
    module = _module(db)
    url = f"/garage-modules/{module.id}/settings"
    inlet, outlet = "28ff641e8216c3a2", "28ff641e8216c3a3"
    tank = "28ff641e8216c3a4"
    same = client.post(url, data=_form(sensors="2", sensor1_id=SENSOR, sensor2_id=SENSOR))
    assert same.status_code == 400 and "в двух местах" in same.get_json()["error"]
    two = client.post(url, data=_form(sensors="2", sensor1_id=SENSOR, sensor1_place="heater_in", sensor2_id=inlet))
    assert two.status_code == 400 and "только один" in two.get_json()["error"]
    for bad in ({"sensors": "9"}, {"sensors": "0"}, {"sensor1_place": "roof"}):
        assert client.post(url, data=_form(**bad)).status_code == 400
    # места первых датчиков уже предложены; четвёртый в счёт не входит
    assert client.post(url, data=_form(sensors="4", sensor1_id=SENSOR, sensor2_id=inlet, sensor3_id=outlet,
                                       sensor4_id=tank, sensor4_place="other", sensor4_name="Дымоход",
                                       sensor5_id=SENSOR)).status_code == 200
    config = _sync(client, token).get_json()["config"]
    assert (config["sensor2_id"], config["sensor2_place"], config["heater_min"]) == (inlet, "heater_in", 40)
    sensors = [{"id": SENSOR, "t": 82}, {"id": inlet, "t": 31.5}, {"id": outlet, "t": 24},
               {"id": tank, "t": 61}]
    _sync(client, token, state=_state(82, fan=0, fan_wait=True, alarms=["no_flow"], sensors=sensors))
    page = client.get(f"/garage-modules/{module.id}/status").get_json()["html"]
    for text in ("Вход калорифера", "31,5", "Выход калорифера", "24,0", "Дымоход", "61,0", "ждёт горячей воды", "не доходит"):
        assert text in page
    assert "радиаторов" not in page
    assert page.count("31,5") == 1 and "is-flowing" not in page  # на схеме, без повтора в списке; тепло не идёт
    # настройки целиком лежат в одной строке NVS, а она не длиннее 4000 байт
    full = {**config, **{f"sensor{i}_name": "Ж" * 20 for i in range(1, 9)}, **{f"sensor{i}_id": SENSOR for i in range(1, 9)},
            **{f"stage{i}_name": "Ж" * 20 for i in range(1, 6)}, **{f"pump{i}_name": "Ж" * 20 for i in range(2, 5)}}
    assert len(json.dumps(full, ensure_ascii=False).encode()) < 3800


def test_radiators_and_extra_pumps(client, db, token):
    module = _module(db)
    url = f"/garage-modules/{module.id}"
    supply = "28ff641e8216c3a2"
    # пороги скоростей без калорифера не важны
    saved = client.post(f"{url}/settings", data=_form(heating="radiators", pumps="2", pump2_name="Второй этаж", stage2_on="61",
                                                      pump3_place="other", pump3_on="70", sensors="2", sensor1_id=SENSOR,
                                                      sensor2_id=supply, sensor2_place="rad_in"))
    assert saved.status_code == 200
    manual = saved.get_json()["manual_html"]
    assert "Второй этаж" in manual and 'name="pump3"' in manual and 'name="pump4"' not in manual and 'name="fan"' not in manual
    config = _sync(client, token).get_json()["config"]
    assert (config["heating"], config["pumps"], config["pump3_on"], config["pump3_place"]) == ("radiators", 2, 70, "other")
    sensors = [{"id": SENSOR, "t": 64.5}, {"id": supply, "t": 58.3}]
    _sync(client, token, state=_state(fan=0, pumps=[True, False, True, "x"], sensors=sensors))
    assert json.loads(_module(db).state)["pumps"] == [True, False, True]
    page = client.get(f"{url}/status").get_json()["html"]
    assert "Батареи" in page and page.count("58,3") == 1 and "Калорифер" not in page and "is-flowing" in page
    client.post(f"{url}/manual", data={"hours": "1", "fan": "2", "pump2": "0", "pump4": "1"})
    assert _sync(client, token).get_json()["manual"].items() >= {"fan": -1, "pump": -1, "pump2": 0, "pump3": -1}.items()
    # смешанная схема, прошивка ещё старая — о насосах не знает
    assert client.post(f"{url}/settings", data=_form(heating="both", pumps="3", stage2_on="61")).status_code == 400
    assert client.post(f"{url}/settings", data=_form(heating="both", pumps="3")).status_code == 200
    _sync(client, token, state=_state())
    page = client.get(f"{url}/status").get_json()["html"]
    assert "Батареи" in page and "Калорифер" in page and "Насос 4" in page
    for bad in ({"pumps": "4"}, {"heating": "stove"}, {"pumps": "1", "pump2_place": "roof"}):
        assert client.post(f"{url}/settings", data=_form(**bad)).status_code == 400


def test_pressure_and_flow_sensors(client, db, token):
    module = _module(db)
    url = f"/garage-modules/{module.id}"
    page = client.get(f"{url}/status").get_json()["html"]
    on = {"pressure_sensors": "1", "press1_place": "system", "flow_sensor": "pulse"}
    for bad in ({"pressure_low": "1,5"}, {"pressure_high": "6"}, {"press1_max": "0"}, {"pressure_sensors": "4"},
                {"pressure_sensors": "2", "press1_place": "filter_in", "press2_place": "filter_in"}, {"flow_sensor": "laser"}):
        assert client.post(f"{url}/settings", data=_form(**{**on, **bad})).status_code == 400
    _sync(client, token, state=_state())
    page = client.get(f"{url}/status").get_json()["html"]
    assert "Давление" not in page and "проток" not in page.lower()          # датчиков нет — и на схеме их нет
    assert client.post(f"{url}/settings", data=_form(**on)).status_code == 200
    _sync(client, token, state=_state(ps=[0.84], flow=12.34, flowing=True))
    page = client.get(f"{url}/status").get_json()["html"]
    assert "0,84 бар" in page and "12,3 л/мин" in page and "is-flowing" in page
    client.post(f"{url}/settings", data=_form(**{**on, "flow_sensor": "contact"}))
    _sync(client, token, state=_state(ps=[1e9, "x"], flow="много", flowing=False, alarms=["stalled", "pressure_low"]))
    page = client.get(f"{url}/status").get_json()["html"]
    assert "протока нет" in page and "возможна утечка" in page and "is-flowing" not in page and "бар" not in page
    assert "text-danger\">64,5" not in page
    # старая прошивка датчиков не знает
    _sync(client, token, state=_state())
    assert "Проток —" in client.get(f"{url}/status").get_json()["html"]


def test_settings_form(client, db, token):
    """Числа — числовыми полями, списки — строками с «+» и «−»; под тосол порог ниже нуля."""
    module = _module(db)
    url = f"/garage-modules/{module.id}"
    kind = KINDS["boiler"]
    for count in (f for f in kind.fields if f.type == "count"):
        assert count.add and len(kind.rows(count)) == count.max and all(kind.rows(count)), count.key
    assert client.post(f"{url}/settings", data=_form(frost="-25", sensors="2")).status_code == 200
    assert client.post(f"{url}/settings", data=_form(frost="-41")).status_code == 400
    db.expire_all()
    assert json.loads(_module(db).config)["frost"] == -25
    for raw in ("2,5", "2.5"):
        client.post(f"{url}/settings", data=_form(frost="-25", sensors="2", fan_hyst=raw))
        db.expire_all()
        assert json.loads(_module(db).config)["fan_hyst"] == 2.5
    page = client.get(f"/garages/{module.garage_id}?tab=modules").get_data(as_text=True)
    assert f'data-bs-target="#moduleSettings{module.id}"' in page and f'id="moduleSettings{module.id}"' in page
    frost = re.search(r'<input[^>]*name="frost"[^>]*>', page).group(0)
    assert 'type="number"' not in page.split('/settings"')[1].split("</form>")[0]   # нужны и запятая, и точка
    assert 'value="-25"' in frost and "inputmode" not in frost              # у этой клавиатуры iPhone нет минуса
    shown = [m for m in re.findall(r'data-row (hidden)?', page.split('name="sensors"')[1].split("data-row-add")[0])]
    assert shown == ["", ""] + ["hidden"] * 6
    names = re.findall(r'name="(\w+)"', page.split('/settings"')[1].split("</form>")[0])
    assert sorted(names) == sorted([*kind.defaults(), "module_name"])        # каждое поле ровно один раз


def test_filter_clogging(client, db, token):
    module = _module(db)
    url = f"/garage-modules/{module.id}"
    form = _form(pressure_sensors="3")
    assert client.post(f"{url}/settings", data=form).status_code == 200
    _sync(client, token, state=_state(ps=[0.84, 0.71, 0.93], pump_on=True))
    page = client.get(f"{url}/status").get_json()["html"]
    assert "0,84" in page and "0,71" in page and "0,93 бар" in page and "Δ — бар" in page and "запомнить" not in page
    client.post(f"{url}/filter-clean")                                      # перепад ещё не измерен
    db.expire_all()
    assert "filter_clean" not in _module(db).config or json.loads(_module(db).config)["filter_clean"] == 0

    _sync(client, token, state=_state(ps=[0.84, 0.71, None], dp=0.052, pump_on=True))
    page = client.get(f"{url}/status").get_json()["html"]
    assert "Δ 0,05 бар" in page and "Фильтр чистый — запомнить" in page
    db.expire_all()
    rev = _module(db).config_rev
    data = client.post(f"{url}/filter-clean").get_json()
    assert data["values"] == {"filter_clean": "0,052"} and "запомнить" not in data["html"]
    db.expire_all()
    assert json.loads(_module(db).config)["filter_clean"] == 0.052 and _module(db).config_rev == rev + 1
    assert client.post(f"{url}/filter-clean").get_json()["values"] == {}     # второй раз — не перезаписать

    _sync(client, token, state=_state(ps=[0.84, 0.6, 0.93], dp=0.2, pump_on=True, alarms=["filter"]))
    page = client.get(f"{url}/status").get_json()["html"]
    assert "пора чистить" in page and "Δ 0,20 бар" in page and 'text-danger">64,5' not in page
    login(client, "stranger", "pass12345")
    assert client.post(f"{url}/filter-clean").status_code == 403


def test_unplaced_sensors_are_shown_by_number(client, db, token):
    """Датчики одной партии отличаются началом номера, а не концом."""
    module = _module(db)
    first, second = "28044b5704e13c37", "2867cc5704e13c37"
    sensors = [{"id": first, "t": 24.1}, {"id": second, "t": 31.5}]
    _sync(client, token, state=_state(31.5, sensors=sensors))
    page = client.get(f"/garage-modules/{module.id}/status").get_json()["html"]
    for text in ("Датчик 044b57", "24,1", "Датчик 67cc57", "31,5"):
        assert text in page
    page = client.get(f"/garages/{module.garage_id}?tab=modules").get_data(as_text=True)
    assert "044b57 — 24,1 °C" in page and "67cc57 — 31,5 °C" in page
    client.post(f"/garage-modules/{module.id}/settings", data=_form(sensors="1", sensor1_id=first, sensor1_place="heater_out"))
    page = client.get(f"/garage-modules/{module.id}/status").get_json()["html"]
    assert "Выход калорифера" in page and "Датчик 044b57" not in page and "Датчик 67cc57" in page


def test_open_page_makes_device_poll_faster(client, db, token):
    client.get(f"/garage-modules/{_module(db).id}/status")
    assert _sync(client, token).get_json()["poll"] == 3


def test_manual_mode_expires(client, db, token):
    module = _module(db)
    url = f"/garage-modules/{module.id}/manual"
    assert _sync(client, token).get_json()["manual"] == {"left": 0}
    client.post(url, data={"fan": "2", "pump": "", "hours": "4"})
    manual = _sync(client, token).get_json()["manual"]
    assert (manual["fan"], manual["pump"]) == (2, -1) and 14390 <= manual["left"] <= 14400
    client.post(url, data={"fan": "9", "pump": "", "hours": "4"})  # такой скорости нет
    assert _sync(client, token).get_json()["manual"] == {"left": 0}
    client.post(url, data={"fan": "0", "pump": "0", "hours": "1"})
    _module(db).manual_until = dt.datetime.utcnow() - dt.timedelta(seconds=1)
    db.commit()
    assert _sync(client, token).get_json()["manual"] == {"left": 0}


def test_garbage_from_device_does_not_break_page(client, db, garage, token):
    state = {"t": "<b>", "fan": 99, "rate": "x", "pump_on": 1, "alarms": ["nope", 5], "manual": 1,
             "sensors": [{"id": "<script>", "t": 5}, 7, {"id": SENSOR, "t": 1e9}]}
    assert _sync(client, token, state=state, rssi="x", config_rev="y", version=5).status_code == 200
    assert _sync(client, token, state=[1]).status_code == 200
    assert client.post("/device-api/sync", data=b"\xff", headers={"Authorization": f"Bearer {token}"}).status_code == 200
    saved = json.loads(_module(db).state)
    assert saved["t"] is None and saved["rate"] is None and saved["fan"] == 0 and saved["alarms"] == []
    assert saved["sensors"] == [{"id": SENSOR, "t": None}]
    assert client.get(f"/garages/{garage.id}?tab=modules").status_code == 200


def test_alarm_notifies_owner_once(client, db, token, monkeypatch):
    from app import notifications
    sent = []
    monkeypatch.setattr(notifications, "_deliver", lambda user, event, subject, body, url=None, back_url=None:
                        sent.append((user.username, subject, body, url)))
    _sync(client, token, state=_state(80))
    assert sent == []
    for _i in range(3):
        _sync(client, token, state=_state(101.5, alarms=["overheat"]))
    assert len(sent) == 1
    username, subject, body, url = sent[0]
    assert username == "owner" and "№7" in subject and "перегрев" in subject and "101,5" in body
    assert url.endswith("?tab=modules")
    _sync(client, token, state=_state(96))                             # отпустило и снова
    _sync(client, token, state=_state(100, alarms=["overheat"]))
    assert len(sent) == 1
    _sync(client, token, state={**_state(), "t": None, "alarms": ["sensor"]})  # другая авария
    assert len(sent) == 2


def _image(kind="boiler", version="1.1.0", chip=2, board=""):
    head = bytes([0xE9, 5, 2, 0x2F]) + b"\0" * 8 + chip.to_bytes(2, "little")
    return head + b"\0" * 2000 + f"GARAGE-MODULE|{kind}|{version}|{board and board + '|'}".encode() + b"\0" * 100


def _upload(client, data):
    return client.post("/garage-modules/firmware/", data={"file": (io.BytesIO(data), "firmware.bin")},
                       follow_redirects=True).get_data(as_text=True)


def test_firmware_library_is_admin_only(client, db, garage):
    login(client, "chair", "pass12345")
    assert client.get("/garage-modules/firmware/").status_code == 302
    client.post("/garage-modules/firmware/", data={"file": (io.BytesIO(_image()), "firmware.bin")})
    assert db.query(ModuleFirmware).count() == 0


def test_firmware_upload_checks_image(client, db, garage):
    login(client, "admin2", "pass12345")
    for bad in (b"", b"text" * 1000, _image(chip=0), _image(kind="unknown"),
                _image() + _image(version="2.0.0")):
        assert "это не прошивка модуля" in _upload(client, bad)
    assert "Загружено прошивок: 1" in _upload(client, _image())
    assert "уже загружена" in _upload(client, _image())
    row = db.query(ModuleFirmware).one()
    assert (row.kind, row.version) == ("boiler", "1.1.0")
    client.post("/garage-modules/firmware/", data={"file": (io.BytesIO(_image(version="1.1.1")), "firmware.bin"),
                                                   "notes": "Батареи\r\nНасосы"})
    second = db.query(ModuleFirmware).filter_by(version="1.1.1").one()
    assert second.notes.splitlines() == ["Батареи", "Насосы"]
    client.post(f"/garage-modules/firmware/{second.id}/delete")
    client.post(f"/garage-modules/firmware/{row.id}/delete")
    assert db.query(ModuleFirmware).count() == 0


def _add_firmware(db, version="1.1.0"):
    import hashlib
    data = _image(version=version)
    row = ModuleFirmware(kind="boiler", version=version, size=len(data), image=data, sha256=hashlib.sha256(data).hexdigest())
    db.add(row)
    db.commit()
    return row


def test_update_only_when_owner_asks(client, db, token):
    row = _add_firmware(db)
    _add_firmware(db, "1.0.0")
    module = _module(db)
    headers = {"Authorization": f"Bearer {token}"}
    assert "update" not in _sync(client, token).get_json()
    assert client.get(f"/device-api/firmware/{row.id}", headers=headers).status_code == 404
    assert "обновить до 1.1.0" in client.get(f"/garage-modules/{module.id}/status").get_json()["html"]
    client.post(f"/garage-modules/{module.id}/update")
    offer = _sync(client, token).get_json()["update"]
    assert offer["sha256"] == row.sha256
    assert client.get(offer["path"]).status_code == 401
    assert client.get(offer["path"], headers=headers).data == _image()
    html = client.get(f"/garage-modules/{module.id}/status").get_json()["html"]
    assert "обновляется" in html
    assert "update" not in _sync(client, token, version="1.1.0").get_json()
    html = client.get(f"/garage-modules/{module.id}/status").get_json()["html"]
    assert "прошивка 1.1.0" in html and "обновить" not in html and "не прошло" not in html


@pytest.mark.parametrize("downloaded, error", [(True, ""), (False, "download 500")])
def test_failed_update_is_not_repeated(client, db, token, downloaded, error):
    """Модуль откатился или не смог скачать — не предлагать по кругу."""
    _add_firmware(db)
    module = _module(db)
    client.post(f"/garage-modules/{module.id}/update")
    offer = _sync(client, token).get_json()["update"]
    if downloaded:
        client.get(offer["path"], headers={"Authorization": f"Bearer {token}"})
    assert "update" not in _sync(client, token, update_error=error).get_json()
    assert "не прошло" in client.get(f"/garage-modules/{module.id}/status").get_json()["html"]
    client.post(f"/garage-modules/{module.id}/update")
    assert "update" in _sync(client, token).get_json()


def test_rise_scale_and_excess_heat(client, db, token):
    module = _module(db)
    url = f"/garage-modules/{module.id}"
    for rate, word in ((0.35, "умеренно"), (0.7, "обычно"), (1.2, "быстро")):
        _sync(client, token, state=_state(rate=rate))
        html = client.get(url + "/status").get_json()["html"]
        assert word in html and "кВт" not in html
    client.post(url + "/settings", data=_form(volume="100", rate_fast="1,5"))
    html = client.get(url + "/status").get_json()["html"]
    assert "обычно" in html and "8,4 кВт" in html


def test_hot_water_draw_is_shown(client, db, token):
    _sync(client, token, state=_state(40, draw=True, rate=-9))
    html = client.get(f"/garage-modules/{_module(db).id}/status").get_json()["html"]
    assert "разбор горячей воды" in html and "°C/мин" not in html


def test_alarm_repeat_is_configurable(client, db, token, monkeypatch):
    from app import notifications
    sent = []
    monkeypatch.setattr(notifications, "_deliver", lambda user, event, subject, *a, **k: sent.append(subject))
    client.post(f"/garage-modules/{_module(db).id}/settings", data=_form(alarm_repeat="5"))
    _sync(client, token, state=_state(alarms=["overheat"]))
    _sync(client, token, state=_state())
    _module(db).alarms_sent = json.dumps({"overheat": (dt.datetime.utcnow() - dt.timedelta(minutes=6)).isoformat()})
    db.commit()
    _sync(client, token, state=_state(alarms=["overheat"]))
    assert len(sent) == 2


def test_delete_module(client, db, token):
    client.post(f"/garage-modules/{_module(db).id}/delete")
    assert db.query(GarageModule).count() == 0
    assert _sync(client, token).status_code == 401
    assert db.query(AuditLog).filter_by(action="garage_module.delete").count() == 1


def test_kind_labels_have_english():
    """Подписи схемы идут в _() переменной — test_i18n_complete их не видит."""
    english = TRANSLATIONS["en"]
    texts = set()
    for kind in KINDS.values():
        texts |= {kind.label, *kind.alarms.values(), *(title for title, _f in kind.groups)}
        for f in kind.fields:
            texts |= {f.label, f.hint, f.unit, *(label for _v, label in f.choices)}
    missing = sorted(t for t in texts if re.search("[А-Яа-я]", t) and t not in english)
    assert not missing


def test_auto_update_waits_for_idle(client, db, token):
    _add_firmware(db)
    module = _module(db)
    url = f"/garage-modules/{module.id}"
    cold = _state(24.0, fan=0, rate=0.0, pump_on=False)

    def offered(state=cold, **data):
        return "update" in _sync(client, token, state=state, **data).get_json()
    assert not offered()                                        # не разрешили
    client.post(f"{url}/settings", data=_form(auto_update="1"))
    for busy in ({"t": 64.5}, {"t": None}, {"fan": 1}, {"rate": 0.4}, {"rate": None}, {"alarms": ["frost"]},
                 {"manual": {"fan": 0, "pump": -1}}):
        assert not offered({**cold, **busy}), busy
    assert _module(db).update_firmware_id is None
    assert not offered({})                                      # показаний ещё нет
    client.post(f"{url}/manual", data={"hours": "1", "pump": "1"})
    assert not offered()                                        # команда ещё не дошла до модуля
    client.post(f"{url}/manual", data={"hours": "1"})
    assert offered()
    assert not offered(version="1.1.0") and not offered(version="1.1.0")
    assert _module(db).update_error is None


def test_auto_update_stops_after_failure(client, db, token):
    first = _add_firmware(db)
    module = _module(db)
    client.post(f"/garage-modules/{module.id}/settings", data=_form(auto_update="1"))
    cold = _state(24.0, fan=0, rate=0.0, pump_on=False)
    offer = _sync(client, token, state=cold).get_json()["update"]
    client.get(offer["path"], headers={"Authorization": f"Bearer {token}"})
    for _i in range(3):                                         # откатился — по кругу не ставим
        assert "update" not in _sync(client, token, state=cold).get_json()
    login(client, "admin2", "pass12345")
    _upload(client, _image(version="1.0.5"))                    # старее неудачной
    assert "update" not in _sync(client, token, state=cold).get_json()
    _upload(client, _image(version="1.2.0"))
    offer = _sync(client, token, state=cold).get_json()["update"]
    assert offer["version"] == "1.2.0" and offer["path"] != f"/device-api/firmware/{first.id}"


def test_firmware_reads_every_setting():
    """Ключи настроек на сайте и в прошивке — одни и те же."""
    import pathlib
    root = pathlib.Path(__file__).resolve().parent.parent / "firmware" / "modules"
    for kind in KINDS.values():
        source = (root / kind.code / "main.cpp").read_text(encoding="utf-8")
        assert f'GARAGE_MODULE("{kind.code}"' in source
        for f in kind.fields:
            if f.type == "text" or not f.device or re.fullmatch(r"stage\d_on|sensor\d_(id|place)|pump\d_(on|place)|press\d_(place|max|zero)", f.key):
                continue
            assert f'doc["{f.key}"]' in source, f.key


def test_build_guide_for_every_member(client, db, garage):
    login(client, "stranger", "pass12345")
    page = client.get("/garage-modules/build/boiler").get_data(as_text=True)
    assert "Схема" in page and "не загрузил администратор" in page
    names = re.findall(r'src="(/garage-modules/build/boiler/[^"]+)', page)
    assert len(names) == 5
    for name in names:
        drawing = client.get(name.replace("&amp;", "&"))
        assert drawing.status_code == 200 and drawing.mimetype == "image/svg+xml", name
    assert client.get("/garage-modules/build/boiler/secret.svg").status_code == 404
    assert client.get("/garage-modules/build/boiler/firmware.bin").status_code == 404
    assert client.get("/garage-modules/build/gate").status_code == 404
    db.add(ModuleFirmware(kind="boiler", version="1.1.0", size=1, image=_image(), sha256="0" * 64))
    db.commit()
    assert "1.1.0-s2mini-full.bin" in client.get("/garage-modules/build/boiler").get_data(as_text=True)
    data = client.get("/garage-modules/build/boiler/firmware.bin").data
    # загрузчик ESP32-S2 — с 0x1000, таблица разделов — с 0x8000, приложение — с 0x10000
    assert data[0x1000] == 0xE9 and data[0x8000:0x8002] == b"\xaa\x50" and data[0x10000:] == _image()
    client.post("/auth/logout")
    client.get("/auth/logout")
    assert client.get("/garage-modules/build/boiler").status_code == 302


def test_guide_link_on_garage_page(client, garage):
    login(client, "owner", "pass12345")
    assert "/garage-modules/build/boiler" in client.get(f"/garages/{garage.id}?tab=modules").get_data(as_text=True)


def test_guide_follows_variant(client, db, token):
    client.post(f"/garage-modules/{_module(db).id}/settings",
                data=_form(heating="radiators", pumps="2", flow_sensor="contact"))
    page = client.get(f"/garages/{_module(db).garage_id}?tab=modules").get_data(as_text=True)
    link = re.search(r'href="(/garage-modules/build/boiler[^"]*)"', page).group(1).replace("&amp;", "&")
    assert "heating=radiators" in link and "pumps=2" in link and "flow=contact" in link and "pressure=0" in link
    page = client.get(link).get_data(as_text=True)
    assert "IN2 — K2, насос 3" in page and "SA2" not in page and "R9" not in page and "реле протока с контактом" in page
    page = client.get("/garage-modules/build/boiler?heating=both&pumps=1&pressure=1").get_data(as_text=True)
    assert "IN1 модуля 2 — K5, насос 2" in page and "SA2" in page and "R9" in page and "R12" not in page and "VD1" not in page
    # чужое в адресе — вариант по умолчанию
    page = client.get("/garage-modules/build/boiler?heating=<b>&pumps=9&flow=x&pressure=4").get_data(as_text=True)
    assert "<b>" not in page.split('id="buildGuide"')[1].split("</form>")[0] and "K5" not in page


def test_electric_heater(client, db, token):
    module = _module(db)
    url = f"/garage-modules/{module.id}/settings"
    page = client.get("/garages/1?tab=modules").get_data(as_text=True)
    assert "ТЭН</div>" not in page and 'name="ten" id="ten-' not in page
    for bad in ({"pumps": "3"}, {"ten_off": "5"}, {"ten_off": "16"}, {"ten_max": "40", "pump_target": "42"}, {"mix_run": "20"}):
        assert client.post(url, data=_form(ten="1", **bad)).status_code == 400, bad
    assert client.post(url, data=_form(ten="1", pumps="2", ten_on="5,5", mix_every="0")).status_code == 200
    config = _sync(client, token).get_json()["config"]
    assert (config["ten"], config["ten_on"], config["mix_every"], config["mix_run"]) == (True, 5.5, 0, 3)
    client.post(url, data=_form(ten="1", pumps="1"))

    _sync(client, token, state=_state(6, ten=True, mixing=True, fan=0, pumps=[True], alarms=["ten"]))
    page = client.get("/garages/1?tab=modules").get_data(as_text=True)
    assert "прокачка: 3 мин раз в 20" in page and "ТЭН включён, а вода не теплеет" in page
    assert "ten=1" in page and 'name="ten" id="ten-' in page
    client.post(f"/garage-modules/{module.id}/manual", data={"ten": "1", "hours": "1"})
    assert _sync(client, token).get_json()["manual"]["ten"] == 1


def test_mixing_does_not_flood_the_log():
    clean = KINDS["boiler"].clean_state
    warm = clean(_state(40, fan=0))
    on, off = (clean(_state(6, fan=0, pump_on=p, mixing=True, ten=True)) for p in (True, False))
    changes = KINDS["boiler"].history.changes
    assert changes(warm, off) == [("ten_on", ""), ("mixing_on", "")]
    assert changes(off, on) == changes(on, off) == []
    assert changes(on, clean(_state(16, fan=0, pump_on=False, ten=False))) == [("ten_off", ""), ("mixing_off", "")]


def test_ten_drawing_only_with_ten(client, garage):
    login(client, "owner", "pass12345")
    assert client.get("/garage-modules/build/boiler/ten.svg").status_code == 404
    assert client.get("/garage-modules/build/boiler/ten.svg?ten=1").status_code == 200
    page = client.get("/garage-modules/build/boiler?ten=1&heating=radiators").get_data(as_text=True)
    assert "Реле K3 включает только катушку" in page and "SK1" in page
    assert "SK1" not in client.get("/garage-modules/build/boiler").get_data(as_text=True)


def test_wifi_networks(client, db, garage, token):
    module = _module(db)
    url = f"/garage-modules/{module.id}/networks"
    home = {"id": 0, "ssid": "Дом", "nets": [{"ssid": "Дом", "error": ""}]}

    def sync(**wifi):
        answer = _sync(client, token, wifi={**home, **wifi}).get_json()
        db.expire_all()
        return answer.get("wifi")

    assert "wifi" not in _sync(client, token).get_json()
    assert client.post(url, data={"ssid": "Дача", "wifi_password": "12345678"}).status_code == 400   # прошивка старая
    assert sync() is None
    for ssid, password in (("", "12345678"), ("Я" * 17, "12345678"), ("Дача", "1234567"), ("Дача", "x" * 64)):
        assert client.post(url, data={"ssid": ssid, "wifi_password": password}).status_code == 400, (ssid, password)
    data = client.post(url, data={"ssid": " Дача ", "wifi_password": "секрет 123"}).get_json()
    assert "Дача" in data["networks_html"] and "передаётся модулю" in data["networks_html"]
    client.post(url, data={"ssid": "Работа"})                                  # открытая сеть
    db.expire_all()
    assert "секрет" not in _module(db).wifi_queue_encrypted
    first = sync()
    assert (first["ssid"], first["password"]) == ("Дача", "секрет 123")
    assert sync() == first                                                    # ответ мог потеряться
    second = sync(id=first["id"], nets=[*home["nets"], {"ssid": "Дача", "error": "password"}])
    assert (second["ssid"], second["password"]) == ("Работа", "")
    both = [*home["nets"], {"ssid": "Дача", "error": "password"}, {"ssid": "Работа", "error": "<b>"}]
    assert sync(id=second["id"], nets=both) is None and _module(db).wifi_queue_encrypted is None
    page = client.get(f"/garage-modules/{module.id}/status").get_json()
    assert "пароль не подошёл" in page["networks_html"] and "на связи, Дом" in page["html"]

    client.post(f"{url}/remove", data={"ssid": "Дом"})                         # рабочую не забыть
    assert sync(id=second["id"], nets=both) is None
    client.post(f"{url}/remove", data={"ssid": "Дача"})
    last = sync(id=second["id"], nets=both)
    assert last["remove"] and last["ssid"] == "Дача" and last["id"] > second["id"]
    client.post(url, data={"ssid": "Лишняя", "wifi_password": "12345678"})
    client.post(f"{url}/remove", data={"ssid": "Лишняя"})                      # передать не успели
    assert sync(id=last["id"]) is None

    full = [{"ssid": f"Сеть {n}", "error": ""} for n in range(5)]
    sync(id=last["id"], ssid="Сеть 0", nets=full)
    assert client.post(url, data={"ssid": "Шестая", "wifi_password": "12345678"}).status_code == 400
    assert client.post(url, data={"ssid": "Сеть 0", "wifi_password": "новый пароль"}).status_code == 200
    code = re.search(r"user-select-all\">([A-Z0-9]{8})<", client.post(
        f"/garage-modules/{module.id}/code", follow_redirects=True).get_data(as_text=True)).group(1)
    assert _pair(client, code).status_code == 200
    db.expire_all()
    assert _module(db).wifi_queue_encrypted is None and _module(db).wifi_state is None


@pytest.mark.parametrize("junk", [5, [], {}, {"nets": 5}, {"nets": [5, {}, {"ssid": 7, "error": []}], "ssid": [], "id": {}}])
def test_wifi_junk_from_device(client, db, token, junk):
    assert _sync(client, token, wifi=junk).status_code == 200
    module = _module(db)
    assert client.get(f"/garage-modules/{module.id}/status").status_code == 200


def test_wifi_only_for_owner(client, db, token):
    module_id = _module(db).id
    client.post("/auth/logout")
    client.get("/auth/logout")
    login(client, "chair", "pass12345")
    for path in ("networks", "networks/remove"):
        assert client.post(f"/garage-modules/{module_id}/{path}", data={"ssid": "Дача"}).status_code == 403
