"""
Массовое начисление по стратегии «По коэффициенту гаража»
(finance.mass_charge, strategy == "coefficient") — для вида взноса
«Земельный налог» форма принимает ДВЕ суммы (см. mass_charge.html):
base_amount — для гаражей с неприватизированной землёй, base_amount_privatized
— для гаражей с приватизированной (Garage.land_privatized). Для остальных
видов взноса поведение не меняется — одна сумма на все гаражи.
"""
from decimal import Decimal

from app import database
from app.models import (
    ElectricityMeter, RoleEnum, FeeType, Garage, GarageOwnership, GarageSupervisor, MemberAccount, Charge, Cooperative,
)

from tests.conftest import make_person, make_garage, make_ownership, make_user, login


def test_mass_charge_coefficient_land_tax_uses_privatized_amount(app, db, client):
    person = make_person(db, full_name="Землевладелец Гараж Гаражевич")
    garage_privatized = make_garage(db, number="70", coefficient=Decimal("1.5"), land_privatized=True)
    garage_regular = make_garage(db, number="71", coefficient=Decimal("2"), land_privatized=False)
    make_ownership(db, garage_privatized, person)
    make_ownership(db, garage_regular, person)

    fee_type = FeeType(code="land_tax", name="Земельный налог")
    db.add(fee_type)
    db.flush()
    account_privatized = MemberAccount(
        person_id=person.id, garage_id=garage_privatized.id, fee_type_id=fee_type.id, account_number="70001",
    )
    account_regular = MemberAccount(
        person_id=person.id, garage_id=garage_regular.id, fee_type_id=fee_type.id, account_number="71001",
    )
    db.add_all([account_privatized, account_regular])
    make_user(db, "chair30", "pass12345", role=RoleEnum.CHAIRMAN)
    db.commit()
    login(client, "chair30", "pass12345")

    resp = client.post("/finance/mass-charge", data={
        "year": "2026", "strategy": "coefficient", "fee_type_id": str(fee_type.id),
        "base_amount": "1000", "base_amount_privatized": "300", "round_up": "0",
    })
    assert resp.status_code == 200
    db.expire_all()

    charge_privatized = db.query(Charge).filter_by(account_id=account_privatized.id).one()
    charge_regular = db.query(Charge).filter_by(account_id=account_regular.id).one()
    # приватизированный: 300 (base_amount_privatized) × 1.5 (коэфф.) = 450
    assert charge_privatized.amount == Decimal("450.00")
    # обычный: 1000 (base_amount) × 2 (коэфф.) = 2000
    assert charge_regular.amount == Decimal("2000.00")


def test_mass_charge_coefficient_non_land_tax_uses_single_amount(app, db, client):
    """Регрессия: для видов взноса, отличных от земельного налога, поле
    base_amount_privatized не участвует в расчёте вовсе — сумма едина для
    всех гаражей, приватизирован участок или нет."""
    person = make_person(db, full_name="Взносов Иван Иванович")
    garage_privatized = make_garage(db, number="72", coefficient=Decimal("1"), land_privatized=True)
    garage_regular = make_garage(db, number="73", coefficient=Decimal("1"), land_privatized=False)
    make_ownership(db, garage_privatized, person)
    make_ownership(db, garage_regular, person)

    fee_type = FeeType(code="membership", name="Членский взнос")
    db.add(fee_type)
    db.flush()
    account_privatized = MemberAccount(
        person_id=person.id, garage_id=garage_privatized.id, fee_type_id=fee_type.id, account_number="72001",
    )
    account_regular = MemberAccount(
        person_id=person.id, garage_id=garage_regular.id, fee_type_id=fee_type.id, account_number="73001",
    )
    db.add_all([account_privatized, account_regular])
    make_user(db, "chair31", "pass12345", role=RoleEnum.CHAIRMAN)
    db.commit()
    login(client, "chair31", "pass12345")

    resp = client.post("/finance/mass-charge", data={
        "year": "2026", "strategy": "coefficient", "fee_type_id": str(fee_type.id),
        "base_amount": "500", "round_up": "0",
    })
    assert resp.status_code == 200
    db.expire_all()

    charge_privatized = db.query(Charge).filter_by(account_id=account_privatized.id).one()
    charge_regular = db.query(Charge).filter_by(account_id=account_regular.id).one()
    assert charge_privatized.amount == Decimal("500.00")
    assert charge_regular.amount == Decimal("500.00")


def test_supervisor_charges_own_garages_and_chairman_does_not_double(app, db, client):
    """Старший начисляет только на свои гаражи (чужой из формы не проходит),
    председатель потом — только тем, кому за год ещё не начислено."""
    fee = FeeType(code="membership", name="Членский взнос", type_code="2")
    db.add_all([fee, Cooperative(full_name="ГСК", inn="1", kpp="1", ogrn="1", supervisors_full_access=True)])
    db.flush()
    garages, accounts = [], []
    for n in ("1", "2", "3"):
        garage, person = make_garage(db, number=n), make_person(db, f"Владелец Гаража{n}")
        make_ownership(db, garage, person)
        account = MemberAccount(person_id=person.id, garage_id=garage.id, fee_type_id=fee.id, account_number=f"200{n}")
        db.add(account)
        garages.append(garage)
        accounts.append(account)
    db.flush()
    # перенесённый долг прежнего собственника — не взнос за год
    db.add(Charge(account_id=accounts[2].id, year=2026, amount=50, related_person_id=accounts[0].person_id))
    senior = make_person(db, "Старший Ряда")
    make_user(db, "senior", "pass12345", role=RoleEnum.BOARD, person=senior)
    make_user(db, "chair", "pass12345", role=RoleEnum.CHAIRMAN)
    db.add(GarageSupervisor(person_id=senior.id, garage_id=garages[0].id))
    db.commit()

    def amounts():
        db.expire_all()
        return [sorted(c.amount for c in db.query(Charge).filter_by(account_id=a.id)) for a in accounts]

    data = {"strategy": "total_area", "fee_type_id": str(fee.id), "total_amount": "3000", "round_up": "0"}
    login(client, "senior", "pass12345")
    body = client.get("/finance/mass-charge").get_data(as_text=True)
    assert f'id="garageCheck{garages[0].id}"' in body and f'id="garageCheck{garages[1].id}"' not in body
    client.post("/finance/mass-charge", data={**data, "year": "2026", "garage_id": str(garages[1].id)})
    assert amounts() == [[], [], [50]]
    # сумма — на весь кооператив, своему гаражу — треть
    client.post("/finance/mass-charge", data={**data, "year": "2026"})
    assert amounts() == [[1000], [], [50]]
    client.get("/auth/logout")

    login(client, "chair", "pass12345")
    body = client.post("/finance/mass-charge", data={**data, "year": "2026"}).get_data(as_text=True)
    assert "Пропущено, за этот год уже начислено" in body
    assert amounts() == [[1000], [1000], [50, 1000]]
    # повторно — никому; отдельный сбор — отметкой; другой год — как обычно
    client.post("/finance/mass-charge", data={**data, "year": "2026"})
    assert amounts() == [[1000], [1000], [50, 1000]]
    client.post("/finance/mass-charge", data={**data, "year": "2026", "charge_again": "on"})
    assert amounts() == [[1000, 1000], [1000, 1000], [50, 1000, 1000]]
    client.post("/finance/mass-charge", data={**data, "year": "2027"})
    assert [len(x) for x in amounts()] == [3, 3, 4]


def test_only_with_meter(app, db, client):
    """Правило «без счётчика не начислять»: сумма делится только между гаражами со счётчиком."""
    fee = FeeType(code="membership", name="Членский взнос", type_code="2")
    db.add(fee)
    db.flush()
    fee.no_charge_groups = "no_meter"
    accounts = []
    for n in ("1", "2", "3"):
        garage, person = make_garage(db, number=n), make_person(db, f"Владелец Гаража{n}")
        make_ownership(db, garage, person)
        account = MemberAccount(person_id=person.id, garage_id=garage.id, fee_type_id=fee.id, account_number=f"300{n}")
        db.add(account)
        accounts.append(account)
        if n != "3":
            db.add(ElectricityMeter(garage_id=garage.id, meter_number=n))
    make_user(db, "chair", "pass12345", role=RoleEnum.CHAIRMAN)
    db.commit()
    login(client, "chair", "pass12345")

    def amounts():
        db.expire_all()
        return [[c.amount for c in db.query(Charge).filter_by(account_id=a.id).order_by(Charge.id)] for a in accounts]

    data = {"year": "2027", "fee_type_id": str(fee.id), "round_up": "0"}
    area = {**data, "strategy": "total_area", "total_amount": "3000"}
    # выбран только гараж без счётчика — не начисляется никому
    client.post("/finance/mass-charge", data={**area, "garage_id": str(accounts[2].garage_id)})
    assert amounts() == [[], [], []]
    body = client.post("/finance/mass-charge", data=area).get_data(as_text=True)
    assert amounts() == [[1500], [1500], []]
    # в форме после начисления гараж без счётчика остаётся в списке
    assert f'id="garageCheck{accounts[2].garage_id}"' in body
    assert "без счётчика" in body
    # начисляется всем — и тому, кому ещё не начислено
    fee.no_charge_groups = ""
    db.commit()
    client.post("/finance/mass-charge", data={**data, "strategy": "coefficient", "base_amount": "100"})
    assert amounts() == [[1500], [1500], [100]]


def test_mass_charge_result_in_modal(app, db, client):
    """Итог — окном поверх формы с переходом к бланкам ведомостей того же года."""
    person = make_person(db, full_name="Окнов Иван Иванович")
    garage = make_garage(db, number="74")
    make_ownership(db, garage, person)
    fee_type = FeeType(code="membership", name="Членский взнос")
    db.add(fee_type)
    db.flush()
    db.add(MemberAccount(person_id=person.id, garage_id=garage.id, fee_type_id=fee_type.id, account_number="74001"))
    make_user(db, "chair74", "pass12345", role=RoleEnum.CHAIRMAN)
    db.commit()
    login(client, "chair74", "pass12345")

    assert 'id="massChargeResult"' not in client.get("/finance/mass-charge").get_data(as_text=True)
    data = {"year": "2027", "strategy": "coefficient", "fee_type_id": str(fee_type.id), "base_amount": "500"}
    body = client.post("/finance/mass-charge", data=data).get_data(as_text=True)
    assert 'id="massChargeResult"' in body and "Окнов Иван Иванович" in body
    assert "/finance/collection-sheets/?year=2027" in body
    assert "Ничего не начислено." not in body
    assert "Ничего не начислено." in client.post("/finance/mass-charge", data=data).get_data(as_text=True)
