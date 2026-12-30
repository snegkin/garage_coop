"""Платы, на которых собираются модули автоматики. Выводы — те же, что в
firmware/modules/<вид>/pins.h, сверяет tests/test_module_boards.py.

Код платы вшит в прошивку, модуль сообщает его сайту: файл для одной платы на
другую не предлагается, даже если чип тот же, — выводы реле у них разные."""
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Board:
    code: str
    label: str
    chip: str               # как в esptool --chip
    chip_label: str         # как в списке esptool-js
    chip_id: int            # в заголовке образа
    usb: str
    power: str              # вывод 5 В
    boot: str               # подписи кнопок
    reset: str
    led: str
    pins: dict = field(default_factory=dict)   # вид модуля -> {что: вывод или выводы}
    screen: tuple = ()      # выводы экрана: SDA (D1), SCL (D0), DC — board.h
    note: str = ""
    battery: bool = False   # годится для питания от батареи
    checked: bool = False   # проверена на живой плате


def _boiler(sensors, pump, flow, fan, extra, pressure) -> dict:
    return {"sensors": sensors, "pump": pump, "flow": flow, "fan": fan, "extra": extra, "pressure": pressure}


def _weather(sda, scl, battery, wake) -> dict:
    return {"sda": sda, "scl": scl, "battery": battery, "wake": wake}


def _remote(ir_led, ir_receiver) -> dict:
    return {"ir_led": ir_led, "ir_receiver": ir_receiver}


BOARDS = {b.code: b for b in (
    Board("s2mini", "WeMos S2 Mini", "esp32s2", "ESP32-S2", 2, "USB-C", "VBUS", "0", "RST", "синий",
          {"boiler": _boiler(16, 18, 39, (33, 35, 37, 38, 40), (9, 11, 12), (3, 5, 7)), "weather": _weather(33, 35, 7, 0), "remote": _remote(33, 35)}, screen=(8, 10, 13),
          battery=True, checked=True),
    Board("esp32", "ESP32 DevKit", "esp32", "ESP32", 0, "Micro-USB или USB-C", "VIN (5V)", "BOOT", "EN", "синий; есть не на всех платах",
          {"boiler": _boiler(4, 25, 33, (18, 19, 21, 22, 23), (26, 27, 32), (34, 35, 36)), "weather": _weather(21, 22, 34, 0), "remote": _remote(25, 33)}, screen=(13, 14, 16),
          note="С модулем ESP-WROOM-32, 30 или 38 выводов. Вывод 36 бывает подписан VP."),
    Board("s3", "ESP32-S3-DevKitC-1", "esp32s3", "ESP32-S3", 9, "USB-C, разъём UART", "5V", "BOOT", "RST", "цветной, горит зелёным",
          {"boiler": _boiler(8, 14, 18, (9, 10, 11, 12, 13), (15, 16, 17), (4, 5, 6)), "weather": _weather(8, 9, 4, 0), "remote": _remote(8, 9)}, screen=(1, 2, 21),
          note="Подходит с памятью N8, N8R8, N16R8. На платах версии 1.1 светодиод подключён к другому выводу и гореть не будет."),
    Board("c3", "ESP32-C3 SuperMini", "esp32c3", "ESP32-C3", 5, "USB-C", "5V", "BOOT", "RST", "синий",
          {"weather": _weather(6, 7, 3, 4), "remote": _remote(6, 7)}, screen=(0, 1, 10),
          note="Для котла не хватает выводов."),
    Board("c6", "ESP32-C6-DevKitC-1", "esp32c6", "ESP32-C6", 13, "USB-C, разъём UART", "5V", "BOOT", "RST", "цветной, горит зелёным",
          {"boiler": _boiler(3, 23, 7, (18, 19, 20, 21, 22), (10, 11, 6), (0, 1, 2)), "weather": _weather(6, 7, 2, 3), "remote": _remote(6, 7)}, screen=(18, 19, 20)),
    Board("c5", "ESP32-C5-DevKitC-1", "esp32c5", "ESP32-C5", 23, "USB-C, разъём UART", "5V", "BOOT", "RST", "цветной, горит зелёным",
          {"boiler": _boiler(5, 25, 6, (8, 9, 10, 23, 24), (0, 1, 7), (2, 3, 4)), "weather": _weather(23, 24, 4, 5), "remote": _remote(23, 24)}, screen=(8, 9, 10),
          note="Кроме 2,4 ГГц подключается и к Wi-Fi 5 ГГц."),
)}
DEFAULT = "s2mini"      # прошивки до 1.6.0 о плате не сообщают: другой тогда не было


def for_kind(kind: str) -> list[Board]:
    return [b for b in BOARDS.values() if kind in b.pins]


def parse(kind: str, code: str | None) -> Board:
    """Плата из адреса страницы; непонятное — по умолчанию."""
    board = BOARDS.get(code or "")
    return board if board and kind in board.pins else BOARDS[DEFAULT]
