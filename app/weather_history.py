"""Графики и журнал погодного модуля (см. app/module_history.py)."""
from . import boiler_history
from .i18n import translate as _

MMHG = 1.33322      # гПа в мм рт. ст.


def sample(state: dict) -> dict:
    return {key: state[key] for key in ("t", "h", "p", "bat") if state[key] is not None}


def changes(before: dict, state: dict) -> list[tuple]:
    old = before.get("alarms", [])
    result = [("alarm_on", code) for code in state["alarms"] if code not in old]
    result += [("alarm_off", code) for code in old if code not in state["alarms"]]
    count, was = (((s.get("nm") or {}).get("commands", 0)) for s in (state, before))
    if count and count != was:      # после перезагрузки модуль считает заново
        result.append(("command", state["nm"]["command"]))
    return result


def next_phase(_phase, _recent, _config) -> None:
    return None


def label(code: str, arg: str, config: dict, alarms: dict) -> tuple[str, str]:
    if code == "command":
        text = _("Команда с narodmon.ru: {command}", command=arg)
        return text if config["nm_commands"] else f"{text} — {_('команды выключены')}", "info"
    return boiler_history.label(code, arg, config, alarms)      # связь, прошивка, тревоги — общие


def charts(_config: dict, _places: dict, _pressure_places: dict, samples: list[tuple]) -> list[dict]:
    result = [{"unit": "°C", "lines": [(_("Температура"), 1, lambda d: d.get("t"))]}]
    if any("h" in data for _at, data in samples):       # у BMP280 влажности нет
        result.append({"unit": "%", "lines": [(_("Влажность"), 3, lambda d: d.get("h"))]})
    result.append({"unit": _("мм рт. ст."), "from_zero": False,
                   "lines": [(_("Давление"), 7, lambda d: d["p"] / MMHG if "p" in d else None)]})
    if any("bat" in data for _at, data in samples):
        result.append({"unit": _("В"), "from_zero": False, "lines": [(_("Батарея"), 4, lambda d: d.get("bat"))]})
    return result
