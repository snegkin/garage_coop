"""Чертежи модуля котла: каждый вариант собирается, на плате нет обрывов и замыканий."""
import itertools
from xml.etree import ElementTree

import pytest

from app import boiler_drawings as bd

BUILDS = [bd.Build(*args) for args in itertools.product(bd.HEATING, range(4), range(4), ("none", "contact", "pulse"))]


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
            if name != "loop" or build.pressure or build.flow != "none":
                ElementTree.fromstring(bd.draw(name, build))


def test_relays_do_not_repeat():
    for build in BUILDS:
        relays = build.relays
        assert len({r[2] for r in relays}) == len({r[3] for r in relays}) == len({r[:2] for r in relays}) == len(relays)
        assert len(relays) == 1 + build.pumps + 3 * build.fan


def test_layout_uses_the_same_pins():
    """Монтажная плата — под WeMos S2 Mini; выводы прошивки сверяет test_module_boards.py."""
    by_net = {net: pin for pin, (net, _tag) in bd.PIN_NET.items()}
    pins = bd.Build().pins
    assert tuple(int(by_net[n]) for n in ("I1", "I2", "I3")) == pins["fan"][:3]
    assert tuple(int(by_net[n]) for n in ("P2", "P3", "P4")) == pins["extra"]
    assert tuple(int(by_net[n]) for n in ("A1", "A2", "A3")) == pins["pressure"]
    assert [int(by_net[n]) for n in ("I4", "D", "F")] == [pins["pump"], pins["sensors"], pins["flow"]]
