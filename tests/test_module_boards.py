"""Платы модулей автоматики (app/module_boards.py): выводы на сайте и в
прошивке одни и те же, прошивка другой платы не предлагается и не ставится."""
import io
import pathlib
import re

import pytest

from app import garage_modules
from app.models import GarageModule, ModuleFirmware
from app.module_boards import BOARDS, for_kind
from app.module_kinds import KINDS

from tests.conftest import login
from tests.test_garage_modules import _image, _module, _sync, garage, token  # noqa: F401 — фикстуры

ROOT = pathlib.Path(__file__).resolve().parent.parent
# Выводы, которые нельзя занимать: загрузка, память, USB, порт прошивки.
RESERVED = {
    "s2mini": {0, 15, 19, 20, 26, 45, 46}, "esp32": {0, 1, 2, 3, 5, *range(6, 12), 12, 15},
    "s3": {0, 3, 19, 20, *range(26, 38), 43, 44, 45, 46, 48}, "c3": {2, 8, 9, *range(11, 20), 20, 21},
    "c6": {4, 5, 8, 9, 12, 13, 15, 16, 17, *range(24, 31)}, "c5": {11, 12, 13, 14, 15, *range(16, 23), 26, 27, 28},
}
ADC1 = {"s2mini": range(1, 11), "esp32": range(32, 40), "s3": range(1, 11), "c3": range(0, 5), "c6": range(0, 7), "c5": range(1, 7)}
WAKE = {"s2mini": range(0, 22), "esp32": (0, 2, 4, *range(12, 16), *range(25, 28), *range(32, 40)), "s3": range(0, 22),
        "c3": range(0, 6), "c6": range(0, 8), "c5": range(0, 7)}


def _flat(pins):
    return [n for value in pins.values() for n in (value if isinstance(value, tuple) else (value,))]


def _firmware_pins(kind, board):
    """Константы из ветки этой платы в pins.h."""
    source = (ROOT / f"firmware/modules/{kind}/pins.h").read_text(encoding="utf-8")
    branch = re.search(rf"defined\(BOARD_{board.upper()}\)[^\n]*\n(.*?)\n#", source, re.S).group(1)
    return {name.lower(): tuple(int(n) for n in value.strip("{}").split(",")) if "{" in value else int(value)
            for name, value in re.findall(r"PIN_(\w+)(?:\[\])? = (\{[^}]*\}|\d+)", branch)}


@pytest.mark.parametrize("board", BOARDS.values(), ids=lambda b: b.code)
def test_pins(board):
    for kind, pins in board.pins.items():
        assert _firmware_pins(kind, board.code) == pins, kind
        used = [n for name, value in pins.items() if name != "wake" for n in (value if isinstance(value, tuple) else (value,))]
        assert len(used) == len(set(used)) and not set(used) & RESERVED[board.code], kind
        analog = {"boiler": pins.get("pressure"), "weather": (pins.get("battery"),)}.get(kind, ())
        if board.code not in {code for f in KINDS[kind].fields if f.key == "display" for code in f.not_on}:
            assert not {*used, pins.get("wake")} & set(board.screen), kind
        assert set(analog) <= set(ADC1[board.code]), kind
        if kind == "weather":
            assert pins["wake"] in WAKE[board.code] and pins["wake"] not in used
    if board.code == "esp32":                                   # 34–39 — только вход и без подтяжки
        assert not {n for n in _flat({k: v for k, v in board.pins["boiler"].items() if k != "pressure"}) if n >= 34}


def test_screen_pins():
    source = (ROOT / "firmware/lib/garage_node/src/board.h").read_text(encoding="utf-8")
    found = re.findall(r"SCREEN_SDA = (\d+), SCREEN_SCL = (\d+), SCREEN_DC = (\d+);", source)
    assert [tuple(map(int, pins)) for pins in found] == [BOARDS[c].screen for c in re.findall(r'BOARD_CODE "(\w+)"', source)]
    for board in BOARDS.values():
        assert not set(board.screen) & RESERVED[board.code], board.code
    # у котла на C5 и C6 эти выводы — реле: прошивка не должна их трогать, что бы ни пришло с сайта
    guard = re.search(r"#if ([^\n]+)\n[^#]*display\.configure", (ROOT / "firmware/modules/boiler/main.cpp").read_text(encoding="utf-8"))
    assert set(re.findall(r"!defined\(BOARD_(\w+)\)", guard.group(1))) == {"C5", "C6"}


def test_every_board_is_built():
    ini = (ROOT / "firmware/platformio.ini").read_text(encoding="utf-8")
    source = (ROOT / "firmware/lib/garage_node/src/board.h").read_text(encoding="utf-8")
    built = set(re.findall(r"^\[env:[\w-]+\]\nextends = (\w+), (\w+)", ini, re.M))
    assert built == {(b.code, kind) for b in BOARDS.values() for kind in b.pins}
    for board in BOARDS.values():
        assert f'#define BOARD_CODE "{board.code}"' in source
        base = (garage_modules.IMAGE_BASE / f"{board.chip}.bin").read_bytes()
        boot = {"esp32": 0x1000, "esp32s2": 0x1000, "esp32c5": 0x2000}.get(board.chip, 0)
        assert len(base) == 0x10000 and base[boot] == 0xE9 and base[0x8000:0x8002] == b"\xaa\x50"
        assert int.from_bytes(base[boot + 12:boot + 14], "little") == board.chip_id
        assert base[boot + 2] == 2 and base[boot + 3] >> 4 == 2     # DIO, 4 МБ: годится любой памяти


def _add(db, board, version="1.1.0", kind="boiler"):
    row = ModuleFirmware(kind=kind, board=board, version=version, size=3, image=board.encode(), sha256="0" * 64)
    db.add(row)
    db.commit()
    return row


def test_update_only_for_the_same_board(client, db, token):  # noqa: F811
    _add(db, "esp32", "1.2.0")
    url = f"/garage-modules/{_module(db).id}"
    assert _module(db).board == "s2mini"                        # прошивка до 1.6.0 о плате молчит
    assert "обновить" not in client.get(f"{url}/status").get_json()["html"]
    client.post(f"{url}/update")
    assert "update" not in _sync(client, token).get_json()
    assert "update" not in _sync(client, token, board="esp32").get_json()
    client.post(f"{url}/update")
    offer = _sync(client, token, board="esp32").get_json()["update"]
    headers = {"Authorization": f"Bearer {token}"}
    assert client.get(offer["path"], headers=headers).data == b"esp32"
    client.post(f"{url}/update")
    assert "update" not in _sync(client, token, board="s3").get_json()     # плату сменили
    assert client.get(offer["path"], headers=headers).status_code == 404
    assert "update" not in _sync(client, token, board="<b>").get_json()


def test_upload_for_several_boards(client, db, garage):  # noqa: F811
    login(client, "admin2", "pass12345")
    good = [_image(chip=b.chip_id, board=b.code) for b in for_kind("boiler")]
    bad = [_image(chip=2, board="esp32"), _image(chip=5, board="c3"), _image(board="nano")]    # чужой чип; котлу мало выводов
    page = client.post("/garage-modules/firmware/", follow_redirects=True, data={
        "file": [(io.BytesIO(data), f"{i}.bin") for i, data in enumerate([*good, *bad])]}).get_data(as_text=True)
    assert f"Загружено прошивок: {len(good)}" in page and page.count("это не прошивка модуля") == len(bad)
    assert {fw.board for fw in db.query(ModuleFirmware)} == {b.code for b in for_kind("boiler")}


@pytest.mark.parametrize("kind", ["boiler", "weather", "remote"])
def test_guide_for_every_board(client, db, garage, kind):  # noqa: F811
    login(client, "stranger", "pass12345")
    for board in for_kind(kind):
        _add(db, board.code, kind=kind)
        page = client.get(f"/garage-modules/build/{kind}?board={board.code}&pumps=3&pressure=3&flow=pulse").get_data(as_text=True)
        assert ("не проверяли на живой плате" in page) != board.checked
        assert f"--chip {board.chip} " in page and f"board={board.code}" in page
        assert ("Плата: сторона пайки" in page) == (kind == "boiler" and board.code == "s2mini")
        image = client.get(f"/garage-modules/build/{kind}/firmware.bin?board={board.code}").data
        assert image[0x10000:] == board.code.encode()
        assert ("для экрана не осталось" in page) == (kind == "boiler" and board.code in ("c5", "c6"))
        if kind == "remote":
            assert f">{board.pins[kind]['ir_led']}</text>" in page and f">{board.pins[kind]['ir_receiver']}</text>" in page
            assert ("6. Bluetooth" in page) == (board.code != "s2mini")
            continue
        if kind == "weather":
            assert f">{board.pins[kind]['sda']}</text>" in page and f">{board.pins[kind]['scl']}</text>" in page
            continue
        for name in ("low", "loop"):
            svg = client.get(f"/garage-modules/build/boiler/{name}.svg?board={board.code}&pumps=3&pressure=3&flow=pulse").get_data(as_text=True)
            wanted = ("sensors", "pump", "extra") if name == "low" else ("pressure", "flow")
            for pin in _flat({k: board.pins[kind][k] for k in wanted}):
                assert f">{pin}</text>" in svg, (board.code, name, pin)
        layout = client.get(f"/garage-modules/build/boiler/board-top.svg?board={board.code}").status_code
        assert layout == (200 if board.code == "s2mini" else 404)
    assert "WeMos S2 Mini" in client.get(f"/garage-modules/build/{kind}?board=nano").get_data(as_text=True)


def test_guide_link_follows_the_board(client, db, token):  # noqa: F811
    _sync(client, token, board="c6")
    module = db.query(GarageModule).one()
    assert "build/boiler?board=c6" in client.get(f"/garages/{module.garage_id}?tab=modules").get_data(as_text=True)
