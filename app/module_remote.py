"""
Модуль «Пульт» (firmware/modules/remote): кнопки и команды модулю.

Код кнопки модуль записывает с родного пульта, хранит его сайт — замена платы
кнопки не стирает. Нажатие — строка ModuleCommand: уходит модулю с ближайшим
обменом и живёт, пока он не назовёт её выполненной, но не дольше TTL:
кондиционер не должен включиться через час, когда появилась связь.
"""
import datetime as dt
import re

from . import database
from .models import GarageModule, ModuleButton, ModuleCommand

TTL = dt.timedelta(seconds=60)
MAX_BUTTONS = 60
MAX_QUEUE = 10
CODE = re.compile(r"\d{1,5}(?:,\d{1,5}){0,15}:[0-9a-f]{11,1200}")   # firmware/lib/control/src/ir_code.h

# Кнопки Bluetooth-пульта: подпись, значок, страница и код HID
KEYS = {
    "power": ("Питание", "power", 12, 0x30),
    "home": ("Домой", "house", 12, 0x223),
    "back": ("Назад", "arrow-return-left", 12, 0x224),
    "up": ("Вверх", "chevron-up", 7, 0x52),
    "left": ("Влево", "chevron-left", 7, 0x50),
    "ok": ("ОК", "", 7, 0x28),
    "right": ("Вправо", "chevron-right", 7, 0x4F),
    "down": ("Вниз", "chevron-down", 7, 0x51),
    "volume_down": ("Тише", "volume-down", 12, 0xEA),
    "mute": ("Без звука", "volume-mute", 12, 0xE2),
    "volume_up": ("Громче", "volume-up", 12, 0xE9),
    "previous": ("Предыдущее", "skip-start", 12, 0xB6),
    "play": ("Пуск и пауза", "play", 12, 0xCD),
    "next": ("Следующее", "skip-end", 12, 0xB5),
}
KEY_ROWS = (("power", "home", "back"), ("volume_down", "mute", "volume_up"), ("previous", "play", "next"))
ERRORS = {
    "late": "Модуль не ответил, команда отменена",
    "code": "Код кнопки не передаётся — запишите её заново",
    "timeout": "Сигнала не было — проверьте приёмник и попробуйте ещё раз",
    "noise": "Сигнал не разобрать — поднесите пульт ближе и уберите яркий свет",
    "ble": "Телевизор не подключён по Bluetooth",
    "ble_off": "Bluetooth на модуле выключен",
}


def _commands(module: GarageModule) -> list[ModuleCommand]:
    return database.db_session.query(ModuleCommand).filter_by(module_id=module.id).order_by(ModuleCommand.id).all()


def buttons(module: GarageModule) -> list[ModuleButton]:
    return database.db_session.query(ModuleButton).filter_by(module_id=module.id).order_by(ModuleButton.id).all()


def push(module: GarageModule, op: str, button: ModuleButton | None = None, key: str | None = None) -> bool:
    """False — модуль не успевает: прежние нажатия ещё не выполнены."""
    now = dt.datetime.utcnow()
    waiting = [c for c in _commands(module) if now - c.created_at <= TTL]
    if op == "learn":       # записывается одна кнопка за раз, последняя выбранная
        for command in waiting:
            if command.op == "learn":
                database.db_session.delete(command)
    elif len(waiting) >= MAX_QUEUE:
        return False
    module.command_error = None
    database.db_session.add(ModuleCommand(module_id=module.id, op=op, button_id=button.id if button else None, key=key))
    return True


def report(module: GarageModule, data) -> list[dict]:
    """Принять сведения модуля о выполненных командах; вернуть невыполненные."""
    data = data if isinstance(data, dict) else {}
    done = data.get("done") if isinstance(data.get("done"), int) else 0
    raw = data.get("results")
    results = {r["id"]: r for r in (raw if isinstance(raw, list) else []) if isinstance(r, dict) and isinstance(r.get("id"), int)}
    now, answer = dt.datetime.utcnow(), []
    for command in _commands(module):
        if command.id > done and now - command.created_at <= TTL:
            answer.append(_payload(command))
            continue
        result = results.get(command.id, {})
        error = result.get("error") if command.id <= done else "late"
        code = result.get("result")
        if command.op == "learn" and command.id <= done and not error:
            if isinstance(code, str) and CODE.fullmatch(code) and command.button is not None:
                command.button.code = code
            else:
                error = "noise"
        if error in ERRORS:
            module.command_error = error
        database.db_session.delete(command)
    return answer


def _payload(command: ModuleCommand) -> dict:
    payload = {"id": command.id, "op": command.op}
    if command.op == "ir":
        payload["code"] = (command.button.code if command.button else None) or ""
        payload["name"] = command.button.name if command.button else ""     # для экрана модуля
    elif command.op == "key":
        payload["name"], _icon, payload["page"], payload["usage"] = KEYS[command.key]
    return payload


def context(module: GarageModule, state: dict | None) -> dict:
    """Для страницы: кнопки по устройствам и что сейчас выполняется."""
    now = dt.datetime.utcnow()
    commands = _commands(module)
    waiting = [c for c in commands if now - c.created_at <= TTL]
    learn = next((c for c in waiting if c.op == "learn"), None)
    devices: dict[str, list[ModuleButton]] = {}
    for button in buttons(module):
        devices.setdefault(button.device, []).append(button)
    error = module.command_error or ("late" if len(waiting) < len(commands) else None)
    return {
        "devices": devices, "pad": KEYS, "pad_rows": KEY_ROWS, "error": ERRORS.get(error),
        "learn": learn.button_id if learn else None,
        "listening": bool(learn and state and state["learning"] == learn.id),
        "waiting": bool([c for c in waiting if c.op != "learn"]),
        "ready": any(button.code for row in devices.values() for button in row),
    }
