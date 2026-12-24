"""
Сети Wi-Fi модулей автоматики. Модуль помнит до MAX_NETWORKS сетей и сам
подключается к доступной (firmware/lib/control/src/net_picker.h) — так его
можно перенести в другое место или сменить пароль роутера.

Сайт только передаёт команды «добавить» и «забыть»: по одной за обмен, пока
модуль не назовёт номер команды выполненным. До этого пароль лежит в очереди
зашифрованным, потом стирается; список сетей на странице — со слов модуля.
"""
import json
import re

from .bank_api import crypto
from .models import GarageModule

MAX_NETWORKS = 5
ERRORS = {
    "password": "пароль не подошёл",
    "wifi": "не удалось подключиться",
    "site": "нет выхода на сайт",
}


def _queue(module: GarageModule) -> list[dict]:
    return json.loads(crypto.decrypt(module.wifi_queue_encrypted) or "[]")


def _save(module: GarageModule, queue: list[dict]) -> None:
    module.wifi_queue_encrypted = crypto.encrypt(json.dumps(queue, ensure_ascii=False)) if queue else None


def reset(module: GarageModule) -> None:
    """Привязана другая плата: чужих команд она не ждёт."""
    module.wifi_queue_encrypted = module.wifi_state = None


def report(module: GarageModule, data) -> dict | None:
    """Принять сведения модуля; вернуть следующую команду."""
    if not isinstance(data, dict):  # прошивка до 1.5.0
        return None

    def name(value):
        return value[:32] if isinstance(value, str) else ""

    nets = data.get("nets")
    clean = [{"ssid": name(item.get("ssid")), "error": item["error"] if item.get("error") in ("password", "wifi", "site") else ""}
             for item in (nets if isinstance(nets, list) else [])[:MAX_NETWORKS + 1] if isinstance(item, dict)]
    module.wifi_state = json.dumps({"ssid": name(data.get("ssid")), "nets": clean}, ensure_ascii=False)
    queue = _queue(module)
    rest = [command for command in queue if command["id"] != data.get("id")]
    if rest != queue or (not queue and module.wifi_queue_encrypted):
        _save(module, rest)
    return rest[0] if rest else None


def networks(module: GarageModule) -> dict | None:
    """Для страницы; None — прошивка ещё не умеет."""
    if not module.wifi_state:
        return None
    state = json.loads(module.wifi_state)
    rows = {}
    for net in state["nets"]:  # одна сеть с новым и прежним паролем — одна строка
        row = rows.setdefault(net["ssid"], {"ssid": net["ssid"], "current": net["ssid"] == state["ssid"],
                                            "error": "", "pending": None})
        row["error"] = row["error"] or net["error"]
    for command in _queue(module):
        row = rows.setdefault(command["ssid"], {"ssid": command["ssid"], "current": False, "error": "", "pending": None})
        row["pending"] = "remove" if command.get("remove") else "add"
    return {"ssid": state["ssid"], "rows": list(rows.values()), "full": len(rows) >= MAX_NETWORKS}


def _push(module: GarageModule, command: dict) -> None:
    module.wifi_rev += 1
    # новая команда о той же сети заменяет ещё не переданную
    queue = [c for c in _queue(module) if c["ssid"] != command["ssid"]]
    _save(module, [*queue, {"id": module.wifi_rev, **command}])


def add(module: GarageModule, ssid: str, password: str) -> str | None:
    """Код ошибки или None."""
    known = networks(module)
    if known is None:
        return "firmware"
    if not 1 <= len(ssid.encode()) <= 32 or not ssid.isprintable():
        return "ssid"
    if password and not (8 <= len(password.encode()) <= 63 and password.isprintable()
                         or re.fullmatch(r"[0-9A-Fa-f]{64}", password)):
        return "password"
    if known["full"] and ssid not in {row["ssid"] for row in known["rows"]}:
        return "full"
    _push(module, {"ssid": ssid, "password": password})
    return None


def remove(module: GarageModule, ssid: str) -> None:
    """Забыть сеть или отменить ещё не переданную. Рабочую модуль не забудет."""
    known = networks(module)
    if known is None:
        return
    _save(module, [c for c in _queue(module) if c["ssid"] != ssid])
    if ssid != known["ssid"] and ssid in {net["ssid"] for net in json.loads(module.wifi_state)["nets"]}:
        _push(module, {"ssid": ssid, "remove": True})
