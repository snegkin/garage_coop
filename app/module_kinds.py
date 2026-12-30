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

from . import boiler_drawings, boiler_history, weather_history
from .i18n import parse_decimal, translate as _


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    default: object
    type: str = "float"          # float | int | count | bool | choice | text | sensor
    min: float = 0
    max: float = 0
    unit: str = ""
    hint: str = ""
    choices: tuple = ()          # ((значение, подпись), …)
    presets: dict = field(default_factory=dict)  # choice: значение -> {ключ: что подставить в другие поля}
    show_if: str = ""            # "ключ:знач,знач" или "ключ>=N", через & — все сразу; когда поле видно
    row: tuple = ()              # (ключ count, номер): строка списка, который растёт кнопкой «+»
    add: str = ""                # count: подпись кнопки «+»
    shift: bool = False          # count: убрать можно любую строку; иначе — последнюю, номера заняты выводами платы
    device: bool = True          # False — нужна только сайту, прошивка её не читает
    not_on: tuple = ()           # коды плат, которым настройка не по силам
    col: str = "col-12 col-sm-6 col-lg-4"  # ширина в форме


@dataclass(frozen=True)
class Kind:
    code: str
    label: str
    icon: str
    groups: tuple                                   # ((заголовок, (Field, …)), …)
    check: Callable[[dict], str | None]             # перекрёстная проверка, текст ошибки
    clean_state: Callable[[dict], dict]             # что оставить из присланного модулем
    is_idle: Callable[[dict], bool]                 # простой: перезагрузка для обновления ничему не помешает
    alarm_text: Callable[[dict], str]               # состояние -> пояснение в уведомлении о тревоге
    clean_manual: Callable[[dict, dict], dict] | None = None  # форма ручного режима -> команда; None — режима нет
    alarms: dict = field(default_factory=dict)      # код -> текст
    rare_alarms: frozenset = frozenset()            # не срочные: уведомление не чаще раза в 12 часов
    places: dict = field(default_factory=dict)      # место датчика -> подпись
    pressure_places: dict = field(default_factory=dict)
    history: object = None                          # что писать в графики и журнал (app/boiler_history.py)
    has_guide: bool = False                         # есть _build_<вид>.html — «Схема и сборка»
    poll: tuple = (3, 20)                           # раз в сколько секунд модуль спрашивает сайт: вкладка открыта, закрыта
    drawings: object = None                         # чертежи по вариантам для неё (app/boiler_drawings.py)

    def rows(self, count: Field) -> list[list[Field]]:
        """Строки списка count, все до предела."""
        numbers = sorted({f.row[1] for f in self.fields if f.row and f.row[0] == count.key})
        return [[f for f in self.fields if f.row == (count.key, n)] for n in numbers]

    @property
    def fields(self) -> list[Field]:
        return [f for _title, fields in self.groups for f in fields]

    def defaults(self) -> dict:
        return {f.key: f.default for f in self.fields}

    def parse_form(self, form, current: dict, board: str = "") -> tuple[dict, str | None]:
        """Настройки из формы: (значения, ошибка)."""
        values = dict(current)
        for f in self.fields:
            if board in f.not_on:       # в форме его нет
                values[f.key] = f.default
                continue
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
                values[f.key] = int(number) if f.type in ("int", "count") else number
        return values, self.check(values)


_SCREENS = (("none", "Нет"), ("sh1106_i2c", "1,3″, I2C (SH1106)"), ("ssd1306_i2c", "0,96″, I2C (SSD1306)"),
            ("sh1106_spi", "1,3″, SPI (SH1106)"), ("ssd1306_spi", "0,96″, SPI (SSD1306)"))
_WITH_SCREEN = "display:" + ",".join(code for code, _label in _SCREENS[1:])


def _screen(hint: str = "", not_on: tuple = ()) -> tuple:
    """Группа «Экран» — одинакова у всех видов (firmware/lib/screen)."""
    return ("Экран", (
        Field("display", "Экран на модуле", "none", "choice", choices=_SCREENS, not_on=not_on,
              hint=hint or "Подключение — «Схема и сборка». Изображение сдвинуто или с полосой у края — выберите другой с тем же подключением."),
        Field("display_off", "Гасить через", 0, "int", min=0, max=1440, unit="мин", show_if=_WITH_SCREEN, not_on=not_on,
              hint="0 — не гасить. Зажигается кнопкой на плате и при тревоге."),
        Field("display_flip", "Перевернуть изображение", False, "bool", show_if=_WITH_SCREEN, not_on=not_on),
    ))


def _number(value, low, high):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return value if low <= value <= high else None


def _sensors(raw) -> list[dict]:
    result = []
    for item in raw if isinstance(raw, list) else ():
        if isinstance(item, dict) and re.fullmatch(r"[0-9a-f]{16}", str(item.get("id", ""))):
            result.append({"id": item["id"], "t": _number(item.get("t"), -55, 125)})
    return result[:BOILER_MAX_SENSORS]


# ---------------------------------------------------------------------------
# Твердотопливный котёл (firmware/modules/boiler)
# ---------------------------------------------------------------------------

BOILER_MAX_SPEEDS = 5
BOILER_MAX_SENSORS = 8
BOILER_MAX_EXTRA_PUMPS = 3
BOILER_MAX_PRESSURE = 3
_WITH_FAN = "heating:heater,both"
_WITH_PRESSURE = "pressure_sensors>=1"
_WITH_TEN = "ten:1"
_SPEED_NAMES = ("Мин", "Норм", "Макс", "Скорость 4", "Скорость 5")
_SPEED_ON = (60.0, 75.0, 100.0, 105.0, 110.0)
_BOILER_ALARMS = {
    "overheat": "Перегрев теплоносителя",
    "runaway": "Котёл разгоняется, отопление не успевает забирать тепло — прикройте подачу воздуха",
    "no_flow": "Котёл горячий, а тепло от него не доходит — проверьте насос, фильтр, воздух и клапан",
    "sensor": "Нет показаний датчика температуры",
    "frost": "Теплоноситель может замёрзнуть",
    "stalled": "Насос включён, а протока нет — проверьте насос, фильтр, воздух и краны",
    "pressure_low": "Низкое давление — возможна утечка",
    "pressure_high": "Высокое давление — проверьте расширительный бачок и предохранительный клапан",
    "pressure_sensor": "Датчик давления не отвечает",
    "filter": "Фильтр забивается — пора чистить сетку",
    "ten": "ТЭН включён, а вода не теплеет — проверьте автомат, термостат и сам ТЭН",
}
_PRESSURE_PLACES = {
    "filter_in": "До фильтра",
    "filter_out": "После фильтра",
    "supply": "Подача",
    "system": "Система",
    "other": "Другое",
}


# Прошивка различает supply, heater_in и, без калорифера, rad_in; остальное — только показ.
_BOILER_PLACES = {
    "supply": "Теплоноситель",
    "heater_in": "Вход калорифера",
    "heater_out": "Выход калорифера",
    "rad_in": "Подача радиаторов",
    "rad_out": "Обратка радиаторов",
    "room": "Воздух",
    "other": "Другое",
}


def _sensor_fields():
    yield Field("sensors", "Сколько датчиков", 1, "count", min=1, max=BOILER_MAX_SENSORS, add="Добавить датчик", shift=True,
                hint="Котлом управляет «Теплоноситель». Таких датчиков может быть несколько — берётся самый горячий. "
                     "Не выбран ни один — самый горячий из тех, кому место не назначено.")
    places = list(_BOILER_PLACES)
    for i in range(BOILER_MAX_SENSORS):
        show, row = f"sensors>={i + 1}", ("sensors", i + 1)
        yield Field(f"sensor{i + 1}_id", f"Датчик {i + 1}", "", "sensor", show_if=show, row=row, col="col-12 col-sm-4")
        yield Field(f"sensor{i + 1}_place", "Где стоит", places[min(i, len(places) - 1)], "choice",
                    choices=tuple(_BOILER_PLACES.items()), show_if=show, row=row, col="col-6 col-sm-4")
        yield Field(f"sensor{i + 1}_name", "Своё название", "", "text", show_if=show, row=row, col="col-6 col-sm-4")


def _pressure_fields():
    places = list(_PRESSURE_PLACES)
    for i in range(BOILER_MAX_PRESSURE):
        n, show, row = i + 1, f"pressure_sensors>={i + 1}", ("pressure_sensors", i + 1)
        yield Field(f"press{n}_place", f"Датчик давления {n}: где стоит", places[i], "choice",
                    choices=tuple(_PRESSURE_PLACES.items()), show_if=show, row=row, col="col-12 col-sm-4")
        yield Field(f"press{n}_max", "Предел датчика", 5.0, min=1, max=25, unit="бар", show_if=show, row=row, col="col-6 col-sm-4",
                    hint="0,5 МПа — это 5 бар." if n == 1 else "")
        yield Field(f"press{n}_zero", "Поправка давления", 0.0, min=-2, max=2, unit="бар", show_if=show, row=row, col="col-6 col-sm-4",
                    hint="Прибавляется к показаниям: сверить с манометром." if n == 1 else "")


def _pump_fields():
    for n in range(2, BOILER_MAX_EXTRA_PUMPS + 2):
        show, row = f"pumps>={n - 1}", ("pumps", n - 1)
        yield Field(f"pump{n}_name", f"Насос {n}: название", f"Насос {n}", "text", show_if=show, row=row, col="col-12 col-sm-4")
        yield Field(f"pump{n}_place", "Что качает", "rad", "choice",
                    choices=(("rad", "Батареи"), ("heater", "Калорифер"), ("other", "Другое")),
                    show_if=show, row=row, col="col-6 col-sm-4")
        yield Field(f"pump{n}_on", f"Насос {n}: включать от", 55.0, min=20, max=90, unit="°C", show_if=show, row=row,
                    col="col-6 col-sm-4")


def _speed_fields():
    for i in range(BOILER_MAX_SPEEDS):
        show, row = f"{_WITH_FAN}&speeds>={i + 1}", ("speeds", i + 1)
        yield Field(f"stage{i + 1}_name", f"Скорость {i + 1}: название", _SPEED_NAMES[i], "text", show_if=show, row=row,
                    col="col-6")
        yield Field(f"stage{i + 1}_on", f"Скорость {i + 1}: включать от", _SPEED_ON[i], min=30, max=110,
                    unit="°C", show_if=show, row=row, col="col-6")


def _check_boiler(v: dict) -> str | None:
    on = [v[f"stage{i + 1}_on"] for i in range(v["speeds"])]
    if v["heating"] != "radiators" and any(b - a <= v["fan_hyst"] for a, b in zip(on, on[1:])):
        return _("Пороги скоростей должны возрастать, а разница между ними — быть больше гистерезиса.")
    chosen = [(v[f"sensor{i + 1}_id"], v[f"sensor{i + 1}_place"]) for i in range(v["sensors"])
              if v[f"sensor{i + 1}_id"]]
    if len({sensor for sensor, _place in chosen}) != len(chosen):
        return _("Один и тот же датчик выбран в двух местах.")
    if sum(place == "heater_in" for _sensor, place in chosen) > 1:
        return _("На входе калорифера может быть только один датчик.")
    around = [v[f"press{i + 1}_place"] for i in range(v["pressure_sensors"])]
    if around.count("filter_in") > 1 or around.count("filter_out") > 1:
        return _("До фильтра и после него — по одному датчику давления.")
    if v["pressure_sensors"] and v["pressure_high"]:
        if v["pressure_low"] >= v["pressure_high"]:
            return _("Низкое давление должно быть меньше высокого.")
        if v["pressure_high"] >= v["press1_max"]:
            return _("Высокое давление должно быть меньше предела датчика.")
    if v["rate_fast"] <= v["rate_normal"]:
        return _("Быстрый рост должен быть больше обычного.")
    if v["frost"] + v["safety_hyst"] >= v["pump_target"] - v["pump_hyst"]:
        return _("Порог насоса слишком близко к защите от замерзания.")
    if 0 < v["mix_every"] <= v["mix_run"]:
        return _("Прокачка должна быть короче, чем время между её включениями.")
    if v["ten"]:
        if v["pumps"] >= BOILER_MAX_EXTRA_PUMPS:
            return _("ТЭН занимает выход насоса 4: дополнительных насосов с ним — не больше двух.")
        if v["ten_off"] <= v["ten_on"]:
            return _("ТЭН должен выключаться при температуре выше той, при которой включается.")
        if v["ten_max"] < v["ten_off"]:
            return _("Предел у котла не может быть меньше, чем «Греть до».")
        if v["ten_max"] >= v["pump_target"] - v["pump_hyst"]:
            return _("Предел ТЭНа должен быть ниже порога насоса.")
    return None


def _clean_boiler_state(raw: dict) -> dict:
    alarms, pumps, ps = raw.get("alarms"), raw.get("pumps"), raw.get("ps")
    return {
        "t": _number(raw.get("t"), -55, 125),
        "fan": int(_number(raw.get("fan"), 0, BOILER_MAX_SPEEDS) or 0),
        "rate": _number(raw.get("rate"), -500, 500),
        "pump_on": raw.get("pump_on") is True,
        # насосы 2–4; прошивка до 1.2.0 их не присылает
        "pumps": [on is True for on in pumps[:BOILER_MAX_EXTRA_PUMPS]] if isinstance(pumps, list) else [],
        # бар; прошивка до 1.4.0 их не присылает
        "ps": [_number(p, 0, 30) for p in ps[:BOILER_MAX_PRESSURE]] if isinstance(ps, list) else [],
        "dp": _number(raw.get("dp"), -5, 5),          # бар, перепад на фильтре; при остановке — последний
        "flow": _number(raw.get("flow"), 0, 1000),    # л/мин, только счётчик импульсов
        "flowing": raw.get("flowing") if isinstance(raw.get("flowing"), bool) else None,
        "draw": raw.get("draw") is True,
        "fan_wait": raw.get("fan_wait") is True,
        "ten": raw.get("ten") if isinstance(raw.get("ten"), bool) else None,    # None — ТЭНа нет
        "mixing": raw.get("mixing") is True,          # холодно: насосы работают с перерывами
        "is_manual": isinstance(raw.get("manual"), dict),
        "alarms": [code for code in _BOILER_ALARMS if isinstance(alarms, list) and code in alarms],
        "sensors": _sensors(raw.get("sensors")),
    }


def _boiler_idle(state: dict) -> bool:
    """Котёл холодный и не растапливается: при перезагрузке реле отпускают."""
    return (state["t"] is not None and state["t"] < 40 and state["rate"] is not None and state["rate"] < 0.1
            and state["fan"] == 0 and not state["is_manual"]
            and all(code.startswith("pressure_") or code == "filter" for code in state["alarms"]))


def _clean_boiler_manual(form, config: dict) -> dict:
    def pick(key, high):
        raw = form.get(key, "")
        return int(raw) if raw.isascii() and raw.isdigit() and int(raw) <= high else -1
    extra = {f"pump{n}": pick(f"pump{n}", 1) for n in range(2, config["pumps"] + 2)}
    if config["ten"]:
        extra["ten"] = pick("ten", 1)
    return {"fan": pick("fan", config["speeds"] if config["heating"] != "radiators" else -1), "pump": pick("pump", 1), **extra}


def _boiler_alarm_text(state: dict) -> str:
    t = "неизвестна" if state.get("t") is None else f"{state['t']:.1f} °C".replace(".", ",")
    return f"Температура теплоносителя: {t}."


BOILER = Kind(
    code="boiler", label="Твердотопливный котёл", icon="fire", alarms=_BOILER_ALARMS, rare_alarms=frozenset({"no_flow", "filter"}),
    check=_check_boiler, clean_state=_clean_boiler_state, clean_manual=_clean_boiler_manual, is_idle=_boiler_idle, alarm_text=_boiler_alarm_text,
    places=_BOILER_PLACES, pressure_places=_PRESSURE_PLACES, history=boiler_history, has_guide=True, drawings=boiler_drawings,
    groups=(
        ("Отопление", (
            Field("heating", "Что греет котёл", "heater", "choice",
                  choices=(("heater", "Калорифер"), ("radiators", "Батареи"), ("both", "Калорифер и батареи"))),
        )),
        ("Подключение реле", (
            Field("relay_active_low", "Реле включаются низким уровнем", True, "bool",
                  hint="Так устроено большинство релейных плат."),
            Field("pump_nc", "Насосы через нормально замкнутый контакт", False, "bool",
                  hint="Насосы работают и тогда, когда модуль обесточен."),
        )),
        ("Датчики температуры", tuple(_sensor_fields())),
        ("Калорифер", (
            Field("speeds", "Число скоростей, без «выкл»", 3, "count", min=1, max=BOILER_MAX_SPEEDS, add="Добавить скорость", show_if=_WITH_FAN),
            *_speed_fields(),
            Field("fan_hyst", "Гистерезис", 3.0, min=0.5, max=20, unit="°C", show_if=_WITH_FAN,
                  hint="Скорость снижается, когда температура опустилась ниже её порога на столько градусов."),
            Field("fan_down_delay", "Задержка снижения скорости", 180, "int", min=0, max=900, unit="сек", show_if=_WITH_FAN),
            Field("fan_pause", "Пауза между скоростями", 0.5, min=0.3, max=10, unit="сек", show_if=_WITH_FAN,
                  hint="Все реле отключены, чтобы две скорости не включились вместе."),
        )),
        ("ПИД и разгон котла", (
            Field("lead", "Опережение", 600, "int", min=0, max=3600, unit="сек",
                  hint="Скорость выбирается по температуре, которая будет через это время, если котёл продолжит "
                       "греться так же. По ней же — тревога о разгоне. 0 — без опережения."),
            Field("lead_max", "Опережение: не больше", 15.0, min=0, max=40, unit="°C",
                  hint="Чтобы скачок температуры от включения насоса не приняли за разгон."),
            Field("rate_tau", "Сглаживание роста", 120, "int", min=10, max=600, unit="сек",
                  hint="Меньше — быстрее заметит рост, больше — меньше ложных переключений."),
            Field("work_temp", "Рабочая температура", 90.0, min=40, max=110, unit="°C", show_if=_WITH_FAN,
                  hint="Если держится выше, скорость со временем прибавится."),
            Field("ki", "Скорость прибавки", 0.1, min=0, max=5, unit="°C/мин на °C", show_if=_WITH_FAN,
                  hint="0 — не прибавлять."),
            Field("integral_max", "Прибавка: не больше", 20.0, min=0, max=40, unit="°C", show_if=_WITH_FAN),
        )),
        ("Циркуляционные насосы", (
            Field("pump_target", "Включать от", 55.0, min=20, max=90, unit="°C",
                  hint="Основной насос. При работающем калорифере включён всегда, как и дополнительный насос калорифера."),
            Field("pump_hyst", "Гистерезис насоса", 3.0, min=0.5, max=20, unit="°C"),
            Field("pumps", "Дополнительных насосов", 0, "count", min=0, max=BOILER_MAX_EXTRA_PUMPS,
                  add="Добавить насос",
                  hint="Дополнительные, кроме основного, у котла. Нужна прошивка 1.2.0 или новее."),
            *_pump_fields(),
        )),
        ("Подогрев ТЭНом", (
            Field("ten", "Есть ТЭН", False, "bool",
                  hint="Если залита вода: не даёт ей замёрзнуть, пока котёл не топят. Подключается через контактор к выходу "
                       "насоса 4, поэтому дополнительных насосов — не больше двух. Нужна прошивка 1.7.0 или новее."),
            Field("ten_on", "Греть, если холоднее", 5.0, min=-35, max=39, unit="°C", show_if=_WITH_TEN,
                  hint="По самому холодному из датчиков воды: у котла, калорифера и батарей. Тревога «может замёрзнуть» "
                       "придёт, если станет ещё на 2 градуса холоднее."),
            Field("ten_off", "Греть до", 6.0, min=-34, max=40, unit="°C", show_if=_WITH_TEN,
                  hint="Чтобы вода не замёрзла, хватает 5–6 °C. Больше — больше расход электричества."),
            Field("ten_max", "У котла не теплее", 15.0, min=-30, max=40, unit="°C", show_if=_WITH_TEN,
                  hint="Предел для ТЭНа, и в ручном режиме тоже: у котла вода теплее, чем в батареях."),
            Field("ten_hold", "Не теплеет: сообщить через", 60, "int", min=10, max=240, unit="мин", show_if=_WITH_TEN,
                  hint="ТЭН включён, а за это время не стало теплее на градус."),
        )),
        ("Датчик на входе калорифера или батарей", (
            Field("heater_min", "Не дуть, пока вход холоднее", 40.0, min=0, max=70, unit="°C", show_if=_WITH_FAN,
                  hint="Насос при этом работает. С рабочей температуры котла вентилятор включится всё равно. "
                       "0 — не ждать."),
            Field("flow_check", "Следить, доходит ли тепло", True, "bool",
                  hint="Тревога, если котёл горячий, а вход холодный. Выключается с прошивки 1.4.1."),
            Field("flow_from", "Проверять проток, когда котёл горячее", 75.0, min=40, max=110, unit="°C",
                  show_if="flow_check:1",
                  hint="Градусов на 15 выше открытия термоклапана: пока он закрыт, вода идёт мимо и вход холодный."),
            Field("flow_gap", "Протока нет, если вход холоднее котла на", 20.0, min=5, max=60, unit="°C", show_if="flow_check:1",
                  hint="Вход — «Вход калорифера», а если калорифера нет — «Подача радиаторов»."),
            Field("flow_hold", "Сообщить через", 600, "int", min=60, max=3600, unit="сек", show_if="flow_check:1"),
        )),
        ("Давление и проток", (
            Field("pressure_sensors", "Датчиков давления", 0, "count", min=0, max=BOILER_MAX_PRESSURE, add="Добавить датчик давления",
                  hint="Выход 0,5–4,5 В, выводы 3, 5 и 7, через делители. С датчиками до и после фильтра модуль "
                       "следит за засором сетки. Нужна прошивка 1.4.0 или новее."),
            *_pressure_fields(),
            Field("pressure_low", "Низкое давление", 0.3, min=0, max=25, unit="бар", show_if=_WITH_PRESSURE,
                  hint="По датчику 1. Ниже полминуты — тревога. 0 — не следить."),
            Field("pressure_high", "Высокое давление", 1.3, min=0, max=25, unit="бар", show_if=_WITH_PRESSURE,
                  hint="По датчику 1. Выше полминуты — тревога. Ставить ниже предохранительного клапана. 0 — не следить."),
            Field("filter_rise", "Фильтр пора чистить, если перепад вырос на", 0.1, min=0.02, max=1, unit="бар",
                  show_if="pressure_sensors>=2",
                  hint="Нужны датчики «До фильтра» и «После фильтра». Их разницу при стоящих насосах модуль "
                       "считает погрешностью и вычитает сам."),
            Field("filter_clean", "Перепад на чистом фильтре", 0.0, min=0, max=1, unit="бар",
                  show_if="pressure_sensors>=2",
                  hint="Запоминается кнопкой под схемой, когда сетка чистая, а насос работает."),
            Field("flow_sensor", "Датчик протока", "none", "choice",
                  choices=(("none", "Нет"), ("contact", "Реле протока, контакт"), ("pulse", "Счётчик импульсов")),
                  hint="Вывод 39. Ставить на трубу основного насоса. Нужна прошивка 1.4.0 или новее."),
            Field("flow_pulses", "Импульсов на литр", 396.0, min=1, max=10000, show_if="flow_sensor:pulse",
                  hint="Из описания датчика. Если там «F = 6,6 × Q», умножить 6,6 на 60."),
            Field("stall_min", "Протока нет, если меньше", 3.0, min=0.1, max=100, unit="л/мин",
                  show_if="flow_sensor:pulse"),
            Field("stall_hold", "Насос включён, а протока нет: сообщить через", 60, "int", min=10, max=900, unit="сек",
                  show_if="flow_sensor:contact,pulse"),
        )),
        ("Датчик в змеевике ГВС", (
            Field("draw_guard", "Не верить резкому падению температуры", True, "bool",
                  hint="Когда открывают горячую воду, змеевик остывает, а котёл — нет: скорость и насос остаются "
                       "как были."),
            Field("draw_drop", "Резкое падение — быстрее", 3.0, min=1, max=60, unit="°C/мин"),
            Field("draw_hold", "Удерживать не дольше", 1200, "int", min=60, max=7200, unit="сек",
                  hint="Отсчёт — с последнего падения. Прогрелся датчик раньше — удержание снимется само."),
        )),
        ("Тревога о разгоне", (
            Field("runaway_hold", "Ждать на полной скорости", 300, "int", min=0, max=3600, unit="сек",
                  hint="Без калорифера — при включённом насосе."),
            Field("runaway_rate", "Если растёт быстрее", 0.2, min=0.05, max=10, unit="°C/мин",
                  hint="Уведомление придёт, если при таком росте температура за время опережения дойдёт до перегрева."),
        )),
        ("Защита", (
            Field("overheat", "Перегрев", 100.0, min=70, max=115, unit="°C",
                  hint="Все насосы и калорифер — на полную, даже в ручном режиме."),
            Field("frost", "Замерзание", 5.0, min=-40, max=15, unit="°C",
                  hint="Ниже этой температуры — тревога и прокачка. Для воды — 5, для тосола — градусов на 5–10 "
                       "выше его замерзания. Ниже нуля — с прошивки 1.4.1."),
            Field("mix_every", "Прокачка на холоде: раз в", 20, "int", min=0, max=240, unit="мин",
                  hint="Насосы не работают постоянно, а перемешивают остывшую воду. 0 — без перерывов: так нужно "
                       "проточному ТЭНу. До прошивки 1.7.0 насосы работают без перерывов."),
            Field("mix_run", "Прокачка на холоде: по", 3, "int", min=1, max=60, unit="мин",
                  hint="Чтобы вода успела обойти всю систему."),
            Field("safety_hyst", "Гистерезис защиты", 3.0, min=0.5, max=15, unit="°C",
                  hint="На сколько градусов должно отпустить, чтобы снять перегрев или защиту от замерзания."),
            Field("sensor_timeout", "Датчик отказал, если молчит", 10, "int", min=5, max=120, unit="сек"),
            Field("alarm_repeat", "Об одной аварии не чаще", 30, "int", min=5, max=1440, unit="мин", device=False,
                  hint="О засоре фильтра и о том, что тепло не доходит, — не чаще раза в 12 часов."),
            Field("fail_stage", "Калорифер при отказе датчика: не ниже скорости", 3, "int", min=0, max=BOILER_MAX_SPEEDS,
                  show_if=_WITH_FAN,
                  hint="0 — выкл. Скорость, которая была до отказа, не снижается, насосы работают постоянно."),
        )),
        ("Показ на странице", (
            Field("rate_normal", "Обычный рост от", 0.5, min=0.05, max=20, unit="°C/мин", device=False,
                  hint="Медленнее — умеренно."),
            Field("rate_fast", "Быстрый рост от", 0.9, min=0.05, max=20, unit="°C/мин", device=False),
            Field("mode_temp", "Выход на режим от", 80.0, min=45, max=110, unit="°C", device=False,
                  hint="Отметка на графике и в событиях."),
            Field("volume", "Воды в котле и системе", 0, "int", min=0, max=10000, unit="л", device=False,
                  hint="Покажем, сколько лишнего тепла не снимает отопление. 0 — не показывать."),
        )),
        _screen(not_on=("c5", "c6")),
        ("Обновление прошивки", (
            Field("auto_update", "Обновлять автоматически", False, "bool", device=False,
                  hint="Только при простое: котёл холоднее 40 °C и не греется, калорифер выключен, нет ручного режима "
                       "и тревог, кроме давления и фильтра. Не вышло — повтор только кнопкой или со следующей версией."),
        )),
    ),
)


# ---------------------------------------------------------------------------
# Погода: BMP280 или BME280 (firmware/modules/weather)
# ---------------------------------------------------------------------------

_WEATHER_ALARMS = {"sensor": "Датчик погоды не отвечает", "battery": "Батарея садится — пора зарядить или заменить",
                   "battery_off": "Батарея разряжена — модуль выключился, пока её не зарядят"}
_NARODMON = "narodmon:1"
_SOURCES = (("none", "Не измерять"), ("liion", "Аккумулятор 18650, до 4,2 В"), ("krona", "Крона, 9 В"),
            ("lead", "Свинцовый аккумулятор, 12 В"), ("other", "Другой источник"))
_MEASURED = "battery:liion,krona,lead,other"
# Делитель 1000 + 150 кОм — до 19 В: с запасом на зарядку свинцового (14,8 В)
_SOURCE_PRESETS = {
    "liion": {"battery_low": 3.4, "battery_stop": 3.1, "battery_top": 220, "battery_bottom": 220},
    "krona": {"battery_low": 7, "battery_stop": 6.2, "battery_top": 1000, "battery_bottom": 150},
    "lead": {"battery_low": 12, "battery_stop": 11.6, "battery_top": 1000, "battery_bottom": 150},
}
WEATHER_ADC_MAX = 2.5       # В, предел измерения на выводе платы


def _check_weather(v: dict) -> str | None:
    if v["battery"] == "none":
        return None
    if v["battery_stop"] and v["battery_stop"] >= v["battery_low"]:
        return _("Напряжение выключения должно быть меньше напряжения предупреждения.")
    limit = WEATHER_ADC_MAX * (1 + v["battery_top"] / v["battery_bottom"])
    if v["battery_low"] >= limit:
        return _("С таким делителем измеряется не больше {limit} В — проверьте резисторы.", limit=f"{limit:.1f}")
    return None


def _printable(value, limit: int) -> str:
    return "".join(c for c in value if c.isprintable())[:limit] if isinstance(value, str) else ""


def _clean_weather_state(raw: dict) -> dict:
    alarms, nm = raw.get("alarms"), raw.get("nm")
    if isinstance(nm, dict):
        nm = {
            "every": int(_number(nm.get("every"), 1, 60) or 0),
            "result": nm.get("result") if nm.get("result") in ("ok", "interval", "error", "net") else "",
            "ago": int(_number(nm.get("ago"), 0, 5_000_000) or 0),       # с
            "text": _printable(nm.get("text"), 60),                      # ответ сервера narodmon
            "command": _printable(nm.get("command"), 60),
            "commands": int(_number(nm.get("commands"), 0, 1_000_000) or 0),
        }
    else:
        nm = None
    return {
        "t": _number(raw.get("t"), -65, 110),
        "h": _number(raw.get("h"), 0, 100),
        "p": _number(raw.get("p"), 200, 1200),      # гПа
        "chip": raw.get("chip") if raw.get("chip") in ("BMP280", "BME280") else "",
        "alarms": [code for code in _WEATHER_ALARMS if isinstance(alarms, list) and code in alarms],
        "nm": nm,
        "bat": _number(raw.get("bat"), 0, 80),      # В
        "sleep": int(_number(raw.get("sleep"), 1, 120) or 0),   # мин между пробуждениями, 0 — не спит
    }


def _weather_alarm_text(state: dict) -> str:
    lines = ["Проверьте питание и провода датчика."] if "sensor" in state["alarms"] else []
    if state["bat"] is not None and {"battery", "battery_off"} & set(state["alarms"]):
        lines.append(f"Напряжение батареи: {state['bat']:.2f} В.".replace(".", ",", 1))
    return " ".join(lines)


WEATHER = Kind(
    code="weather", label="Погода", icon="cloud-sun", alarms=_WEATHER_ALARMS, rare_alarms=frozenset(_WEATHER_ALARMS),
    check=_check_weather, clean_state=_clean_weather_state, is_idle=lambda state: not {"battery", "battery_off"} & set(state["alarms"]),
    alarm_text=_weather_alarm_text, history=weather_history, has_guide=True,
    groups=(
        ("Поправки", (
            Field("t_zero", "Температура: поправка", 0.0, min=-20, max=20, unit="°C",
                  hint="Прибавляется к показаниям: сверить с точным термометром."),
            Field("h_zero", "Влажность: поправка", 0.0, min=-50, max=50, unit="%", hint="Только BME280."),
            Field("p_zero", "Давление: поправка", 0.0, min=-50, max=50, unit="мм рт. ст."),
        )),
        ("Питание от батареи", (
            Field("sleep", "Спать между измерениями", False, "bool", col="col-12",
                  hint="Модуль просыпается, измеряет, отправляет и снова засыпает. Новые настройки, сети и обновления "
                       "получает, когда проснётся. Разбудить сразу — кнопкой, см. «Схему и сборку»."),
            Field("sleep_every", "Просыпаться раз в", 15, "int", min=5, max=120, unit="мин", show_if="sleep:1",
                  hint="Чем реже, тем дольше работает батарея."),
            Field("battery", "Измерять напряжение", "none", "choice", col="col-12 col-sm-6", choices=_SOURCES, presets=_SOURCE_PRESETS,
                  hint="Нужен делитель из двух резисторов, см. «Схему и сборку». Выбор источника подставляет обычные для него значения."),
            Field("battery_low", "Предупредить, если ниже", 3.4, min=0, max=60, unit="В", show_if=_MEASURED),
            Field("battery_stop", "Выключиться, если ниже", 3.1, min=0, max=60, unit="В", show_if=f"{_MEASURED}&sleep:1",
                  hint="Дальше модуль только раз в час проверяет, не зарядили ли батарею. 0 — работать до конца."),
            Field("battery_top", "Резистор к плюсу", 220.0, min=1, max=10000, unit="кОм", show_if=_MEASURED),
            Field("battery_bottom", "Резистор к минусу", 220.0, min=1, max=1000, unit="кОм", show_if=_MEASURED),
            Field("battery_zero", "Напряжение: поправка", 0.0, min=-5, max=5, unit="В", show_if=_MEASURED,
                  hint="Прибавляется к показаниям: сверить с мультиметром."),
        )),
        ("Народный мониторинг", (
            Field("narodmon", "Передавать показания на narodmon.ru", False, "bool", col="col-12",
                  hint="Модуль отправляет их сам, минуя сайт кооператива. На narodmon.ru добавьте устройство с ID, "
                       "который появится на странице модуля. Показания и место на карте там видны всем."),
            Field("nm_name", "Название на narodmon.ru", "", "text", show_if=_NARODMON),
            Field("nm_every", "Отправлять раз в", 10, "int", min=5, max=60, unit="мин", show_if=_NARODMON,
                  hint="Чаще пяти минут narodmon.ru не принимает. Если модуль спит — отправит, когда проснётся."),
            Field("nm_commands", "Выполнять команды с narodmon.ru", False, "bool", show_if=_NARODMON, col="col-12",
                  hint="interval=600 — отправлять раз в столько секунд, от 300 до 3600, до перезагрузки или смены настроек; "
                       "reboot=1 — перезагрузить модуль. Связь с narodmon.ru не шифруется."),
        )),
        _screen("Пока модуль спит от батареи, экран не работает. Подключение — «Схема и сборка»."),
        ("Обновление прошивки", (
            Field("auto_update", "Обновлять автоматически", False, "bool", device=False,
                  hint="Показания прервутся меньше чем на минуту. С севшей батареей не обновляется. Не вышло — повтор только кнопкой или со следующей версией."),
        )),
    ),
)

# ---------------------------------------------------------------------------
# Пульт (firmware/modules/remote), кнопки — app/module_remote.py
# ---------------------------------------------------------------------------

def _clean_remote_state(raw: dict) -> dict:
    ble = raw.get("ble")
    return {
        "alarms": [],
        "learning": int(_number(raw.get("learning"), 0, 2**31) or 0),   # номер команды, пока приёмник слушает
        "ble": {"on": ble.get("on") is True, "paired": ble.get("paired") is True, "connected": ble.get("connected") is True,
                "pairing": int(_number(ble.get("pairing"), 0, 600) or 0)} if isinstance(ble, dict) else None,
    }


REMOTE = Kind(
    code="remote", label="Пульт", icon="phone-vibrate", check=lambda values: None, clean_state=_clean_remote_state,
    is_idle=lambda state: not state["learning"] and not (state["ble"] or {}).get("pairing"),
    alarm_text=lambda state: "", has_guide=True, poll=(1, 10),
    groups=(
        ("ИК-пульт", (
            Field("carrier", "Частота сигнала", "38", "choice", choices=(("36", "36 кГц"), ("38", "38 кГц"), ("40", "40 кГц"), ("56", "56 кГц")),
                  hint="Почти у всей техники 38. Менять, если записанные кнопки не срабатывают: Philips — 36, Sony — 40."),
        )),
        ("Bluetooth", (
            Field("bluetooth", "Пульт по Bluetooth", False, "bool", col="col-12", not_on=("s2mini",),
                  hint="Для телевизоров и приставок с Android TV и другой техники, к которой подключается Bluetooth-клавиатура. "
                       "После включения модуль перезагрузится."),
            Field("ble_name", "Название в списке Bluetooth", "Garage remote", "text", show_if="bluetooth:1", not_on=("s2mini",)),
        )),
        _screen(),
        ("Обновление прошивки", (
            Field("auto_update", "Обновлять автоматически", False, "bool", device=False,
                  hint="Пульт не будет работать меньше минуты. Не вышло — повтор только кнопкой или со следующей версией."),
        )),
    ),
)

KINDS: dict[str, Kind] = {kind.code: kind for kind in (BOILER, WEATHER, REMOTE)}
