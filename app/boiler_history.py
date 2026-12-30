"""Графики и журнал котла: что хранить, какие события считать, как их назвать."""
from .i18n import translate as _

# Топка: подъём от минимума за час и спад от максимума за час, °C
RISE, FALL, WARM = 8, 8, 40


def sample(state: dict) -> dict:
    data = {"t": state["t"], "s": {s["id"]: s["t"] for s in state["sensors"]}}
    if state["ps"]:
        data["ps"] = state["ps"]
    if state["dp"] is not None and state["pump_on"]:    # насос стоит — перепад прежний, а не новый
        data["dp"] = state["dp"]
    if state["flow"] is not None:
        data["flow"] = state["flow"]
    return data


def changes(before: dict, state: dict) -> list[tuple]:
    """События между двумя обменами: (код, уточнение)."""
    result = []
    if state["fan"] != before.get("fan", 0):
        result.append(("fan", state["fan"]))
    if not (state["mixing"] or before.get("mixing")):    # прокачка на холоде — каждые 20 минут, журнал забьёт
        pumps = zip([before.get("pump_on", False), *before.get("pumps", ())], [state["pump_on"], *state["pumps"]])
        result += [("pump_on" if on else "pump_off", n) for n, (was, on) in enumerate(pumps, 1) if on != was]
    if bool(state["ten"]) != bool(before.get("ten")):
        result.append(("ten_on" if state["ten"] else "ten_off", ""))
    if state["mixing"] != before.get("mixing", False):
        result.append(("mixing_on" if state["mixing"] else "mixing_off", ""))
    for key in ("draw", "is_manual"):
        if state[key] != before.get(key, False):
            result.append((key + ("_on" if state[key] else "_off"), ""))
    old = before.get("alarms", [])
    result += [("alarm_on", code) for code in state["alarms"] if code not in old]
    result += [("alarm_off", code) for code in old if code not in state["alarms"]]
    return result


def next_phase(phase: str | None, recent: list[tuple], config: dict) -> tuple | None:
    """Перешла ли топка в следующую стадию: (когда, стадия). recent — показания за час."""
    temps = [(at, data["t"]) for at, data in recent if data["t"] is not None]
    if not temps:
        return None
    now, t = temps[-1]
    burning = phase in ("burn_start", "ready")
    if not burning:
        low = min(value for _at, value in temps)
        if t >= WARM and t - low >= RISE:
            return max(at for at, value in temps if value <= low + 1), "burn_start"
    elif phase == "burn_start" and t >= config["mode_temp"]:
        return now, "ready"
    elif t < config["mode_temp"] - 10 and max(value for _at, value in temps) - t >= FALL or t < WARM - 5:
        return now, "burn_end"
    return None


def label(code: str, arg: str, config: dict, alarms: dict) -> tuple[str, str]:
    """(текст, вид): main — топка, on, off, alarm, info."""
    if code == "fan":
        speed = int(arg)
        return (f"{_('Калорифер')}: {config.get(f'stage{speed}_name', speed) if speed else _('выкл')}", "on" if speed else "off")
    if code in ("pump_on", "pump_off"):
        name = _("Насос") if arg == "1" else config.get(f"pump{arg}_name", arg)
        return f"{name}: {_('вкл') if code == 'pump_on' else _('выкл')}", code.removeprefix("pump_")
    if code in ("alarm_on", "alarm_off"):
        text = _(alarms.get(arg, arg))
        return (text, "alarm") if code == "alarm_on" else (_("Прошло: {alarm}", alarm=text), "info")
    if code in ("ten_on", "ten_off"):
        return f"{_('ТЭН')}: {_('вкл') if code == 'ten_on' else _('выкл')}", code.removeprefix("ten_")
    texts = {
        "burn_start": ("Начало топки", "main"), "ready": ("Выход на режим", "main"), "burn_end": ("Котёл остывает", "main"),
        "draw_on": ("Разбор горячей воды", "info"), "draw_off": ("Разбор горячей воды закончен", "info"),
        "is_manual_on": ("Ручной режим", "info"), "is_manual_off": ("Ручной режим закончен", "info"),
        "mixing_on": ("Холодно: насосы работают с перерывами", "info"), "mixing_off": ("Прокачка на холоде закончена", "info"),
        "offline": ("Связь пропала", "info"), "online": ("Связь появилась", "info"),
    }
    if code == "version":
        return _("Прошивка {version}", version=arg), "info"
    text, kind = texts.get(code, (code, "info"))
    return _(text), kind


def charts(config: dict, places: dict, pressure_places: dict, samples: list[tuple]) -> list[dict]:
    """[{unit, lines: [(название, цвет 1–8, функция «показания -> число»)]}]"""
    seen = {sensor for _at, data in samples for sensor in data["s"]}
    chosen = [(config[f"sensor{n}_id"], config[f"sensor{n}_place"], config[f"sensor{n}_name"])
              for n in range(1, config["sensors"] + 1) if config[f"sensor{n}_id"]]
    supply = [c for c in chosen if c[1] == "supply"]
    temps = []
    for sensor, place, name in chosen:
        if sensor in seen:
            temps.append((name or _(places[place]), sensor))
    # Без места — по номеру, как и на странице
    temps += [(_("Датчик {n}", n=sensor[2:8]), sensor) for sensor in sorted(seen - {c[0] for c in chosen})]
    names = [name for name, _sensor in temps]
    temps = [(f"{name} {sensor[2:8]}" if names.count(name) > 1 else name, sensor) for name, sensor in temps]
    lines = [(name, i % 8 + 1, lambda d, s=sensor: d["s"].get(s)) for i, (name, sensor) in enumerate(temps)]
    if not lines or (chosen and not supply and len(seen) == len(chosen)):
        lines.append((_("Теплоноситель"), len(lines) % 8 + 1, lambda d: d["t"]))
    result = [{"unit": "°C", "lines": lines}]

    count = config["pressure_sensors"]
    if count:
        where = [config[f"press{n}_place"] for n in range(1, count + 1)]
        lines = [(_(pressure_places[p]) + (f" {i + 1}" if where.count(p) > 1 else ""), i + 1,
                  lambda d, i=i: d["ps"][i] if i < len(d.get("ps", ())) else None) for i, p in enumerate(where)]
        if "filter_in" in where and "filter_out" in where:
            lines.append((_("Перепад на фильтре"), 4, lambda d: d.get("dp")))
        result.append({"unit": _("бар"), "lines": lines})
    if config["flow_sensor"] == "pulse":
        result.append({"unit": _("л/мин"), "lines": [(_("Проток"), 1, lambda d: d.get("flow"))]})
    return result
