"""Зачисления не от членов в выписке: «прочитано» и возврат платежа
контрагенту (bank_sync.mark_credit_read / link_refund / unlink_refund)."""
import datetime as dt
from decimal import Decimal

import pytest

from app import database
from app.accounting import counterparty_balance
from app.finance import _unmatched_statement_credits
from app.models import (
    BankAccount, BankStatementLine, Counterparty, CounterpartyPayment, Document, DocumentType, Expense, RoleEnum,
)
from app.year_report import unaccounted_debits
from tests.conftest import login, make_user

INN = "7722753969"


@pytest.fixture
def paid_twice(app, db, client):
    """Один заказ оплачен дважды, второй платёж вернулся."""
    account = BankAccount(bank_name="Банк", bik="044525092", checking_account="40703810270010004488",
                          correspondent_account="30101810645250000092", is_primary=True, balance=Decimal("1000"))
    shop = Counterparty(name="Магазин", inn=INN)
    db.add_all([account, shop])
    db.flush()

    def line(day, direction, uid, purpose, inn=INN):
        row = BankStatementLine(bank_account_id=account.id, external_uid=uid, operation_date=dt.date(2026, 12, day),
                                direction=direction, amount=Decimal("449"), counterparty_name="ООО Магазин",
                                counterparty_inn=inn, payment_purpose=purpose)
        db.add(row)
        db.flush()
        return row

    for day in (5, 6):
        debit = line(day, "debit", f"d{day}", "Оплата по заказу 2612")
        payment = CounterpartyPayment(counterparty_id=shop.id, bank_account_id=account.id, date=debit.operation_date,
                                      amount=debit.amount, bank_statement_line_id=debit.id, adjusts_bank_balance=False)
        db.add(payment)
        db.flush()
        db.add(Expense(counterparty_id=shop.id, date=debit.operation_date, amount=debit.amount, category="Электрика",
                       booked_payment_id=payment.id))
    credit = line(28, "credit", "c28", "Возврат денег клиенту")
    make_user(db, "chair_cr", "pw12345678", role=RoleEnum.CHAIRMAN)
    db.commit()
    login(client, "chair_cr", "pw12345678")
    return account.id, shop.id, credit.id


def _url(app, name, account_id, line_id):
    with app.test_request_context():
        from flask import url_for
        return url_for(f"bank_sync.{name}", account_id=account_id, line_id=line_id)


def _statement(app, client, account_id):
    with app.test_request_context():
        from flask import url_for
        url = url_for("bank_sync.statement", account_id=account_id, date_from="2026-12-01", date_to="2026-12-31")
    return client.get(url).get_data(as_text=True)


def test_refund_reverses_payment_and_drops_expense(app, db, client, paid_twice):
    account_id, shop_id, credit_id = paid_twice
    page = _statement(app, client, account_id)
    assert page.index("06.12.2026 — Магазин") < page.index("05.12.2026 — Магазин")  # повторный — первым
    second = db.query(CounterpartyPayment).filter_by(date=dt.date(2026, 12, 6)).one()
    client.post(_url(app, "link_refund", account_id, credit_id), data={"payment_id": second.id, "drop_expense": "1"})
    database.db_session.expire_all()

    reversal = db.query(CounterpartyPayment).filter(CounterpartyPayment.reverses_payment_id.isnot(None)).one()
    assert (reversal.reverses.date, reversal.date) == (dt.date(2026, 12, 6), dt.date(2026, 12, 28))
    assert reversal.bank_statement_line_id == credit_id and reversal.amount == Decimal("-449")
    assert [e.date for e in db.query(Expense)] == [dt.date(2026, 12, 5)]
    assert counterparty_balance(db.get(Counterparty, shop_id)) == 0
    assert unaccounted_debits(2026) == []  # списание не всплыло «без расхода»
    assert db.get(BankAccount, account_id).balance == Decimal("1000")
    page = _statement(app, client, account_id)
    assert "Возврат платежа от 06.12.2026" in page and "Разнести всё возможное" not in page

    # Повторно привязать нельзя; отмена возвращает платёж.
    client.post(_url(app, "link_refund", account_id, credit_id), data={"payment_id": second.id})
    assert db.query(CounterpartyPayment).count() == 3
    client.post(_url(app, "unlink_refund", account_id, credit_id))
    database.db_session.expire_all()
    assert db.query(CounterpartyPayment).count() == 2
    assert not db.query(BankStatementLine).filter_by(not_expense=True).count()


def test_refund_keeps_expense_when_asked_or_documented(app, db, client, paid_twice):
    account_id, shop_id, credit_id = paid_twice
    second = db.query(CounterpartyPayment).filter_by(date=dt.date(2026, 12, 6)).one()
    expense = db.query(Expense).filter_by(booked_payment_id=second.id).one()
    db.add(Document(doc_type=DocumentType.INVOICE, date=expense.date, title="Счёт", expense_id=expense.id,
                    counterparty_id=shop_id))
    db.commit()
    client.post(_url(app, "link_refund", account_id, credit_id), data={"payment_id": second.id, "drop_expense": "1"})
    assert db.query(Expense).count() == 2


def test_refund_rejects_foreign_payment(app, db, client, paid_twice):
    account_id, _shop, credit_id = paid_twice
    other = Counterparty(name="Другой", inn="7704217370")
    db.add(other)
    db.flush()
    payment = CounterpartyPayment(counterparty_id=other.id, date=dt.date(2026, 12, 7), amount=Decimal("449"),
                                  adjusts_bank_balance=False)
    db.add(payment)
    db.commit()
    client.post(_url(app, "link_refund", account_id, credit_id), data={"payment_id": payment.id})
    assert db.query(CounterpartyPayment).filter(CounterpartyPayment.reverses_payment_id.isnot(None)).count() == 0


def test_mark_read_and_undo(app, db, client, paid_twice):
    account_id, _shop, credit_id = paid_twice
    line = db.get(BankStatementLine, credit_id)
    line.counterparty_inn = None  # плательщик без ИНН — виден и в «Неразнесённых зачислениях»
    db.commit()
    assert [x.id for x in _unmatched_statement_credits()] == [credit_id]
    url = _url(app, "mark_credit_read", account_id, credit_id)
    client.post(url)
    database.db_session.expire_all()
    assert db.get(BankStatementLine, credit_id).not_expense and _unmatched_statement_credits() == []
    page = _statement(app, client, account_id)
    assert "прочитано" in page and "Разнести всё возможное" not in page
    resp = client.post(_url(app, "allocate_statement_line", account_id, credit_id), data={"account_number": "1"},
                       headers={"X-Requested-With": "XMLHttpRequest"})
    assert resp.get_json()["success"] is False
    client.post(url, data={"undo": "1"})
    database.db_session.expire_all()
    assert not db.get(BankStatementLine, credit_id).not_expense


def test_credit_actions_only_for_chairman(app, db, client, paid_twice):
    account_id, _shop, credit_id = paid_twice
    make_user(db, "board_cr", "pw12345678", role=RoleEnum.BOARD)
    db.commit()
    client.get("/auth/logout")
    client.post("/auth/logout")
    login(client, "board_cr", "pw12345678")
    client.post(_url(app, "mark_credit_read", account_id, credit_id))
    database.db_session.expire_all()
    assert not db.get(BankStatementLine, credit_id).not_expense
