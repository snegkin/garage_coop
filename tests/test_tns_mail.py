"""Комплект документов ТНС энерго из почты (app/tns_mail.py).

tests/fixtures/tns/komplekt-2026-10.txt — вывод `pdftotext -layout`
настоящего комплекта за октябрь 2026, покупатель и ФИО заменены на тестовые."""
import datetime as dt
import email.policy
import pathlib
from decimal import Decimal
from email.message import EmailMessage

from app import mail_client, mail_invoices, tns_mail
from app.models import (
    BankAccount, BankStatementLine, Counterparty, CounterpartyPayment, Document, DocumentType, ElectricitySettings,
    ElectricityTariff, ElectricityTariffKind, Expense, ExpenseKind, MasterMeterReading,
)
from app.year_report import auto_settle_statement_lines
from tests.test_mailbox import FakeImapConn, _make_settings

TEXT = (pathlib.Path(__file__).parent / "fixtures" / "tns" / "komplekt-2026-10.txt").read_text(encoding="utf-8")
TNS_INN = "7606052264"


def _tns_email(month="октябрь", year=2026, sender="urlic@yar.tns-e.ru"):
    msg = EmailMessage(policy=email.policy.default)
    msg["Subject"] = f'Комплект документов от ПАО "ТНС энерго Ярославль" за {month} {year}г.'
    msg["From"] = f'"ПАО \\"ТНС энерго Ярославль\\"" <{sender}>'
    msg["To"] = "pravlenie@example.com"
    msg["Date"] = "Thu, 12 Nov 2026 11:47:04 +0300"
    msg.set_content("")
    msg.add_attachment(b"%PDF-1.4 tns", maintype="application", subtype="pdf",
                       filename="17431_20261001_104403_.pdf")
    return msg.as_bytes()


def _setup(db, rate="6.3", previous=True):
    """ТНС — поставщик, тариф с 01.10.2026, показание за сентябрь."""
    cp = Counterparty(name="ТНС Энерго", inn=TNS_INN, prepaid=False)
    db.add(cp)
    db.flush()
    db.add(ElectricitySettings(supplier_id=cp.id))
    tariff = ElectricityTariff(kind=ElectricityTariffKind.SUPPLIER, rate=Decimal(rate),
                               effective_date=dt.date(2026, 10, 1))
    db.add(tariff)
    db.flush()
    if previous:
        db.add(MasterMeterReading(year=2026, month=9, reading_date=dt.date(2026, 9, 1), reading=Decimal(38893),
                                  tariff_id=tariff.id))
    db.flush()
    return cp, tariff


def _run(db, monkeypatch, messages=None):
    _make_settings(db)
    db.commit()
    monkeypatch.setattr(mail_client, "_connect_imap", lambda settings: FakeImapConn(messages or {1: _tns_email()}))
    monkeypatch.setattr(mail_invoices, "pdf_text", lambda data: TEXT)
    return mail_invoices.import_mail_invoices()


def test_parse_komplekt():
    bill = tns_mail.parse_tns_bill(TEXT)
    assert bill.number == "76250303289/390831"
    assert bill.date == dt.date(2026, 10, 31)
    assert (bill.year, bill.month) == (2026, 10)
    assert bill.amount == Decimal("4234.43") and bill.due_date == dt.date(2026, 11, 16)
    assert bill.kwh == Decimal("672.131") and bill.rate == Decimal("6.3")
    assert bill.upd_number == "761100/136434/01"
    assert bill.seller_inn == TNS_INN and bill.buyer_inn == "7600000001"
    assert bill.meter.start == Decimal(38893) and bill.meter.end == Decimal(39550)
    assert bill.line_loss == Decimal("15.131")


def test_subject_period():
    assert tns_mail.subject_period('Комплект документов от ПАО "ТНС энерго Ярославль" за октябрь 2026г.') == (2026, 10)
    assert tns_mail.subject_period("Счет для оплаты заказа № 0161382282-0011") is None


def test_import_creates_reading_expense_and_document(app, db, monkeypatch):
    cp, _tariff = _setup(db)
    log = _run(db, monkeypatch)
    assert "заведены показания и расход" in log and "(" not in log.split("—", 1)[1], log

    reading = db.query(MasterMeterReading).filter_by(year=2026, month=10).one()
    # Numeric(14, 2): потери хранятся с двумя знаками.
    assert reading.reading == Decimal(39550) and reading.line_loss.quantize(Decimal("0.01")) == Decimal("15.13")
    assert reading.amount == Decimal("4234.43")
    expense = reading.expense
    assert expense.counterparty_id == cp.id and expense.kind == ExpenseKind.CHARGE
    assert expense.amount == Decimal("4234.43") and expense.category == "Электроэнергия"
    assert expense.due_date == dt.date(2026, 11, 16)
    doc = reading.document
    assert doc.expense_id == expense.id and doc.doc_type == DocumentType.UTD
    assert doc.number == "76250303289/390831" and doc.date == dt.date(2026, 10, 31)
    assert "761100/136434/01" in doc.title and doc.is_internal

    # Повтор ничего не дублирует.
    assert "новых нет" in mail_invoices.import_mail_invoices()
    assert db.query(Expense).count() == 1 and db.query(Document).count() == 1


def test_statement_pays_tns_bill_by_invoice_number(app, db, monkeypatch):
    _setup(db)
    _run(db, monkeypatch)
    account = BankAccount(bank_name="Банк", bik="044525000", checking_account="40703810000000000001",
                          is_primary=True)
    db.add(account)
    db.flush()
    db.add(BankStatementLine(
        bank_account_id=account.id, external_uid="tns-1", operation_date=dt.date(2026, 11, 12), direction="debit",
        amount=Decimal("4234.43"), counterparty_name='ПАО "ТНС ЭНЕРГО ЯРОСЛАВЛЬ"', counterparty_inn=TNS_INN,
        payment_purpose="По счету №76250303289/390831 от 31.10.26 В том числе НДС 22 % - 763,59 рублей."))
    db.commit()
    assert auto_settle_statement_lines() == 1
    assert db.query(CounterpartyPayment).one().amount == Decimal("4234.43")


def test_import_attaches_to_reading_entered_by_hand(app, db, monkeypatch):
    cp, tariff = _setup(db)
    expense = Expense(counterparty_id=cp.id, date=dt.date(2026, 10, 1), amount=Decimal("4200.00"),
                      category="Электроэнергия", description="Электроэнергия за 10.2026 (общий счётчик)",
                      kind=ExpenseKind.CHARGE)
    db.add(expense)
    db.flush()
    db.add(MasterMeterReading(year=2026, month=10, reading_date=dt.date(2026, 10, 1), reading=Decimal(39550),
                              tariff_id=tariff.id, expense_id=expense.id))
    log = _run(db, monkeypatch)
    assert "приложен" in log and "в счёте 4234.43 ₽, в расходе 4200.00 ₽" in log
    assert db.query(Expense).count() == 1 and db.query(MasterMeterReading).count() == 2
    assert [d.number for d in expense.documents] == ["76250303289/390831"]


def test_import_reports_tariff_mismatch(app, db, monkeypatch):
    _setup(db, rate="5.66")
    log = _run(db, monkeypatch)
    assert "тариф в счёте 6.3, на сайте 5.66" in log
    # Расход — по счёту, не по тарифу на сайте.
    assert db.query(Expense).one().amount == Decimal("4234.43")


def test_skips_manual_komplekt_and_foreign_sender(app, db, monkeypatch):
    cp, _tariff = _setup(db)
    # Комплект за октябрь, загруженный раньше вручную.
    db.add(Document(doc_type=DocumentType.UTD, number="761100/136434/01", date=dt.date(2026, 10, 31),
                    title="Комплект документов", counterparty_id=cp.id, is_internal=True))
    log = _run(db, monkeypatch, {1: _tns_email(), 2: _tns_email(month="ноябрь", sender="x@tns-e.ru.example")})
    assert "новых нет" in log
    assert db.query(Expense).count() == 0


def test_attention_shows_unpaid_bill_until_paid(app, db, monkeypatch):
    from app import attention
    _setup(db)
    _run(db, monkeypatch)
    bills = attention.unpaid_due_bills()
    assert len(bills) == 1 and bills[0].due_date == dt.date(2026, 11, 16)

    account = BankAccount(bank_name="Банк", bik="044525000", checking_account="40703810000000000001",
                          is_primary=True)
    db.add(account)
    db.flush()
    db.add(BankStatementLine(
        bank_account_id=account.id, external_uid="tns-1", operation_date=dt.date(2026, 11, 12), direction="debit",
        amount=Decimal("4234.43"), counterparty_name='ПАО "ТНС ЭНЕРГО ЯРОСЛАВЛЬ"', counterparty_inn=TNS_INN,
        payment_purpose="По счету №76250303289/390831 от 31.10.26"))
    db.commit()
    auto_settle_statement_lines()
    db.commit()
    assert attention.unpaid_due_bills() == []
