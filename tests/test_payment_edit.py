"""Правка внесённых платежей: счёт члена и гараж (app/payment_edit.py)."""
import datetime as dt
from decimal import Decimal

import pytest

from app import payment_edit
from app.accounting import balance, charge_paid_amount
from app.models import AuditLog, Charge, FeeType, MemberAccount, Payment, PersonalAccount, RoleEnum
from tests.conftest import login, make_garage, make_ownership, make_person, make_user


@pytest.fixture
def data(db):
    garage, person = make_garage(db, number="701"), make_person(db, "Плательщиков Пётр")
    make_ownership(db, garage, person)
    db.add(PersonalAccount(garage_id=garage.id, account_number="30701"))
    fee = FeeType(code="membership", name="Членский взнос", type_code="2")
    db.add(fee)
    db.flush()
    account = MemberAccount(person_id=person.id, garage_id=garage.id, fee_type_id=fee.id, account_number="20701")
    db.add(account)
    db.flush()
    charge = Charge(account_id=account.id, year=2027, amount=Decimal("1000"))
    mine = Payment(account_id=account.id, date=dt.date(2026, 12, 18), amount=Decimal("1000"), comment="Л/С 20701")
    power = Payment(garage_id=garage.id, date=dt.date(2026, 12, 18), amount=Decimal("50"), payer_person_id=person.id)
    db.add_all([charge, mine, power])
    make_user(db, "board", "pass12345", role=RoleEnum.BOARD)
    make_user(db, "chair", "pass12345", role=RoleEnum.CHAIRMAN)
    make_user(db, "member", "pass12345", person=person)
    db.commit()
    return account, garage, person, charge, mine, power


def test_member_payment(client, db, data):
    account, _g, _p, charge, payment, _power = data
    url = f"/finance/member-accounts/{account.id}/payments/{payment.id}/edit"
    login(client, "member", "pass12345")
    client.post(url, data={"date": "2026-12-19", "amount": "1"})
    db.expire_all()
    assert payment.amount == 1000
    client.get("/auth/logout")

    login(client, "board", "pass12345")
    body = client.get(f"/finance/member-accounts/{account.id}").get_data(as_text=True)
    assert "editPaymentModal" in body and f'data-payment-id="{payment.id}"' in body
    client.post(url, data={"date": "2026-12-19", "amount": "600,50", "comment": "Л/С 20701: аванс"})
    db.expire_all()
    assert (payment.date, payment.amount, payment.comment) == (dt.date(2026, 12, 19), Decimal("600.50"), "Л/С 20701: аванс")
    assert charge_paid_amount(charge) == Decimal("600.50") and balance(account) == Decimal("-399.50")
    assert "18.12.2026" in db.query(AuditLog).filter_by(action="payment.edit").one().summary
    for bad in ({"date": "", "amount": "5"}, {"date": "2026-12-19", "amount": "0"}, {"date": "2026-12-19", "amount": "abc"}):
        client.post(url, data=bad)
    db.expire_all()
    assert payment.amount == Decimal("600.50")
    # чужой счёт в адресе
    assert client.post(f"/finance/member-accounts/9999/payments/{payment.id}/edit", data={}).status_code == 404


def test_paired_and_bank_payments(client, db, data, monkeypatch):
    account, _g, _p, charge, payment, _power = data
    login(client, "chair", "pass12345")
    url = f"/finance/member-accounts/{account.id}/payments/{payment.id}/edit"
    form = {"date": "2026-12-25", "amount": "5", "comment": "новый"}
    # из выписки — только комментарий
    with monkeypatch.context() as m:
        m.setattr(payment_edit, "bank_payment_ids", lambda payments: {payment.id})
        client.post(url, data=form)
    db.expire_all()
    assert (payment.amount, payment.date, payment.comment) == (1000, dt.date(2026, 12, 18), "новый")
    # половина зачёта — не правится
    payment.offset_charge_id = charge.id
    db.commit()
    client.post(url, data={**form, "comment": "другой"})
    db.expire_all()
    assert payment.comment == "новый" and payment.amount == 1000
    assert f'data-payment-id="{payment.id}"' not in client.get(f"/finance/member-accounts/{account.id}").get_data(as_text=True)


def test_garage_payment(client, db, data):
    _a, garage, person, _c, mine, power = data
    url = f"/garages/{garage.id}/payments/{power.id}/edit"
    form = {"date": "2026-12-19", "amount": "70", "payer_person_id": person.id, "comment": ""}
    login(client, "board", "pass12345")
    assert client.post(url, data=form).status_code == 403
    client.get("/auth/logout")
    login(client, "chair", "pass12345")
    body = client.get(f"/garages/{garage.id}?tab=account").get_data(as_text=True)
    assert "Исправить платёж" in body and f'<option value="{power.id}"' in body
    client.post(url, data=form)
    db.expire_all()
    assert (power.date, power.amount, power.payer_person_id) == (dt.date(2026, 12, 19), 70, person.id)
    # платёж со счёта члена через адрес гаража не правится
    assert client.post(f"/garages/{garage.id}/payments/{mine.id}/edit", data=form).status_code == 404
