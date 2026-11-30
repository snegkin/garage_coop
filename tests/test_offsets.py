"""
Зачёт встречных требований (app/offsets.py): кооператив должен человеку
(начисление к выплате), человек — кооперативу (взносы, электричество);
долги гасятся друг другом без денег и отменяются только целиком.
"""
import datetime as dt
from decimal import Decimal

from app import offsets
from app.accounting import balance, counterparty_balance
from app.models import (
    Charge, CounterpartyPayment, Expense, FeeType, MemberAccount, Payment, PersonalAccount, RoleEnum,
)
from app.year_report import owed_people

from tests.conftest import make_person, make_garage, make_ownership, make_user, login

TODAY = dt.date.today()


def _setup(db, client):
    person = make_person(db, full_name="Егоров Иван Петрович")
    membership = FeeType(code="membership", name="Членский взнос", type_code="1")
    db.add(membership)
    db.flush()
    garage = make_garage(db, number="15")
    make_ownership(db, garage, person)
    db.add(PersonalAccount(garage_id=garage.id, account_number="E015"))
    db.add(Charge(garage_id=garage.id, year=TODAY.year, amount=Decimal("500.00")))
    account = MemberAccount(person_id=person.id, garage_id=garage.id, fee_type_id=membership.id,
                            account_number="15001")
    db.add(account)
    db.flush()
    db.add(Charge(account_id=account.id, year=TODAY.year, amount=Decimal("3000.00")))
    make_user(db, "chair_offset", "pass12345", role=RoleEnum.CHAIRMAN)
    make_user(db, "board_offset", "pass12345", role=RoleEnum.BOARD)
    db.commit()
    login(client, "chair_offset", "pass12345")
    # Кооператив должен ему 2000 ₽ — начислено к выплате.
    client.post("/year-report/expenses/new", data={
        "date": TODAY.isoformat(), "amount": "2000", "mode": "accrued", "person_id": person.id,
        "category": "Оплата труда", "description": "Покос травы",
    })
    db.expire_all()
    counterparty = db.query(Expense).filter_by(person_id=person.id).one().counterparty
    return person, garage, account, counterparty


def _offset(client, person, counterparty, garage_amount="", account_amount="", account=None, garage=None):
    return client.post(f"/finance/persons/{person.id}/offset", data={
        "counterparty_id": counterparty.id, "date": TODAY.isoformat(), "basis": "заявление от 30.11.2026",
        f"amount-garage-{garage.id}": garage_amount, f"amount-account-{account.id}": account_amount,
    })


def test_offset_settles_both_sides(app, db, client):
    person, garage, account, counterparty = _setup(db, client)
    page = client.get(f"/persons/{person.id}").get_data(as_text=True)
    assert "Зачесть долг кооператива" in page
    # Предзаполнено: 500 на электричество, остальные 1500 — на взносы.
    assert 'name="amount-garage-%d"' % garage.id in page and "1500,00" in page

    assert _offset(client, person, counterparty, "500", "1500", account, garage).status_code == 302
    db.expire_all()
    assert balance(garage) == Decimal("0")
    assert balance(account) == Decimal("-1500.00")
    assert counterparty_balance(counterparty) == Decimal("0")
    settlement = db.query(CounterpartyPayment).one()
    assert settlement.bank_account_id is None and not settlement.adjusts_bank_balance
    assert settlement.amount == Decimal("2000.00") and "заявление" in settlement.comment
    assert {p.amount for p in settlement.offset_payments} == {Decimal("500.00"), Decimal("1500.00")}
    with app.test_request_context():
        assert not owed_people()


def test_offset_limits_and_permissions(app, db, client):
    person, garage, account, counterparty = _setup(db, client)
    _offset(client, person, counterparty, "600", "", account, garage)        # больше долга по счёту
    _offset(client, person, counterparty, "500", "2000", account, garage)    # больше долга кооператива
    _offset(client, person, counterparty, "", "", account, garage)           # пусто
    db.expire_all()
    assert db.query(Payment).count() == 0 and db.query(CounterpartyPayment).count() == 0

    client.get("/logout")
    login(client, "board_offset", "pass12345")
    _offset(client, person, counterparty, "500", "", account, garage)
    db.expire_all()
    assert db.query(Payment).count() == 0


def test_cancel_offset_and_guards(app, db, client):
    person, garage, account, counterparty = _setup(db, client)
    _offset(client, person, counterparty, "500", "1000", account, garage)
    db.expire_all()
    settlement = db.query(CounterpartyPayment).one()
    member_payment = db.query(Payment).filter_by(account_id=account.id).one()

    # По одной половине не удаляется и не правится.
    client.post(f"/finance/member-accounts/{account.id}/payments/{member_payment.id}/delete")
    client.post(f"/counterparties/{counterparty.id}/payments/{settlement.id}/reverse",
                data={"date": TODAY.isoformat()})
    db.expire_all()
    assert db.query(Payment).count() == 2 and db.query(CounterpartyPayment).count() == 1
    page = client.get(f"/finance/member-accounts/{account.id}").get_data(as_text=True)
    assert "Отменить зачёт" in page

    client.post(f"/finance/offsets/{settlement.id}/cancel")
    db.expire_all()
    assert db.query(Payment).count() == 0 and db.query(CounterpartyPayment).count() == 0
    assert balance(account) == Decimal("-3000.00") and balance(garage) == Decimal("-500.00")
    assert counterparty_balance(counterparty) == Decimal("-2000.00")


def test_deleting_account_drops_its_share(app, db, client):
    person, garage, account, counterparty = _setup(db, client)
    _offset(client, person, counterparty, "500", "1000", account, garage)
    client.post(f"/finance/member-accounts/{account.id}/delete")
    db.expire_all()
    assert db.get(MemberAccount, account.id) is None
    settlement = db.query(CounterpartyPayment).one()
    assert settlement.amount == Decimal("500.00")
    assert counterparty_balance(counterparty) == Decimal("-1500.00")
    with app.test_request_context():
        assert offsets.creditors(person)[0]["owed"] == Decimal("1500.00")
