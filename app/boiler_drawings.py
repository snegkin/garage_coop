"""Чертежи модуля котла для страницы «Схема и сборка» — под выбранный вариант.

Плата одна на все варианты: лишнее на ней бледное, его не паяют. Проводники
прокладывает route(), check() проверяет обрывы и замыкания для варианта —
все сочетания перебирает tests/test_boiler_drawings.py.

Лицензия — MIT, как у прошивок (firmware/LICENSE).
"""
import functools
import heapq
from dataclasses import dataclass

from .module_boards import BOARDS, DEFAULT, Board
from .module_boards import parse as parse_board

HEATING = {"heater": "Калорифер", "radiators": "Батареи", "both": "Калорифер и батареи"}
L, N, PE, V5, G, SIG, INK = "#8a4b1f", "#1769c2", "#2e9e3f", "#d01f1f", "#222", "#d98200", "#111"
LOW, HIGH = "#eef6ee", "#fdf1ec"


@dataclass(frozen=True)
class Build:
    """Что собирает человек."""
    heating: str = "heater"     # heater | radiators | both
    pumps: int = 0              # кроме основного, 0..3
    pressure: int = 0           # датчиков, 0..3
    flow: str = "none"          # none | contact | pulse
    board: str = DEFAULT        # app/module_boards.py
    ten: bool = False           # подогрев ТЭНом: занимает выход насоса 4

    @property
    def hw(self) -> Board:
        return BOARDS[self.board]

    @property
    def pins(self) -> dict:
        return self.hw.pins["boiler"]

    @property
    def has_layout(self) -> bool:
        """Монтажная плата нарисована под размеры и выводы WeMos S2 Mini."""
        return self.board == DEFAULT

    @property
    def fan(self) -> bool:
        return self.heating != "radiators"

    @property
    def args(self) -> dict:
        """Вариант — в адрес страницы."""
        return {"heating": self.heating, "pumps": self.pumps, "pressure": self.pressure, "flow": self.flow, "board": self.board,
                "ten": int(self.ten)}

    @property
    def second_relay(self) -> bool:
        return self.fan and (self.pumps > 0 or self.ten)

    @property
    def tags(self) -> frozenset:
        """Какие части платы нужны."""
        return frozenset({"base"} | ({"fan"} if self.fan else set()) | {f"p{n}" for n in range(2, self.pumps + 2)} | ({"p4"} if self.ten else set())
                         | ({"mod2"} if self.second_relay else set()) | {f"pr{n}" for n in range(1, self.pressure + 1)}
                         | ({"flow"} if self.flow != "none" else set()))

    @property
    def relays(self) -> list[tuple]:
        """(модуль реле, вход, реле, вывод платы, что включает)."""
        rows = [(1, f"IN{i + 1}", f"K{i + 1}", str(self.pins["fan"][i]), what)
                for i, what in enumerate(("мин", "норм", "макс"))] if self.fan else []
        extra = [((2, f"IN{i + 1}", f"K{i + 5}") if self.fan else (1, f"IN{i + 1}", f"K{i + 1}")) + (str(self.pins["extra"][i]), what)
                 for i, what in [*((i, f"насос {i + 2}") for i in range(self.pumps)), *([(2, "ТЭН")] if self.ten else [])]]
        main = (1, "IN4", "K4", str(self.pins["pump"]), "основной насос")
        return sorted([*rows, main, *extra])

    @property
    def sensors(self) -> list[str]:
        return ["котёл", *(["вход калорифера", "выход калорифера"] if self.fan else []),
                *(["подача батарей", "обратка батарей"] if self.heating != "heater" else [])]


class Sheet:
    def __init__(self):
        self.o = []

    def wire(self, c, *p, width=2.6, extra=""):
        self.o.append(f'<polyline points="{" ".join(f"{x},{y}" for x, y in p)}" fill="none" stroke="{c}" stroke-width="{width}"{extra}/>')

    def dot(self, c, x, y):
        self.o.append(f'<circle cx="{x}" cy="{y}" r="4.5" fill="{c}"/>')

    def text(self, x, y, s, a="start", z=15, b=False, c=INK, halo=""):
        self.o.append(f'<text x="{x}" y="{y}" text-anchor="{a}" font-size="{z}" fill="{c}"'
                      + (' font-weight="700"' if b else "")
                      + (f' paint-order="stroke" stroke="{halo}" stroke-width="5"' if halo else "") + f'>{s}</text>')

    def box(self, x, y, w, h, fill="#fff", dash=False):
        self.o.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="6" fill="{fill}" stroke="#333" stroke-width="1.6"'
                      + (' stroke-dasharray="7 5"' if dash else "") + "/>")

    def zone(self, w, h, fill):
        self.o.append(f'<rect x="4" y="4" width="{w - 8}" height="{h - 8}" rx="10" fill="{fill}"/>')

    def pin(self, x, y):
        self.o.append(f'<circle cx="{x}" cy="{y}" r="5" fill="#fff" stroke="{INK}" stroke-width="1.8"/>')

    def part(self, x, y, w, h):
        self.o.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" fill="#fff" stroke="{INK}" stroke-width="1.8"/>')

    def path(self, d, width=2.4, fill="none"):
        self.o.append(f'<path d="{d}" stroke="{INK}" stroke-width="{width}" fill="{fill}"/>')

    def svg(self, w, h, x=0, y=0):
        return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{x} {y} {w} {h}" '
                "font-family=\"Arial,'Liberation Sans',sans-serif\">" + "".join(self.o) + "</svg>")


# ---------------------------------------------------------------------------
# Схемы
# ---------------------------------------------------------------------------

def low(build: Build) -> str:
    """Низкое напряжение: питание, датчики температуры, входы реле."""
    s = Sheet()
    modules = {n: [r for r in build.relays if r[0] == n] for n in (1, 2)}
    top = {1: 135}
    top[2] = top[1] + 110 + 36 * len(modules[1])
    count = len(build.sensors)
    last = top[2] + 90 + 36 * len(modules[2]) if build.second_relay else top[2]
    h = int(max(last, 160 + 72 * (count + 1)) + 15)
    s.zone(1000, h, LOW)
    s.box(390, 25, 180, h - 55)
    s.text(480, 172, build.hw.label, "middle", 16 if len(build.hw.label) < 15 else 14, True)
    s.text(480, 190, "места выводов условные", "middle", 12)
    # питание
    s.box(750, 25, 230, 85, "#f6f7f9")
    s.text(970, 62, "Блок питания", "end", 15, True)
    s.text(970, 82, "5 В, 2 А", "end", 14)
    for y, c, pin, sign in ((50, V5, build.hw.power, "+"), (90, G, "GND", "−")):
        s.text(560, y + 5, pin, "end", 15, True)
        s.wire(c, (570, y), (750, y))
        s.text(760, y + 5, sign, z=16, b=True)
    s.dot(V5, 610, 50), s.dot(G, 610, 90)
    s.wire(V5, (610, 50), (610, 66)), s.wire(G, (610, 74), (610, 90))
    s.path("M596 66h28M596 74h28")
    s.text(630, 75, "C5", z=14)
    # модули реле
    end = top[2] + 25 if build.second_relay else top[1] + 20
    for x, c, y, dy in ((710, V5, 50, 0), (680, G, 90, 28)):
        s.dot(c, x, y)
        s.wire(c, (x, y), (x, end + dy + (0 if not build.second_relay else -5)))
    for n, rows in modules.items():
        if not rows:
            continue
        y = top[n]
        s.box(750, y, 230, 75 + 36 * len(rows), dash=True)
        s.text(970, y + 25, "Модуль реле" + (f" {n}" if build.second_relay else ""), "end", 15, True)
        s.text(970, y + 44, "перемычки High", "end", 13)
        for dy, c, x, label in ((20, V5, 710, "DC+"), (48, G, 680, "DC−")):
            s.wire(c, (x, y + dy), (750, y + dy))
            s.text(760, y + dy + 5, label, b=True)
            if n == 1 and build.second_relay:
                s.dot(c, x, y + dy)
        for i, (_n, inp, relay, pin, what) in enumerate(rows):
            yy = y + 82 + 36 * i
            s.text(560, yy + 5, pin, "end", 15, True)
            s.wire(SIG, (570, yy), (750, yy))
            s.text(760, yy + 5, inp, b=True)
            s.text(970, yy + 5, f"{relay} — {what}", "end", 14)
    # датчики температуры
    for y, c, pin, x in ((50, V5, "3V3", 215), (90, SIG, str(build.pins["sensors"]), 245), (130, G, "GND", 275)):
        s.text(400, y + 5, pin, b=True)
        s.wire(c, (390, y), (x, y), (x, 160 + 72 * count + 18 + (x - 215) // 2))
    s.dot(V5, 340, 50), s.dot(SIG, 340, 90)
    s.wire(V5, (340, 50), (340, 55)), s.wire(SIG, (340, 85), (340, 90))
    s.part(334, 55, 12, 30)
    s.text(326, 75, "R5 4,7 кОм", "end", 13)
    for i, place in enumerate([*build.sensors, None]):
        y = 160 + 72 * i
        s.box(20, y, 160, 60, dash=place is None)
        s.text(30, y + 22, f"DS18B20 №{i + 1}" if place else "Ещё датчики", b=True, z=14)
        s.text(30, y + 44, place or "всего до 8, по желанию", z=13)
        for j, (c, x) in enumerate(((V5, 215), (SIG, 245), (G, 275))):
            yy = y + 18 + 15 * j
            s.wire(c, (180, yy), (x, yy), extra="" if place else ' stroke-dasharray="6 4"')
            if place:
                s.dot(c, x, yy)
    return s.svg(1000, h)


def loop(build: Build) -> str:
    """Датчики давления и протока."""
    s = Sheet()
    flow_y = 60 + 200 * build.pressure if build.pressure else 90 if build.flow == "pulse" else 50
    h = (flow_y + 185) if build.flow != "none" else 25 + 200 * build.pressure
    s.zone(1000, h, LOW)
    s.box(20, 25, 140, h - 50)
    s.text(90, h - 40, build.hw.label, "middle", 15 if len(build.hw.label) < 15 else 12, True)

    def pins(rows):
        for y, name in rows:
            s.text(150, y + 5, name, "end", 15, True)
    for k in range(build.pressure):
        y, (r1, r2, c) = 50 + 200 * k, (("R9", "R10", "C9"), ("R12", "R13", "C10"), ("R14", "R15", "C11"))[k]
        pins(((y, build.hw.power), (y + 65, str(build.pins["pressure"][k])), (y + 130, "GND")))
        s.box(690, y - 25, 290, 180)
        s.text(970, y + 5, f"Датчик давления {k + 1}", "end", 16, True)
        s.text(970, y + 27, "0,5–4,5 В, питание 5 В", "end", 13)
        for dy, name in ((0, "+5 В"), (65, "сигнал"), (130, "GND")):
            s.text(702, y + dy + 5, name)
        s.wire(V5, (160, y), (690, y)), s.wire(G, (160, y + 130), (690, y + 130))
        y += 65
        s.wire(SIG, (160, y), (470, y)), s.wire(SIG, (520, y), (690, y))
        s.part(470, y - 7, 50, 14), s.text(495, y - 17, f"{r1} 10 кОм", "middle", 13)
        s.dot(SIG, 390, y), s.wire(SIG, (390, y), (390, y + 13)), s.part(383, y + 13, 14, 38)
        s.wire(G, (390, y + 51), (390, y + 65)), s.dot(G, 390, y + 65), s.text(405, y + 37, f"{r2} 10 кОм", z=13)
        s.dot(SIG, 260, y), s.wire(SIG, (260, y), (260, y + 28)), s.path(f"M246 {y + 28}h28M246 {y + 36}h28")
        s.wire(G, (260, y + 36), (260, y + 65)), s.dot(G, 260, y + 65), s.text(282, y + 38, f"{c} 0,1 мкФ", z=13)
    if build.flow != "none":
        y, pulse = flow_y, build.flow == "pulse"
        pins(((y, "3V3"), (y + 60, str(build.pins["flow"])), (y + 115, "GND")))
        s.box(690, y - 25, 290, 165)
        s.text(970, y + 5, "Счётчик протока" if pulse else "Реле протока", "end", 16, True)
        s.text(970, y + 27, "импульсы, питание 5 В" if pulse else "контакт, замкнут при протоке", "end", 13)
        s.text(702, y + 65, "сигнал"), s.text(702, y + 120, "GND")
        s.wire(V5, (160, y), (390, y), (390, y + 8)), s.part(383, y + 8, 14, 38), s.text(405, y + 32, "R11 4,7 кОм", z=13)
        s.wire(SIG, (390, y + 46), (390, y + 60)), s.dot(SIG, 390, y + 60)
        s.wire(SIG, (160, y + 60), (470, y + 60)), s.wire(SIG, (498, y + 60), (690, y + 60))
        # анод — к плате, катод (полоска) — к датчику: 5 В на плату не попадут
        s.path(f"M470 {y + 47}v26L496 {y + 60}z", 2, "#fff"), s.path(f"M498 {y + 46}v28")
        s.text(484, y + 90, "VD1 1N5819, полоской к датчику", "middle", 13)
        s.wire(G, (160, y + 115), (690, y + 115))
        if pulse:
            s.text(702, y + 32, "+5 В")
            if build.pressure:
                top = 50 + 200 * (build.pressure - 1)
                s.dot(V5, 640, top), s.wire(V5, (640, top), (640, y + 27), (690, y + 27))
            else:
                pins(((50, build.hw.power),))
                s.wire(V5, (160, 50), (640, 50), (640, y + 27), (690, y + 27))
    return s.svg(1000, h)


def mains(build: Build) -> str:
    """Сеть 230 В."""
    s = Sheet()
    main_y = 740 if build.fan else 350
    first_extra = main_y + (130 if build.fan else 100)
    h = (first_extra + 90 * build.pumps - 5) if build.pumps else main_y + (110 if build.fan else 80)
    s.zone(1020, h, HIGH)
    s.text(20, 32, "Ввод из щита, 230 В", b=True)
    for y, c, name in ((60, L, "L"), (95, N, "N"), (125, PE, "PE")):
        s.text(20, y + 5, name, b=True, c=c)
    s.wire(L, (46, 60), (75, 60)), s.box(75, 40, 60, 40), s.text(105, 65, "QF1", "middle", 15, True), s.text(142, 48, "автомат 6 А", z=13)
    pump_y = [main_y + 15, *(first_extra + 90 * i + 15 for i in range(build.pumps))]
    s.wire(L, (135, 60), (630, 60), (630, 150)), s.wire(N, (46, 95), (780, 95), (780, pump_y[-1] + 35))
    s.wire(PE, (46, 125), (805, 125), (805, pump_y[-1] - 18))
    s.text(180, 142, "также на корпус котла", z=12)
    s.dot(N, 740, 95), s.wire(N, (740, 95), (740, 150))
    s.box(610, 150, 150, 50, "#f6f7f9"), s.text(685, 172, "Блок питания", "middle", 14, True), s.text(685, 191, "5 В", "middle", 13)

    def relay(y, name, inp):
        s.box(56, y - 17, 48, 34, "#e8eefc"), s.text(80, y + 5, name, "middle", 15, True), s.text(80, y + 33, inp, "middle", 12)
        s.path(f"M104 {y}H252", 1)
        s.wire(INK, (220, y), (288, y + 13)), s.pin(220, y), s.pin(290, y - 15), s.pin(290, y + 15)
        s.text(300, y - 20, "NO", z=12), s.text(300, y + 31, "NC", z=12), s.text(210, y - 9, "COM", z=12)

    def out(y, terminal, n, snub):
        """Провод к двигателю, клемма и снаббер на ноль."""
        s.wire(L, (295, y), (820, y)), s.pin(670, y), s.text(670, y - 11, terminal, "middle", 14, True)
        yy = y + snub
        s.dot(L, 695, y), s.wire(L, (695, y), (695, yy), (703, yy)), s.part(703, yy - 6, 30, 12)
        s.wire(INK, (733, yy), (746, yy)), s.path(f"M746 {yy - 10}v20M753 {yy - 10}v20")
        s.wire(N, (753, yy), (780, yy)), s.dot(N, 780, yy), s.text(684, yy + 20, f"R{n} C{n}", z=13)

    def pump(y, title):
        s.box(820, y - 33, 185, 82), s.text(995, y + 22, title, "end", 15, True)
        for dy, name in ((-18, "PE"), (0, "L"), (35, "N")):
            s.text(830, y + dy + 5, name, z=13)
        s.wire(PE, (805, y - 18), (820, y - 18)), s.wire(N, (780, y + 35), (820, y + 35))
        if y != pump_y[-1]:
            s.dot(PE, 805, y - 18)

    inputs = {relay_name: f"вход {inp}" + (f", мод. {n}" if build.second_relay else "") for n, inp, relay_name, _pin, _what in build.relays}
    # SA1
    s.box(*((175, 176, 290, 66) if build.fan else (345, 176, 120, 66)))
    s.text(473, 192, "SA1 «Авто / Ручное»" if build.fan else "SA1", z=14 if not build.fan else 12, b=True)
    s.text(473, 208, "2 полюса, без нуля" if build.fan else "«Авто / Ручное»", z=12)
    for x, a, m in (((240, 200, 280),) if build.fan else ()) + ((400, 380, 440),):
        s.dot(L, x, 60), s.wire(L, (x, 60), (x, 180))
        s.wire(INK, (x, 184), (a, 222)), s.pin(x, 184), s.pin(a, 226), s.pin(m, 226)
        s.text(a + 9, 218, "А", z=13), s.text(m + 9, 222, "Р", z=13)
    if build.fan:
        s.wire(L, (200, 231), (200, 440), (215, 440))
        for y, name in ((440, "K3"), (540, "K2"), (640, "K1")):
            relay(y, name, inputs[name])
        for y in (440, 540):
            s.wire(L, (295, y + 15), (332, y + 15), (332, y + 55), (200, y + 55), (200, y + 100), (215, y + 100))
        s.wire(L, (280, 231), (280, 270), (540, 270))
        s.box(540, 235, 125, 135), s.text(602, 262, "SA2 LW26", "middle", 15, True)
        s.text(602, 281, "запасное ручное", "middle", 13), s.text(602, 298, "0-1-2-3", "middle", 13)
        for (y, x, n, title) in ((425, 560, 3, "макс"), (525, 600, 2, "норм"), (625, 642, 1, "мин")):
            s.text(x, 362, title, "middle", 12)
            out(y, f"X{n}", n, 35)
            s.wire(L, (x, 370), (x, y)), s.dot(L, x, y)
        s.box(820, 395, 185, 300), s.text(995, 560, "Калорифер", "end", 16, True)
        for y, name in ((425, "макс"), (525, "норм"), (625, "мин"), (660, "N"), (682, "PE")):
            s.text(830, y + 5, name, z=14)
        s.wire(N, (780, 660), (820, 660)), s.wire(PE, (805, 682), (820, 682)), s.dot(PE, 805, 682)
        s.wire(L, (380, 231), (380, main_y + 72), (195, main_y + 72), (195, main_y), (215, main_y))
    else:
        s.wire(L, (380, 231), (380, 300), (195, 300), (195, main_y), (215, main_y))
    relay(main_y, "K4", inputs["K4"])
    out(main_y + 15, "X4", 4, 35), pump(main_y + 15, "Насос")
    s.wire(L, (440, 231), (440, main_y + 15)), s.dot(L, 440, main_y + 15)
    # насосы 2–4: фаза мимо SA1
    if build.pumps:
        s.dot(L, 165, 60), s.wire(L, (165, 60), (165, first_extra + 90 * (build.pumps - 1)))
        for i in range(build.pumps):
            y = first_extra + 90 * i
            name = f"K{i + 5}" if build.fan else f"K{i + 1}"
            relay(y, name, inputs[name])
            s.wire(L, (165, y), (215, y))
            if i < build.pumps - 1:
                s.dot(L, 165, y)
            number = i + 6 if build.fan else i + 1
            out(y + 15, f"X{name[1:]}", number, 35), pump(y + 15, f"Насос {i + 2}")
    return s.svg(1020, h)


def ten(build: Build) -> str:
    """ТЭН: реле включает катушку контактора, нагрузка — через свой дифавтомат и термостат."""
    s = Sheet()
    s.zone(1020, 560, HIGH)
    n, inp, name = next((n, inp, relay) for n, inp, relay, _pin, what in build.relays if what == "ТЭН")
    # управление
    s.text(20, 34, "Управление: от автомата QF1 модуля", b=True)
    for y, c, label in ((90, L, "L"), (190, N, "N")):
        s.text(20, y + 5, label, b=True, c=c)
    s.wire(L, (46, 90), (215, 90))
    s.box(56, 113, 48, 34, "#e8eefc"), s.text(80, 135, name, "middle", 15, True)
    s.text(112, 127, f"вход {inp}" + (f", мод. {n}" if build.second_relay else ""), z=12), s.text(112, 143, "выключено — разомкнут", z=12)
    s.path("M80 113V98H252", 1, "none")
    s.wire(INK, (220, 90), (288, 103)), s.pin(220, 90), s.pin(290, 75), s.pin(290, 105)
    s.text(300, 70, "NO", z=12), s.text(300, 121, "NC — не подключать", z=12), s.text(210, 81, "COM", "end", 12)
    s.wire(L, (295, 75), (560, 75), (560, 105)), s.pin(450, 75), s.text(450, 62, f"X{name[1:]}", "middle", 14, True)
    s.box(515, 105, 90, 50, "#e8eefc"), s.text(560, 135, "KM1", "middle", 16, True)
    s.text(615, 118, "A1", z=12), s.text(615, 152, "A2", z=12), s.text(615, 135, "катушка 230 В", z=13)
    s.wire(N, (46, 190), (745, 190)), s.wire(N, (560, 155), (560, 190)), s.dot(N, 560, 190)
    s.dot(L, 560, 90), s.wire(L, (560, 90), (745, 90), (745, 118))
    s.part(739, 118, 12, 26), s.wire(INK, (745, 144), (745, 156)), s.path("M733 156h24M733 163h24")
    s.wire(N, (745, 163), (745, 190)), s.text(765, 136, "снаббер", z=13), s.text(765, 153, "у катушки", z=13)
    # силовая часть
    s.path("M20 225H1000", 1)
    s.text(20, 258, "Питание ТЭНа: отдельная линия из щита, медь 2,5 мм²", b=True)
    for y, c, label in ((320, L, "L"), (400, N, "N"), (490, PE, "PE")):
        s.text(20, y + 5, label, b=True, c=c)
    s.wire(L, (46, 320), (110, 320)), s.wire(N, (46, 400), (110, 400))
    s.box(110, 290, 130, 140), s.text(175, 330, "QF2", "middle", 16, True), s.text(175, 352, "дифавтомат", "middle", 13)
    s.text(175, 371, "C16, 30 мА", "middle", 13), s.text(175, 390, "тип A", "middle", 13)
    s.wire(L, (240, 320), (360, 320)), s.wire(N, (240, 400), (360, 400))
    s.box(330, 280, 150, 150, dash=True), s.text(405, 452, "KM1, контактор 25 А", "middle", 14, True)
    for y, c in ((320, L), (400, N)):
        s.wire(INK, (365, y), (440, y - 26)), s.pin(365, y), s.pin(445, y)
        s.wire(c, (450, y), (560 if c == L else 790, y))
    s.path("M405 306V386", 1)
    s.box(560, 285, 150, 70), s.text(635, 308, "SK1", "middle", 16, True), s.text(635, 327, "термостат 20 °C,", "middle", 12)
    s.text(635, 344, "размыкает при нагреве", "middle", 12)
    s.wire(L, (710, 320), (790, 320))
    s.box(790, 290, 190, 140), s.text(885, 335, "ТЭН", "middle", 18, True), s.text(885, 358, "до 3 кВт, 230 В", "middle", 14)
    s.text(800, 325, "L", z=13), s.text(800, 405, "N", z=13)
    s.wire(PE, (46, 490), (885, 490), (885, 430)), s.text(895, 455, "PE", z=13)
    s.dot(PE, 635, 490), s.wire(PE, (635, 490), (635, 520)), s.text(650, 526, "корпус котла и трубы", z=13)
    return s.svg(1020, 560)


SNUBBER = ('<svg viewBox="0 0 560 120" xmlns="http://www.w3.org/2000/svg" font-family="Arial"><path d="M20 60H130M230 60H290" stroke="#8a4b1f" '
           'stroke-width="4"/><path d="M400 60H540" stroke="#1769c2" stroke-width="4"/><rect x="130" y="42" width="100" height="36" rx="8" '
           'fill="#e8d3a0" stroke="#111" stroke-width="2"/><rect x="290" y="25" width="110" height="70" rx="5" fill="#f2d24b" stroke="#111" '
           'stroke-width="2"/><g font-size="15"><text x="180" y="66" text-anchor="middle">100 Ом 2 Вт</text><text x="345" y="57" '
           'text-anchor="middle">0,1 мкФ</text><text x="345" y="77" text-anchor="middle">X2</text><text x="20" y="45">к клемме X</text>'
           '<text x="540" y="45" text-anchor="end">к N</text></g><rect x="100" y="12" width="330" height="96" rx="16" fill="none" '
           'stroke="#555" stroke-width="2" stroke-dasharray="7 5"/></svg>')


# ---------------------------------------------------------------------------
# Плата 7×9 см: 30×24 отверстия, шаг 2,54 мм
# ---------------------------------------------------------------------------

COLS, ROWS = 30, 24
COLOR = {"V3": "#c2188f", "D": "#d98200", "G": "#222222", "V5": "#d01f1f", "I1": "#1769c2", "I2": "#7a3fc0", "I3": "#0c8f8f",
         "I4": "#2e9e3f", "P2": "#8a5a2b", "P3": "#5b6b7a", "P4": "#a0467a", "A1": "#3b7a57", "AS1": "#7ba23f", "A2": "#1f5f8b", "AS2": "#c46a3a",
         "A3": "#6b4fa0", "AS3": "#b08a1e", "F": "#4a5fb0", "FS": "#35a0c8"}
ORDER = ("base", "fan", "p4", "flow", "pr1", "mod2", "p2", "pr2", "pr3", "p3")   # очередь прокладки: не в любой всё помещается
LEFT, RIGHT, FIRST = 11, 20, 13                 # ряды гнёзд WeMos и строка первого вывода
RIGHT_PINS = ["39", "37", "35", "33", "18", "16", "GND", "VBUS"]
LEFT_PINS = ["EN", "3", "5", "7", "9", "11", "12", "3V3"]
INNER_RIGHT = ["40", "38", "36", "34", "21", "17", "GND", "15"]     # не паяются
INNER_LEFT = ["1", "2", "4", "6", "8", "10", "13", "14"]
PIN_NET = {"37": ("I3", "fan"), "35": ("I2", "fan"), "33": ("I1", "fan"), "18": ("I4", "base"), "16": ("D", "base"),
           "GND": ("G", "base"), "VBUS": ("V5", "base"), "3V3": ("V3", "base"), "9": ("P2", "p2"), "11": ("P3", "p3"),
           "12": ("P4", "p4"), "3": ("A1", "pr1"), "5": ("A2", "pr2"), "7": ("A3", "pr3"), "39": ("F", "flow")}
# клемма: (отверстие, цепь, подпись, для чего)
TERMINALS = [
    *[((9 + 6 * k + 2 * j, 2), net, label, "base") for k in range(3) for j, (net, label) in enumerate((("V3", "3V3"), ("D", "данные"), ("G", "GND")))],
    *[((3, 6 * k + 2 * j + 1), net, label, f"pr{k + 1}") for k in range(3) for j, (net, label) in enumerate((("V5", "+5 В"), (f"AS{k + 1}", "сигнал"), ("G", "GND")))],
    ((3, 19), "P2", "9", "p2"), ((3, 21), "P3", "11", "p3"), ((3, 23), "P4", "12", "p4"),
    ((6, 23), "G", "DC−", "mod2"), ((8, 23), "V5", "DC+", "mod2"),
    ((28, 3), "V5", "+5 В", "flow"), ((28, 5), "FS", "сигнал", "flow"), ((28, 7), "G", "GND", "flow"),
    ((28, 9), "I3", "IN3", "fan"), ((28, 11), "I2", "IN2", "fan"), ((28, 13), "I1", "IN1", "fan"), ((28, 15), "I4", "IN4", "base"),
    ((28, 17), "G", "DC−", "base"), ((28, 19), "V5", "DC+", "base"), ((28, 21), "V5", "+5 В", "base"), ((28, 23), "G", "−", "base"),
]
# деталь: (имя, отверстие и цепь, отверстие и цепь, для чего); у VD1 второй вывод — катод, у C5 первый — плюс
PARTS = [("R5", (12, 6), "V3", (15, 6), "D", "base"), ("C5", (24, 20), "V5", (24, 22), "G", "base"),
         *[part for k, (r1, r2, c) in enumerate((("R9", "R10", "C9"), ("R12", "R13", "C10"), ("R14", "R15", "C11"))) for part in (
             (r1, (9, 4 + 6 * k), f"A{k + 1}", (6, 4 + 6 * k), f"AS{k + 1}", f"pr{k + 1}"), (r2, (9, 6 + 6 * k), f"A{k + 1}", (6, 6 + 6 * k), "G", f"pr{k + 1}"),
             (c, (9, 8 + 6 * k), f"A{k + 1}", (7, 8 + 6 * k), "G", f"pr{k + 1}"))],
         ("VD1", (22, 6), "F", (25, 6), "FS", "flow"), ("R11", (22, 8), "F", (25, 8), "V3", "flow")]


def hole(c: int, r: int) -> str:
    """Имя отверстия: столбец буквой, строка числом — A1, Z24, AA1…"""
    return ("A" + chr(64 + c - 26) if c > 26 else chr(64 + c)) + str(r)


def pads() -> dict:
    """Отверстие -> (цепь или None, для чего)."""
    result = {}
    for col, names in ((RIGHT, RIGHT_PINS), (LEFT, LEFT_PINS)):
        for i, name in enumerate(names):
            result[col, FIRST + i] = PIN_NET.get(name, (None, ""))
    for at, net, _label, tag in TERMINALS:
        result[at] = (net, tag)
    for _name, a, net_a, b, net_b, tag in PARTS:
        result[a], result[b] = (net_a, tag), (net_b, tag)
    return result


def parse(args) -> Build:
    """Вариант из адреса страницы; непонятное — по умолчанию."""
    pumps, ten = args.get("pumps", ""), args.get("ten") == "1"
    return Build(heating=args.get("heating") if args.get("heating") in HEATING else "heater",
                 pumps=min(int(pumps) if pumps in ("1", "2", "3") else 0, 2 if ten else 3), ten=ten,
                 pressure=int(args["pressure"]) if args.get("pressure") in ("1", "2", "3") else 0,
                 flow=args.get("flow") if args.get("flow") in ("contact", "pulse") else "none",
                 board=parse_board("boiler", args.get("board")).code)


def _cells(path):
    out = [path[0]]
    for (a, b), (c, d) in zip(path, path[1:]):
        n = max(abs(a - c), abs(b - d))
        out += [(a + (c - a) * i // n, b + (d - b) * i // n) for i in range(1, n + 1)]
    return out


def _always_with(tag: str) -> set:
    """Что на плате есть всегда, когда есть tag: второго датчика не бывает без первого."""
    return {"base", tag} | {tag[:-1] + str(n) for n in range(1, int(tag[-1])) if tag[:-1] in ("p", "pr")} if tag[-1].isdigit() else {"base", tag}


@functools.lru_cache(maxsize=1)
def route() -> tuple:
    """Проводники: ((цепь, для чего, (точки…)), …).

    Чужие провода — только поперёк и без точки соединения. Необязательные
    части присоединяются лишь к тому, что есть всегда вместе с ними, поэтому
    без любой из них остальное остаётся целым."""
    board = pads()
    used = {}      # клетка -> [(цепь, для чего, направления)]
    wires = []

    def free(cell, move, net):
        """Можно ли пройти клетку насквозь в направлении move."""
        if cell in board:
            return False
        return all(set(dirs) == {("v" if move == "h" else "h")} for _n, _t, dirs in used.get(cell, ()))

    def connect(start, net, tag):
        own = _always_with(tag)
        goals = {h for h, (n, t) in board.items() if n == net and t in own and h in linked}
        goals |= {cell for cell, items in used.items() if cell not in board and len(items) == 1
                  and items[0][0] == net and items[0][1] in own}
        queue, best = [(0, 0, start, "", (start,))], {}
        order = 0
        while queue:
            cost, _o, cell, was, path = heapq.heappop(queue)
            if cell in goals and cell != start:
                return path
            if best.get((cell, was), 1e9) <= cost:
                continue
            best[cell, was] = cost
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                nxt, move = (cell[0] + dx, cell[1] + dy), "h" if dx else "v"
                if not (1 <= nxt[0] <= COLS and 1 <= nxt[1] <= ROWS):
                    continue
                turning = was and move != was
                if turning and used.get(cell):      # поворот на чужом проводе — касание
                    continue
                if nxt not in goals and not free(nxt, move, net):
                    continue
                antenna = 12 <= nxt[0] <= 19 and 9 <= nxt[1] <= 12
                inner = nxt[0] in (LEFT + 1, RIGHT - 1) and FIRST <= nxt[1] < FIRST + 8
                step = 1 + (4 if turning else 0) + (5 if used.get(nxt) and nxt not in goals else 0) + (8 if antenna else 0) + (6 if inner else 0)
                order += 1
                heapq.heappush(queue, (cost + step, order, nxt, move, path + (nxt,)))
        raise AssertionError(f"не проложить {net} из {hole(*start)}")

    linked = set()
    for tag in ORDER:
        for net in COLOR:
            todo = [h for h, (n, t) in board.items() if n == net and t == tag]
            if tag == "base" and todo or not any(board[h][0] == net for h in linked):
                pin = next((h for h in todo if h[0] in (LEFT, RIGHT)), todo[0] if todo else None)
                if pin:
                    linked.add(pin)
            while todo := [h for h in todo if h not in linked]:
                near = min(todo, key=lambda h: min((abs(h[0] - k[0]) + abs(h[1] - k[1]) for k in linked if board[k][0] == net)))
                path = connect(near, net, tag)
                points = [p for i, p in enumerate(path) if i in (0, len(path) - 1)
                          or (path[i - 1][0] != path[i + 1][0] and path[i - 1][1] != path[i + 1][1])]
                wires.append((net, tag, tuple(points)))
                for i, cell in enumerate(path):
                    dirs = {("h" if a[1] == b[1] else "v") for a, b in zip(path[max(i - 1, 0):i + 1], path[max(i - 1, 0) + 1:i + 2])}
                    old = next((e for e in used.get(cell, []) if e[0] == net and e[1] in _always_with(tag)), None)
                    if old:
                        old[2].update(dirs | {"h", "v"})
                    else:
                        used.setdefault(cell, []).append((net, tag, dirs if 0 < i < len(path) - 1 else {"h", "v"}))
                linked.add(near)
    return tuple(wires)


def crossings(wires) -> set:
    """Клетки, где провода идут крест-накрест без контакта; заодно проверка на касания."""
    result = set()
    data = [(net, path, _cells(path)) for net, _tag, path in wires]
    for i, (net, path, cells) in enumerate(data):
        for other, path2, cells2 in data[:i]:
            if other == net:
                continue
            for cell in set(cells) & set(cells2):
                assert cell not in path and cell not in path2, ("касание", net, other, hole(*cell))
                result.add(cell)
            edges = [{frozenset(e) for e in zip(c, c[1:])} for c in (cells, cells2)]
            assert not edges[0] & edges[1], ("провода друг на друге", net, other)
    return result


def check(build: Build) -> None:
    """Для этого варианта каждая цепь соединена и ни одна не касается чужой."""
    board = {h: net for h, (net, tag) in pads().items() if tag in build.tags}
    wires = [w for w in route() if w[1] in build.tags]
    crossings(wires)
    parent = {}

    def find(x):
        while parent.setdefault(x, x) != x:
            x = parent[x]
        return x
    for net, _tag, path in wires:
        for cell in _cells(path):
            assert pads().get(cell, (net,))[0] == net, ("чужая точка", net, hole(*cell))
            parent[find((net, cell))] = find((net, path[0]))
    for net in set(board.values()):
        assert len({find((net, h)) for h, n in board.items() if n == net}) == 1, ("обрыв", net)


P = 40


def board(build: Build, back: bool) -> str:
    s = Sheet()
    tags, ground = build.tags, "#f3e9d2" if back else "#e9f0e4"

    def x(c):
        return (COLS + 1 - c if back else c) * P

    def y(r):
        return r * P

    def rect(c1, r1, c2, r2, fill, on=True, extra=""):
        dash = ' stroke-dasharray="6 5" fill-opacity="0"' if back else ""
        s.o.append(f'<rect x="{min(x(c1), x(c2))}" y="{y(r1)}" width="{abs(x(c2) - x(c1))}" height="{(r2 - r1) * P}" rx="7" fill="{fill}" '
                   f'stroke="#333" stroke-width="1.6"{dash}{extra}{"" if on else " opacity=\".22\""}/>')

    def label(px, py, text, a="middle", z=15, b=False, c=INK, on=True):
        s.text(px, py, text, a, z, b, c if on else "#b5b5b5", ground if a == "middle" or back else "")
    s.o.append(f'<rect x="{0.3 * P}" y="{0.1 * P}" width="{(COLS + 0.4) * P}" height="{(ROWS + 0.8) * P}" rx="7" fill="{ground}" stroke="#333" stroke-width="1.6"/>')
    for c in range(1, COLS + 1):
        s.text(x(c), 17, hole(c, 0)[:-1], "middle", 12, c="#555")
        for r in range(1, ROWS + 1):
            s.o.append(f'<circle cx="{x(c)}" cy="{y(r)}" r="4" fill="#fff" stroke="#bbb"/>')
    for r in range(1, ROWS + 1):
        s.text(x(0.5), y(r) + 4, str(r), "middle", 11, c="#555")
    # корпуса
    for k in range(3):
        rect(8.1 + 6 * k, 0.5, 13.9 + 6 * k, 3.4, "#bfe0c4")
    for r1, tag in ((0.15, "pr1"), (6.1, "pr2"), (12.1, "pr3"), (18.1, "p2")):
        rect(1.4, r1, 4.35, r1 + 5.8, "#bfe0c4", tag in tags or tag == "p2" and build.ten)
    rect(5.05, 21.6, 8.95, 24.3, "#bfe0c4", "mod2" in tags), rect(26.7, 2.1, 29.6, 7.9, "#bfe0c4", "flow" in tags)
    rect(26.7, 8.1, 29.6, 13.95, "#bfe0c4", "fan" in tags), rect(26.7, 14.05, 29.6, 19.95, "#bfe0c4"), rect(26.7, 20.05, 29.6, 24, "#f3c6c0")
    rect(LEFT - .5, FIRST - 3, RIGHT + .5, FIRST + 10.5, "#d9cdf0"), rect(14, FIRST + 7.7, 17, FIRST + 11.2, "#ccc")
    mid = (LEFT + RIGHT) / 2
    if not back:
        for r, text, z, bold in ((1.8, "WeMos S2 Mini", 15, True), (2.5, "паять только крайние ряды", 13, False)):
            s.text(x(mid), y(FIRST - 3 + r), text, "middle", z, bold)
        s.text(x(mid), y(FIRST - 2) - 10, "антенна", "middle", 13), s.text(x(mid), y(FIRST + 9.6), "USB", "middle", 16, True)
    wires = sorted(route(), key=lambda w: w[1] in tags)
    crossed = crossings(route())
    paths = {(net, tag, path): _cells(path) for net, tag, path in route()}

    def line(net, tag, path, extra=""):
        on = tag in tags
        s.wire(COLOR[net] if on else "#c4c4c4", *((x(a), y(b)) for a, b in path), width=(6 if on else 3) if back else 2,
               extra=' stroke-linejoin="round" stroke-linecap="round"' + ("" if back else ' stroke-dasharray="5 5" opacity=".7"') + extra)
    for net, tag, path in wires:
        line(net, tag, path)
    if back:
        shown = [w for w in wires if w[1] in tags]
        for cell in sorted(crossed):    # горизонтальный провод — дужкой: контакта нет
            here = [w for w in shown if cell in paths[w]]
            if len({w[0] for w in here}) < 2:
                continue
            over = next(w for w in here if (cell[0] - 1, cell[1]) in paths[w] and (cell[0] + 1, cell[1]) in paths[w])
            under = next(w for w in here if w[0] != over[0])
            a, b = x(cell[0]), y(cell[1])
            s.o.append(f'<path d="M{a - 11} {b}H{a + 11}" stroke="{ground}" stroke-width="16"/><path d="M{a} {b - 20}V{b + 20}" stroke="{COLOR[under[0]]}" '
                       f'stroke-width="6"/><path d="M{a - 14} {b}a14 14 0 0 1 28 0" fill="none" stroke="{COLOR[over[0]]}" stroke-width="6"/>')
        spots = pads()
        for net, _tag, path in shown:
            for cell in (path[0], path[-1]):
                if cell not in spots:
                    s.o.append(f'<circle cx="{x(cell[0])}" cy="{y(cell[1])}" r="8" fill="{COLOR[net]}"/>')
    else:
        for name, a, _na, b, _nb, tag in PARTS:
            on = "" if tag in tags else ' opacity=".22"'
            ax, ay, bx, by = x(a[0]), y(a[1]), x(b[0]), y(b[1])
            if name == "C5":
                s.o.append(f'<circle cx="{ax}" cy="{(ay + by) / 2}" r="60" fill="#9fc3e6" stroke="#333" fill-opacity=".9"/>')
            elif name in ("C9", "C10", "C11"):
                s.o.append(f'<ellipse cx="{(ax + bx) / 2}" cy="{ay}" rx="24" ry="13" fill="#f2c36b" stroke="#333"{on}/>')
            else:
                left = min(ax, bx)
                s.o.append(f'<rect x="{left + 18}" y="{ay - 13}" width="{abs(ax - bx) - 36}" height="26" rx="6" fill="{"#555" if name == "VD1" else "#e8d3a0"}" stroke="#333"{on}/>')
                if name == "VD1":
                    s.o.append(f'<rect x="{bx + (24 if bx < ax else -33)}" y="{ay - 13}" width="9" height="26" fill="#eee"{on}/>')
    # точки пайки
    names = {(col, FIRST + i): (outer[i], inner[i]) for col, outer, inner in ((LEFT, LEFT_PINS, INNER_LEFT), (RIGHT, RIGHT_PINS, INNER_RIGHT)) for i in range(8)}
    for (c, r), (net, tag) in pads().items():
        on = tag in tags
        s.o.append(f'<circle cx="{x(c)}" cy="{y(r)}" r="{10 if on else 7}" fill="{COLOR[net] if on else "#fff"}" stroke="{INK if on or (c, r) in names else "#bbb"}" stroke-width="1.6"/>')
        if (c, r) in names:
            outer, inner = names[c, r]
            i = LEFT + 1 if c == LEFT else RIGHT - 1
            right = (c == LEFT) != back
            s.o.append(f'<circle cx="{x(i)}" cy="{y(r)}" r="6" fill="#ddd" stroke="#888" stroke-width="1.2"/>')
            halo = ground if back else "#d9cdf0"
            s.text(x(i) + (14 if right else -14), y(r) + 5, outer, "start" if right else "end", 14, on, halo=halo)
            s.text(x(i) + (58 if right else -58), y(r) + 5, inner, "start" if right else "end", 11, c="#888", halo=halo)
    for (c, r), net, text, tag in TERMINALS:
        if (c, r) in ((6, 23), (8, 23)):
            label(x(c), y(22) + 8, text, z=13, b=True, c=COLOR[net], on=tag in tags)
        elif r == 2:
            label(x(c), y(3) + 6, text, z=13, b=True, c=COLOR[net])
        else:
            outside_left = (c == 3) != back
            label(x(0.3 if c == 3 else COLS + .7) + (-8 if outside_left else 8), y(r) + 5, text, "end" if outside_left else "start", 15, True, COLOR[net], tag in tags)
    if not back:
        for name, a, _na, b, _nb, tag in PARTS:
            if name == "C5":
                s.text(x(a[0]) + 26, y(a[1] + 1) + 5, "C5", "middle", 15, True), s.text(x(a[0]) + 20, y(a[1]) + 6, "+", "middle", 20, True)
            else:
                label((x(a[0]) + x(b[0])) / 2, y(a[1]) - 18, name, z=13, b=True, on=tag in tags)
    for k in range(3):
        label(x(11 + 6 * k), -6, f"Датчик {k + 1}", z=15, b=True)

    def side(c, r, text, on=True, z=14):
        outside_left = (c == 3) != back
        label(x(0.3 if c == 3 else COLS + .7) + (-8 if outside_left else 8), y(r) + 5, text, "end" if outside_left else "start", z, on=on)
    for k in range(3):
        side(3, 6 * k, f"Давление {k + 1}", f"pr{k + 1}" in tags)
    side(3, 18, "Насосы 2–3, ТЭН" if build.ten else "Насосы 2–4", "p2" in tags or build.ten), side(28, 2, "Проток", "flow" in tags)
    label(x(7), y(25) + 14, "Модуль реле 2", z=14, on="mod2" in tags)
    side(28, 8, "Модуль реле" + (" 1" if build.second_relay else "")), side(28, 20, "От блока 5 В")
    return s.svg(1530, 1065, -150, -30)


DRAWINGS = {"low": low, "mains": mains, "loop": loop, "ten": ten, "board-top": lambda b: board(b, False), "board-back": lambda b: board(b, True),
            "snubber": lambda _b: SNUBBER}


@functools.lru_cache(maxsize=128)
def draw(name: str, build: Build) -> str:
    return DRAWINGS[name](build)
