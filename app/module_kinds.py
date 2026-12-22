"""
Виды модулей автоматики: какие у вида настройки, что он присылает, как
называется. Новый модуль = запись в KINDS здесь + шаблон
templates/garage_modules/_state_<вид>.html + прошивка firmware/modules/<вид>/
(ключи настроек — те же, что читает её applyConfig).
"""
import math
import re
from dataclasses import dataclass, field
from typing import Callable

from .i18n import parse_decimal, translate as _


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    default: object
    type: str = "float"          # float | int | bool | choice | text | sensor
    min: float = 0
    max: float = 0
    unit: str = ""
    hint: str = ""
    choices: tuple = ()          # ((значение, подпись), …)
    show_if: str = ""            # "ключ:знач,знач" или "ключ>=N" — когда поле видно


@dataclass(frozen=True)
class Kind:
    code: str
    label: str
    icon: str
    groups: tuple                                   # ((заголовок, (Field, …)), …)
    check: Callable[[dict], str | None]             # перекрёстная проверка, текст ошибки
    clean_state: Callable[[dict], dict]             # что оставить из присланного модулем
    clean_manual: Callable[[dict, dict], dict]      # форма ручного режима -> команда
    alarms: dict = field(default_factory=dict)      # код -> текст
    sensor_keys: tuple = ()

    @property
    def fields(self) -> list[Field]:
        return [f for _title, fields in self.groups for f in fields]

    def defaults(self) -> dict:
        return {f.key: f.default for f in self.fields}

    def parse_form(self, form, current: dict) -> tuple[dict, str | None]:
        """Настройки из формы: (значения, ошибка)."""
        values = dict(current)
        for f in self.fields:
            raw = (form.get(f.key) or "").strip()
            if f.type == "bool":
                values[f.key] = raw == "1"
            elif f.type == "text":
                values[f.key] = raw[:20] or f.default
            elif f.type == "sensor":
                values[f.key] = raw if re.fullmatch(r"[0-9a-f]{16}", raw) else ""
            elif f.type == "choice":
                allowed = {str(value): value for value, _label in f.choices}
                if raw not in allowed:
                    return current, _("Проверьте поле «{field}».", field=_(f.label))
                values[f.key] = allowed[raw]
            else:
                try:
                    number = float(parse_decimal(raw))
                except (ValueError, ArithmeticError):
                    return current, _("Проверьте поле «{field}».", field=_(f.label))
                if not f.min <= number <= f.max:
                    return current, _("«{field}»: от {low} до {high}.", field=_(f.label),
                                      low=f"{f.min:g}", high=f"{f.max:g}")
                values[f.key] = int(number) if f.type == "int" else number
        return values, self.check(values)


def _number(value, low, high):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return value if low <= value <= high else None


def _sensors(raw) -> list[dict]:
    result = []
    for item in raw if isinstance(raw, list) else ():
        if isinstance(item, dict) and re.fullmatch(r"[0-9a-f]{16}", str(item.get("id", ""))):
            result.append({"id": item["id"], "t": _number(item.get("t"), -55, 125)})
    return result[:6]


# ---------------------------------------------------------------------------
# Твердотопливный котёл (firmware/modules/boiler)
# ---------------------------------------------------------------------------

BOILER_MAX_SPEEDS = 5
_SPEED_NAMES = ("Мин", "Норм", "Макс", "Скорость 4", "Скорость 5")
_SPEED_ON = (60.0, 75.0, 100.0, 105.0, 110.0)
_BOILER_ALARMS = {
    "overheat": "Перегрев теплоносителя",
    "runaway": "Котёл разгоняется, полной скорости калорифера не хватает — прикройте подачу воздуха",
    "sensor": "Нет показаний датчика температуры",
    "frost": "Теплоноситель может замёрзнуть",
}


def _speed_fields():
    for i in range(BOILER_MAX_SPEEDS):
        show = f"speeds>={i + 1}"
        yield Field(f"stage{i + 1}_name", f"Скорость {i + 1}: название", _SPEED_NAMES[i], "text", show_if=show)
        yield Field(f"stage{i + 1}_on", f"Скорость {i + 1}: включать от", _SPEED_ON[i], min=30, max=110,
                    unit="°C", show_if=show)


def _check_boiler(v: dict) -> str | None:
    on = [v[f"stage{i + 1}_on"] for i in range(v["speeds"])]
    if any(b - a <= v["fan_hyst"] for a, b in zip(on, on[1:])):
        return _("Пороги скоростей должны возрастать, а разница между ними — быть больше гистерезиса.")
    if v["frost"] + 3 >= v["pump_target"] - v["pump_hyst"]:
        return _("Порог насоса слишком близко к защите от замерзания.")
    return None


def _clean_boiler_state(raw: dict) -> dict:
    alarms = raw.get("alarms")
    return {
        "t": _number(raw.get("t"), -55, 125),
        "fan": int(_number(raw.get("fan"), 0, BOILER_MAX_SPEEDS) or 0),
        "rate": _number(raw.get("rate"), -500, 500),
        "pump_on": raw.get("pump_on") is True,
        "is_manual": isinstance(raw.get("manual"), dict),
        "alarms": [code for code in _BOILER_ALARMS if isinstance(alarms, list) and code in alarms],
        "sensors": _sensors(raw.get("sensors")),
    }


def _clean_boiler_manual(form, config: dict) -> dict:
    def pick(key, high):
        raw = form.get(key, "")
        return int(raw) if raw.isascii() and raw.isdigit() and int(raw) <= high else -1
    return {"fan": pick("fan", config["speeds"]), "pump": pick("pump", 1)}


BOILER = Kind(
    code="boiler", label="Твердотопливный котёл", icon="fire", alarms=_BOILER_ALARMS,
    check=_check_boiler, clean_state=_clean_boiler_state, clean_manual=_clean_boiler_manual,
    sensor_keys=("sensor_supply", "sensor_return", "sensor_room"),
    groups=(
        ("Калорифер", (
            Field("speeds", "Число скоростей, без «выкл»", 3, "int", min=1, max=BOILER_MAX_SPEEDS),
            *_speed_fields(),
            Field("fan_hyst", "Гистерезис", 3.0, min=0.5, max=20, unit="°C",
                  hint="Скорость снижается, когда температура опустилась ниже её порога на столько градусов."),
            Field("fan_down_delay", "Задержка снижения скорости", 180, "int", min=0, max=900, unit="сек"),
        )),
        ("ПИД калорифера", (
            Field("lead", "Опережение", 600, "int", min=0, max=1800, unit="сек",
                  hint="Скорость выбирается по температуре, которая будет через это время, если котёл продолжит "
                       "греться так же. 0 — без опережения."),
            Field("work_temp", "Рабочая температура", 90.0, min=40, max=110, unit="°C",
                  hint="Если держится выше, скорость со временем прибавится."),
            Field("ki", "Скорость прибавки", 0.1, min=0, max=5, unit="°C/мин на °C",
                  hint="0 — не прибавлять."),
        )),
        ("Циркуляционный насос", (
            Field("pump_target", "Включать от", 55.0, min=20, max=90, unit="°C",
                  hint="При работающем калорифере насос включён всегда."),
            Field("pump_hyst", "Гистерезис насоса", 3.0, min=0.5, max=20, unit="°C"),
        )),
        ("Защита", (
            Field("overheat", "Перегрев", 100.0, min=70, max=115, unit="°C",
                  hint="Насос и калорифер — на полную, даже в ручном режиме."),
            Field("frost", "Замерзание", 5.0, min=0, max=15, unit="°C",
                  hint="Ниже этой температуры насос работает постоянно."),
            Field("fail_stage", "Калорифер при отказе датчика: не ниже скорости", 3, "int", min=0, max=BOILER_MAX_SPEEDS,
                  hint="0 — выкл. Скорость, которая была до отказа, не снижается, насос работает постоянно."),
        )),
        ("Подключение", (
            Field("sensor_supply", "Датчик теплоносителя", "", "sensor"),
            Field("sensor_return", "Датчик обратки", "", "sensor"),
            Field("sensor_room", "Датчик воздуха", "", "sensor"),
            Field("relay_active_low", "Реле включаются низким уровнем", True, "bool",
                  hint="Так устроено большинство релейных плат."),
            Field("pump_nc", "Насос через нормально замкнутый контакт", False, "bool",
                  hint="Насос работает и тогда, когда модуль обесточен."),
        )),
    ),
)

KINDS: dict[str, Kind] = {kind.code: kind for kind in (BOILER,)}
