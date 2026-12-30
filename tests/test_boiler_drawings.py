"""Чертежи модуля котла: каждый вариант собирается, на плате нет обрывов и замыканий."""
import itertools
from xml.etree import ElementTree

import pytest

from app import boiler_drawings as bd

BUILDS = [bd.Build(*args, ten=ten) for ten in (False, True)
          for args in itertools.product(bd.HEATING, range(3 if ten else 4), range(4), ("none", "contact", "pulse"))]


def test_board_nets_in_every_variant():
    for build in BUILDS:
        bd.check(build)


def test_check_notices_a_broken_wire(monkeypatch):
    wires = bd.route()
    monkeypatch.setattr(bd, "route", lambda: wires[1:])
    with pytest.raises(AssertionError, match="обрыв"):
        bd.check(bd.Build("both", 3, 3, "pulse"))


def test_check_notices_a_short(monkeypatch):
    wires = bd.route()
    monkeypatch.setattr(bd, "route", lambda: (*wires, ("G", "base", ((20, 19), (20, 20)))))
    with pytest.raises(AssertionError):
        bd.check(bd.Build())


def test_drawings_are_valid_svg():
    for build in BUILDS:
        for name in bd.DRAWINGS:
            if build.ten if name == "ten" else name != "loop" or build.pressure or build.flow != "none":
                ElementTree.fromstring(bd.draw(name, build))


def test_relays_do_not_repeat():
    for build in BUILDS:
        relays = build.relays
        assert len({r[2] for r in relays}) == len({r[3] for r in relays}) == len({r[:2] for r in relays}) == len(relays)
        assert len(relays) == 1 + build.pumps + 3 * build.fan + build.ten


def test_layout_uses_the_same_pins():
    """Монтажная плата — под WeMos S2 Mini; выводы прошивки сверяет test_module_boards.py."""
    by_net = {net: pin for pin, (net, _tag) in bd.PIN_NET.items()}
    pins = bd.Build().pins
    assert tuple(int(by_net[n]) for n in ("I1", "I2", "I3")) == pins["fan"][:3]
    assert tuple(int(by_net[n]) for n in ("P2", "P3", "P4")) == pins["extra"]
    assert tuple(int(by_net[n]) for n in ("A1", "A2", "A3")) == pins["pressure"]
    assert [int(by_net[n]) for n in ("I4", "D", "F")] == [pins["pump"], pins["sensors"], pins["flow"]]


def test_ten_takes_the_last_pump_output():
    build = bd.parse({"pumps": "3", "ten": "1"})
    assert build.pumps == 2 and build.second_relay
    ten = next(r for r in build.relays if r[4] == "ТЭН")
    assert ten == (2, "IN3", "K7", str(build.pins["extra"][2]), "ТЭН")
    assert bd.parse({k: str(v) for k, v in build.args.items()}) == build
    assert bd.Build("radiators", ten=True).relays[-2][1:3] == ("IN3", "K3")
