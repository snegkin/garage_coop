"""Заброшенные гаражи (Garage.abandoned): не начисляется, не портит сводки, прошлое не трогает."""
from decimal import Decimal

from app.accounting import garage_fee_excluded
from app.collection_sheets import _garage_rows
from app.finance import _dues_by_garage
from app.models import AuditLog, Charge, FeeType, Garage, GarageSupervisor, MemberAccount, RoleEnum
from app.supervisors import coverage
from tests.conftest import login, make_garage, make_ownership, make_person, make_user


def _setup(db):
    fee = db.query(FeeType).filter_by(code="membership").first()
    if fee is None:
        fee = FeeType(code="membership", name="Членский взнос", type_code="02")
        db.add(fee)
        db.flush()
    garages, accounts = [], []
    for i, number in enumerate(("901", "902")):
        garage, person = make_garage(db, number=number), make_person(db, f"Владелец {number}")
        make_ownership(db, garage, person)
        account = MemberAccount(person_id=person.id, garage_id=garage.id, fee_type_id=fee.id, account_number=f"9{i}")
        db.add(account)
        garages.append(garage)
        accounts.append(account)
    make_user(db, "chair", "pass12345", role=RoleEnum.CHAIRMAN)
    db.commit()
    return garages, accounts, fee


def test_mark_and_mass_charge(client, db):
    (g1, g2), (a1, a2), fee = _setup(db)
    login(client, "chair", "pass12345")
    client.post(f"/garages/{g2.id}/abandoned", data={"abandoned": "1"})
    db.expire_all()
    assert db.get(Garage, g2.id).abandoned and db.get(Garage, g2.id).coefficient == 1
    assert db.query(AuditLog).filter_by(action="garage.abandoned").count() == 1

    # вся сумма — на оставшийся гараж, даже если заброшенный отмечен в запросе
    client.post("/finance/mass-charge", data={
        "year": "2027", "strategy": "total_area", "fee_type_id": fee.id, "total_amount": "1000",
        "garage_id": [g1.id, g2.id]})
    assert [(c.account_id, c.amount) for c in db.query(Charge)] == [(a1.id, Decimal("1000"))]
    assert garage_fee_excluded(g2, fee)

    body = client.get("/garages/").get_data(as_text=True)
    assert "заброшено" in body and 'data-groups="abandoned"' in body
    assert client.get("/dashboard").status_code == 200

    # правка гаража отметку не сбрасывает; снимается своей кнопкой
    client.post(f"/garages/{g2.id}/edit", data={"number": "902", "area_sqm": "18"})
    db.expire_all()
    assert db.get(Garage, g2.id).abandoned
    client.post(f"/garages/{g2.id}/abandoned", data={"abandoned": "0"})
    db.expire_all()
    assert not db.get(Garage, g2.id).abandoned


def test_summaries_skip_it_but_keep_the_past(app, db):
    (g1, g2), (a1, a2), fee = _setup(db)
    g2.abandoned = True
    db.add(Charge(account_id=a1.id, year=2027, amount=Decimal("500")))
    db.add(GarageSupervisor(person_id=a1.person_id, garage_id=g1.id))
    db.commit()
    assert [r["garage"].number for r in _dues_by_garage(2027)["rows"]] == ["901"]
    assert [r["number"] for r in _garage_rows([g1, g2], 2028, False)] == ["901"]
    # с галочкой «и гаражи без людей» — строка есть, хозяина впишут от руки
    assert [r["number"] for r in _garage_rows([g1, g2], 2028, True)] == ["901", "902"]
    assert coverage()["orphans"] == []

    # старый долг не прячется
    db.add(Charge(account_id=a2.id, year=2025, amount=Decimal("300")))
    db.commit()
    db.expire_all()
    assert [r["garage"].number for r in _dues_by_garage(2025)["rows"]] == ["901", "902"]
    assert [r["number"] for r in _garage_rows([g1, g2], 2028, False)] == ["901", "902"]
