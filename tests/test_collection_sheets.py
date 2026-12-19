"""Бланки ведомостей (app/collection_sheets.py): кто печатает, чьи гаражи, какие цифры."""
import datetime as dt
from decimal import Decimal

from app.collection_sheets import _garage_rows
from app.models import (
    Charge, ElectricityMeter, ElectricityReading, FeeType, GarageContact, GarageSupervisor, MemberAccount, Payment,
    RoleEnum,
)
from tests.conftest import login, make_garage, make_ownership, make_person, make_user

URL = "/finance/collection-sheets/"


def _setup(db):
    g1, g2, g3, g4 = (make_garage(db, number=n) for n in ("101", "102", "103", "104"))
    owner, contact, other = (make_person(db, n) for n in ("Иванов Иван", "Сидоров Сидор", "Петров Пётр"))
    make_ownership(db, g1, owner)
    make_ownership(db, g3, other)
    db.add(GarageContact(garage_id=g2.id, person_id=contact.id))
    for login_name, name, garages in (("senior", "Старший Первый", (g1, g2, g4)), ("senior2", "Старший Второй", (g3,))):
        person = make_person(db, name)
        make_user(db, login_name, "pass12345", role=RoleEnum.BOARD, person=person)
        db.add_all(GarageSupervisor(person_id=person.id, garage_id=x.id) for x in garages)
    make_user(db, "chair", "pass12345", role=RoleEnum.CHAIRMAN, person=make_person(db, "Председатель"))
    make_user(db, "board", "pass12345", role=RoleEnum.BOARD, person=make_person(db, "Член Правления"))
    fee = db.query(FeeType).filter_by(code="membership").first()
    if fee is None:
        fee = FeeType(code="membership", name="Членский взнос", type_code="02")
        db.add(fee)
        db.flush()
    account = MemberAccount(person_id=owner.id, garage_id=g1.id, fee_type_id=fee.id, account_number="777")
    db.add(account)
    db.flush()
    db.commit()
    return [g1, g2, g3, g4], account


def test_access_and_own_garages(client, db):
    _setup(db)
    login(client, "senior", "pass12345")
    body = client.get(URL).get_data(as_text=True)
    assert "Иванов Иван" in body and "Сидоров Сидор" in body and "Петров Пётр" not in body
    # чужую ведомость старший не откроет и подставив адрес
    assert "Петров Пётр" not in client.get(URL + "?who=all").get_data(as_text=True)
    assert "Бланки ведомостей" in client.get("/menu/finance").get_data(as_text=True)
    client.get("/auth/logout")

    login(client, "board", "pass12345")
    assert client.get(URL).status_code == 403
    assert "Бланки ведомостей" not in client.get("/menu/finance").get_data(as_text=True)
    client.get("/auth/logout")

    login(client, "chair", "pass12345")
    body = client.get(URL).get_data(as_text=True)
    assert body.count('class="legal-doc"') == 2 and "Петров Пётр" in body
    assert client.get(URL + "?who=all").get_data(as_text=True).count('class="legal-doc"') == 1
    for kind in ("dues", "electricity"):
        assert client.get(f"{URL}?kind={kind}").status_code == 200


def test_numbers(app, db):
    garages, account = _setup(db)
    db.add_all([
        Charge(account_id=account.id, year=2026, amount=Decimal("2000")),
        Payment(account_id=account.id, amount=Decimal("1500"), date=dt.date(2026, 2, 1)),
    ])
    meter = ElectricityMeter(garage_id=garages[0].id, meter_number="1", initial_reading=Decimal("10"))
    db.add(meter)
    db.flush()
    db.commit()
    db.expire_all()

    rows = _garage_rows(garages, 2027, False)
    # пустой гараж 104 — только по галочке
    assert [r["number"] for r in rows] == ["101", "102", "103"]
    assert [r["number"] for r in _garage_rows(garages, 2027, True)][-1] == "104"
    assert rows[0]["people"][0]["dues"] == {"balance": Decimal("-500"), "charged": None, "paid": None, "exempt": False}
    assert rows[0]["electricity"]["reading"] == 10 and rows[0]["electricity"]["date"] is None
    assert rows[1]["people"][0]["contact"] and not rows[1]["electricity"]["meter"]

    # начисление года — в «Начислено», а не в долг
    db.add(Charge(account_id=account.id, year=2027, amount=Decimal("3000")))
    db.add(ElectricityReading(meter_id=meter.id, reading=Decimal("55"), reading_date=dt.date(2026, 3, 1)))
    db.commit()
    db.expire_all()
    row = _garage_rows(garages[:1], 2027, False)[0]
    assert row["people"][0]["dues"]["balance"] == -500 and row["people"][0]["dues"]["charged"] == 3000
    assert row["electricity"]["reading"] == 55 and row["electricity"]["date"] == dt.date(2026, 3, 1)
    # переплата/долг — одной суммой за взносы и электроэнергию
    db.add(Payment(garage_id=garages[0].id, amount=Decimal("120"), date=dt.date(2026, 3, 2)))
    db.commit()
    db.expire_all()
    row = _garage_rows(garages[:1], 2027, False)[0]
    assert row["balance"] == {"both": Decimal("-380"), "dues": Decimal("-500"), "electricity": Decimal("120")}


def test_paid_since_collection_start(app, db):
    """Внесённое с дня начисления взносов года — в «Оплачено»/«Факт», а не в переплате."""
    garages, account = _setup(db)
    meter = ElectricityMeter(garage_id=garages[0].id, meter_number="1", initial_reading=Decimal("10"))
    db.add(meter)
    db.flush()
    start = dt.date(2026, 12, 19)
    reading = ElectricityReading(meter_id=meter.id, reading=Decimal("30"), reading_date=start)
    db.add(reading)
    db.flush()
    db.add_all([
        Charge(account_id=account.id, year=2026, amount=Decimal("1380")),
        Charge(account_id=account.id, year=2027, amount=Decimal("1000"), created_on=start),
        Payment(account_id=account.id, amount=Decimal("380"), date=dt.date(2026, 12, 18)),
        Payment(account_id=account.id, amount=Decimal("2000"), date=start),
        Charge(garage_id=garages[0].id, year=2026, amount=Decimal("130"), reading_id=reading.id),
        Payment(garage_id=garages[0].id, amount=Decimal("150"), date=start),
    ])
    db.commit()
    db.expire_all()
    row = _garage_rows(garages[:1], 2027, False)[0]
    assert row["people"][0]["dues"] == {
        "balance": Decimal("-1000"), "charged": Decimal("1000"), "paid": Decimal("2000"), "exempt": False}
    e = row["electricity"]
    assert (e["reading"], e["fact"], e["charged"], e["paid"], e["balance"]) == (10, 30, 130, 150, 0)
    assert row["balance"]["both"] == -1000
