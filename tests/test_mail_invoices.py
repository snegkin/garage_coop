"""Счета Озона из почты (app/mail_invoices.py) и оплата заведённых счетов
по выписке (year_report.settles_existing / auto_settle_statement_lines).

Тексты счетов — tests/fixtures/ozon/*.txt: вывод `pdftotext -layout`
настоящих счетов-оферт Озона, плательщик заменён на тестовый."""
import datetime as dt
import email.policy
import pathlib
from decimal import Decimal
from email.message import EmailMessage

from app import mail_client, mail_invoices
from app.models import (
    BankAccount, BankStatementLine, Cooperative, Counterparty, CounterpartyPayment, Document, DocumentType, Expense,
    ExpenseKind,
)
from app.year_report import auto_settle_statement_lines, settles_existing
from tests.test_mailbox import FakeImapConn, _make_settings

FIXTURES = pathlib.Path(__file__).parent / "fixtures" / "ozon"
COOP_INN = "7600000001"


def _text(number):
    return (FIXTURES / f"invoice-{number}.txt").read_text(encoding="utf-8")


def _ozon(db, prepaid=True):
    cp = Counterparty(name='ООО "ИНТЕРНЕТ РЕШЕНИЯ"', inn=mail_invoices.OZON_INN, prepaid=prepaid)
    db.add(cp)
    db.flush()
    return cp


def _ozon_email(number, date="Thu, 26 Nov 2026 19:44:50 +0000", sender="mailer@sender.ozon.ru"):
    msg = EmailMessage(policy=email.policy.default)
    msg["Subject"] = f"Счет для оплаты заказа № 0161382282-{number} от 26.11.2026"
    msg["From"] = f"Ozon для бизнеса <{sender}>"
    msg["To"] = "pravlenie@example.com"
    msg["Date"] = date
    msg.set_content("Счет для оплаты заказа во вложении", subtype="html")
    # Как у Озона: PDF, помеченный как Excel.
    msg.add_attachment(f"%PDF-1.7 order {number}".encode(), maintype="application",
                       subtype="vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                       filename="Счет-оферта на заказ.pdf")
    return msg.as_bytes()


def _ozon_closing_email(number, date="Sat, 05 Dec 2026 07:46:50 +0000"):
    msg = EmailMessage(policy=email.policy.default)
    msg["Subject"] = f"Сопроводительные документы по заказу 0161382282-{number}"
    msg["From"] = "Ozon для бизнеса <mailer@sender.ozon.ru>"
    msg["To"] = "pravlenie@example.com"
    msg["Date"] = date
    msg.set_content("Документы во вложении", subtype="html")
    msg.add_attachment(f"%PDF-1.7 upd {number}".encode(), maintype="application",
                       subtype="vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                       filename="Сопроводительные документы (УПД).pdf")
    return msg.as_bytes()


def _fake_pdf_text(monkeypatch):
    def fake(data):
        kind, number = data.decode().rsplit(" ", 2)[-2:]
        if kind == "upd":
            return (FIXTURES / f"upd-{number}.txt").read_text(encoding="utf-8")
        return _text(number)
    monkeypatch.setattr(mail_invoices, "pdf_text", fake)


# --- Разбор счёта ---------------------------------------------------------

def test_parse_single_line_item():
    inv = mail_invoices.parse_ozon_invoice(_text("0011"))
    assert inv.number == "0161382282-0011"
    assert inv.date == dt.date(2026, 11, 26)
    assert inv.amount == Decimal("561.00")
    assert inv.seller_inn == mail_invoices.OZON_INN
    assert inv.payer_inn == COOP_INN
    assert [i.name for i in inv.items] == ["Зажим прокалывающий для СИП 6-95/1,5-16 мм, ответвительный прокол, 4 шт."]


def test_parse_item_name_continues_left_of_type_column():
    """Перенос «Электроника и / электротовары» в колонке типа не попадает в название."""
    inv = mail_invoices.parse_ozon_invoice(_text("0012"))
    assert inv.amount == Decimal("1774.00")
    assert inv.items[0].name == "Картридж MLT-D108S/ML-1610D3 (2 штуки) для Samsung ML 1610/1615 ELC (1500 стр.*2)"
    assert inv.description().startswith("Заказ Ozon 0161382282-0012: Картридж")


def test_parse_rejects_other_text():
    assert mail_invoices.parse_ozon_invoice("Акт сверки взаимных расчётов") is None


def test_pdf_attachment_found_by_signature():
    pdfs = mail_invoices.pdf_attachments(_ozon_email("0011"))
    assert pdfs == [b"%PDF-1.7 order 0011"]


def test_pdftotext_reads_pdf(app):
    """Настоящий PDF через pdftotext (poppler-utils): weasyprint его и делает."""
    import shutil
    import pytest
    if shutil.which("pdftotext") is None:
        pytest.skip("pdftotext не установлен")
    from weasyprint import HTML
    data = HTML(string="<p>Счет-Оферта № 0161382282-0099 от 01.12.2026</p><p>Сумма к оплате: 1 234,50</p>").write_pdf()
    text = mail_invoices.pdf_text(data)
    inv = mail_invoices.parse_ozon_invoice(text)
    assert inv.number == "0161382282-0099" and inv.amount == Decimal("1234.50")


# --- Из почты в расходы ---------------------------------------------------

def test_import_creates_invoice_with_document_and_category(app, db, monkeypatch):
    _make_settings(db)
    cp = _ozon(db)
    db.commit()
    fake = FakeImapConn({1: _ozon_email("0011"), 2: _ozon_email("0012")})
    monkeypatch.setattr(mail_client, "_connect_imap", lambda settings: fake)
    _fake_pdf_text(monkeypatch)

    log = mail_invoices.import_mail_invoices()
    assert "0161382282-0011" in log and "0161382282-0012" in log

    expenses = {e.amount: e for e in db.query(Expense).filter_by(counterparty_id=cp.id)}
    clamp, cartridge = expenses[Decimal("561.00")], expenses[Decimal("1774.00")]
    assert clamp.kind == ExpenseKind.INVOICE and cartridge.kind == ExpenseKind.INVOICE
    assert clamp.date == dt.date(2026, 11, 26)
    assert clamp.category == "Электрика"
    assert cartridge.category == "Канцелярия"
    doc = clamp.documents[0]
    assert doc.doc_type == DocumentType.INVOICE and doc.number == "0161382282-0011"
    assert doc.is_internal and doc.counterparty_id == cp.id
    # Письма прочитанными не стали.
    assert not any("\\Seen" in flags for flags in fake.flags.values())

    # Повторный проход ничего не дублирует.
    assert "новых нет" in mail_invoices.import_mail_invoices()
    assert db.query(Expense).filter_by(counterparty_id=cp.id).count() == 2
    assert db.query(Document).filter_by(counterparty_id=cp.id).count() == 2


def test_import_attaches_to_expense_already_booked_from_statement(app, db, monkeypatch):
    _make_settings(db)
    cp = _ozon(db, prepaid=False)
    booked = Expense(counterparty_id=cp.id, date=dt.date(2026, 11, 27), amount=Decimal("561.00"),
                     category="Электрика", description="Оплата по заказу 0161382282-0011 от 26.11.2026",
                     kind=ExpenseKind.CHARGE)
    db.add(booked)
    db.commit()
    monkeypatch.setattr(mail_client, "_connect_imap", lambda settings: FakeImapConn({1: _ozon_email("0011")}))
    _fake_pdf_text(monkeypatch)

    assert "приложен" in mail_invoices.import_mail_invoices()
    assert db.query(Expense).filter_by(counterparty_id=cp.id).count() == 1
    assert [d.number for d in booked.documents] == ["0161382282-0011"]


def test_import_skips_other_payer_and_other_senders(app, db, monkeypatch):
    _make_settings(db)
    db.add(Cooperative(full_name="ГСК", inn="7600000999", kpp="760001001", ogrn="1027600000000"))
    cp = _ozon(db)
    db.commit()
    fake = FakeImapConn({1: _ozon_email("0011"), 2: _ozon_email("0012", sender="phish@ozon-bonus.example")})
    monkeypatch.setattr(mail_client, "_connect_imap", lambda settings: fake)
    _fake_pdf_text(monkeypatch)

    log = mail_invoices.import_mail_invoices()
    assert "не наш" in log
    assert db.query(Expense).filter_by(counterparty_id=cp.id).count() == 0


# --- Оплата по выписке ----------------------------------------------------

def _bank(db):
    account = BankAccount(bank_name="Банк", bik="044525000", checking_account="40703810000000000001", is_primary=True)
    db.add(account)
    db.flush()
    return account


def _debit(db, account, amount, inn, purpose, name="ООО Получатель", day=1):
    line = BankStatementLine(bank_account_id=account.id, external_uid=f"u{amount}{day}{inn}",
                             operation_date=dt.date(2026, 12, day), direction="debit", amount=Decimal(amount),
                             counterparty_name=name, counterparty_inn=inn, payment_purpose=purpose)
    db.add(line)
    db.flush()
    return line


def _invoice(db, cp, amount, description, kind=ExpenseKind.INVOICE, number=None):
    e = Expense(counterparty_id=cp.id, date=dt.date(2026, 11, 26), amount=Decimal(amount), category="Прочее",
                description=description, kind=kind)
    db.add(e)
    db.flush()
    if number:
        db.add(Document(doc_type=DocumentType.INVOICE, number=number, date=e.date, title="Счёт",
                        counterparty_id=cp.id, expense_id=e.id, is_internal=True))
        db.flush()
    return e


def test_statement_pays_ozon_invoice_by_order_number(app, db):
    account = _bank(db)
    cp = _ozon(db)
    _invoice(db, cp, "561.00", "Заказ Ozon 0161382282-0011: зажим", number="0161382282-0011")
    _invoice(db, cp, "561.00", "Заказ Ozon 0161382282-0014: зажим ещё", number="0161382282-0014")
    line = _debit(db, account, "561.00", mail_invoices.OZON_INN, "Оплата по заказу 0161382282-0011 от 26.11.2026")
    db.commit()

    assert auto_settle_statement_lines() == 1
    payment = db.query(CounterpartyPayment).one()
    assert payment.bank_statement_line_id == line.id and payment.amount == Decimal("561.00")
    assert payment.adjusts_bank_balance is False
    # Новых расходов нет.
    assert db.query(Expense).filter_by(counterparty_id=cp.id).count() == 2
    # Второй проход строку уже не трогает.
    assert auto_settle_statement_lines() == 0


def test_statement_pays_single_unpaid_charge_of_other_counterparty(app, db):
    account = _bank(db)
    cp = Counterparty(name="ООО Хостинг", inn="7800000001")
    db.add(cp)
    db.flush()
    _invoice(db, cp, "500.00", "Хостинг декабрь", kind=ExpenseKind.CHARGE)
    _debit(db, account, "500.00", "7800000001", "Оплата по счету 123")
    db.commit()
    assert auto_settle_statement_lines() == 1


def test_statement_ambiguous_or_new_spending_left_for_manual_booking(app, db):
    account = _bank(db)
    cp = Counterparty(name="ООО Магазин", inn="7800000002")
    db.add(cp)
    db.flush()
    _invoice(db, cp, "300.00", "Товар 1", kind=ExpenseKind.CHARGE)
    _invoice(db, cp, "300.00", "Товар 2", kind=ExpenseKind.CHARGE)
    ambiguous = _debit(db, account, "300.00", "7800000002", "Оплата товара")
    new_spending = _debit(db, account, "450.00", "7800000002", "Оплата товара", day=2)
    db.commit()

    assert settles_existing(ambiguous, cp) is False
    assert settles_existing(new_spending, cp) is False
    assert auto_settle_statement_lines() == 0


def test_payment_with_order_number_pays_its_own_expense_not_oldest(app, db):
    """FIFO отдал бы оплату заказа 0013 старому неоплаченному 0012."""
    account = _bank(db)
    cp = _ozon(db, prepaid=False)
    older = _invoice(db, cp, "1774.00", "Картридж", kind=ExpenseKind.CHARGE)
    newer = _invoice(db, cp, "251.00", "Заказ Ozon 0161382282-0013: клемма", kind=ExpenseKind.CHARGE,
                     number="0161382282-0013")
    _debit(db, account, "251.00", mail_invoices.OZON_INN, "Оплата по заказу 0161382282-0013 от 04.12.2026", day=4)
    db.commit()

    assert auto_settle_statement_lines() == 1
    db.expire_all()
    assert sum(a.amount for a in db.get(Expense, newer.id).allocations) == Decimal("251.00")
    assert db.get(Expense, older.id).allocations == []


# --- УПД («Сопроводительные документы по заказу») -----------------------

def _upd_text(number):
    return (FIXTURES / f"upd-{number}.txt").read_text(encoding="utf-8")


def test_parse_closing_document():
    upd = mail_invoices.parse_ozon_closing(_upd_text("0011"))
    assert upd.number == "175197990" and upd.date == dt.date(2026, 12, 4)
    assert upd.order == "0161382282-0011"
    assert upd.amount == Decimal("561.00")  # «с налогом — всего», не без НДС и не НДС
    assert upd.seller_inn == mail_invoices.OZON_INN and upd.buyer_inn == COOP_INN
    assert upd.items_text == "Зажим прокалывающий для СИП 6-95/1,5-16 мм, ответвительный прокол, 4 шт."
    upd = mail_invoices.parse_ozon_closing(_upd_text("0012"))
    assert upd.amount == Decimal("1774.00")
    assert upd.items_text.startswith("Картридж MLT-D108S") and upd.items_text.endswith("(1500 стр.*2)")
    # Счёт-оферта — не УПД.
    assert mail_invoices.parse_ozon_closing(_text("0011")) is None


def test_closing_documents_attached_to_order_expenses(app, db, monkeypatch):
    _make_settings(db)
    cp = _ozon(db, prepaid=False)
    db.commit()
    # УПД в ящике раньше счёта по номеру письма — всё равно ложится на счёт.
    fake = FakeImapConn({1: _ozon_closing_email("0011"), 2: _ozon_email("0011"), 3: _ozon_email("0012"),
                         4: _ozon_closing_email("0012")})
    monkeypatch.setattr(mail_client, "_connect_imap", lambda settings: fake)
    _fake_pdf_text(monkeypatch)

    log = mail_invoices.import_mail_invoices()
    assert "УПД Ozon 175197990 приложен к заказу 0161382282-0011" in log
    expenses = db.query(Expense).filter_by(counterparty_id=cp.id).all()
    assert len(expenses) == 2
    for e in expenses:
        assert sorted(d.doc_type.value for d in e.documents) == ["invoice", "utd"]
    utd = db.query(Document).filter_by(doc_type=DocumentType.UTD, number="175198096").one()
    assert utd.expense.amount == Decimal("1774.00") and utd.is_internal
    assert utd.file_name == "ozon-upd-0161382282-0012.pdf"

    assert "новых нет" in mail_invoices.import_mail_invoices()
    assert db.query(Document).filter_by(counterparty_id=cp.id).count() == 4


def _other_seller_pdf_text(monkeypatch, replace=()):
    """УПД заказа 0011 — от стороннего продавца (маркетплейс), ИП с ИНН из 12 цифр."""
    _fake_pdf_text(monkeypatch)
    base = mail_invoices.pdf_text

    def fake(data):
        text = base(data)
        if b"upd" in data:
            for old, new in (("Интернет Решения, ООО", "ИП Иванова Анна Сергеевна"),
                             (mail_invoices.OZON_INN, "770000000001"), *replace):
                assert old in text
                text = text.replace(old, new)
        return text
    monkeypatch.setattr(mail_invoices, "pdf_text", fake)


def test_closing_document_of_other_seller_attached_to_paid_order(app, db, monkeypatch):
    _make_settings(db)
    cp = _ozon(db, prepaid=False)
    db.add(Cooperative(full_name="ГМ Тест", inn=COOP_INN, kpp="760001001", ogrn="1027600000000"))
    db.commit()
    fake = FakeImapConn({1: _ozon_email("0011"), 2: _ozon_closing_email("0011")})
    monkeypatch.setattr(mail_client, "_connect_imap", lambda settings: fake)
    _other_seller_pdf_text(monkeypatch)

    assert "УПД Ozon 175197990 приложен к заказу 0161382282-0011" in mail_invoices.import_mail_invoices()
    utd = db.query(Document).filter_by(doc_type=DocumentType.UTD).one()
    assert utd.title == "УПД № 175197990 по заказу 0161382282-0011, продавец ИП Иванова Анна Сергеевна"
    assert utd.counterparty_id == cp.id and utd.expense.amount == Decimal("561.00")
    assert "новых нет" in mail_invoices.import_mail_invoices()
    assert db.query(Expense).count() == 1


def test_closing_document_of_other_seller_skipped_when_not_matching(app, db, monkeypatch):
    _make_settings(db)
    _ozon(db, prepaid=False)
    db.add(Cooperative(full_name="ГМ Тест", inn=COOP_INN, kpp="760001001", ogrn="1027600000000"))
    db.commit()
    box = {2: _ozon_closing_email("0011")}
    monkeypatch.setattr(mail_client, "_connect_imap", lambda settings: FakeImapConn(box))

    _other_seller_pdf_text(monkeypatch)
    assert "расход по заказу не заведён" in mail_invoices.import_mail_invoices()
    box[1] = _ozon_email("0011")
    _other_seller_pdf_text(monkeypatch, [("561,00", "999,00")])
    assert "в УПД 999.00 ₽, в расходе 561.00 ₽" in mail_invoices.import_mail_invoices()
    _other_seller_pdf_text(monkeypatch, [(COOP_INN, "7600000002")])
    assert "покупатель ИНН 7600000002 — не наш" in mail_invoices.import_mail_invoices()
    assert db.query(Document).filter_by(doc_type=DocumentType.UTD).count() == 0


def test_closing_document_without_invoice_creates_expense(app, db, monkeypatch):
    _make_settings(db)
    cp = _ozon(db, prepaid=False)
    db.commit()
    monkeypatch.setattr(mail_client, "_connect_imap", lambda settings: FakeImapConn({1: _ozon_closing_email("0012")}))
    _fake_pdf_text(monkeypatch)

    assert "заведён расход" in mail_invoices.import_mail_invoices()
    expense = db.query(Expense).filter_by(counterparty_id=cp.id).one()
    assert expense.kind == ExpenseKind.CHARGE and expense.amount == Decimal("1774.00")
    assert expense.date == dt.date(2026, 12, 4) and expense.category == "Канцелярия"
    assert "0161382282-0012" in expense.description
    assert [d.doc_type for d in expense.documents] == [DocumentType.UTD]


def test_order_paid_partly_from_ozon_balance(app, db):
    """Прошлый заказ не забрали — деньги на балансе Озона (аванс). Новый
    заказ: часть с баланса, по выписке — остаток с номером заказа."""
    from app.accounting import counterparty_balance, pay_counterparty
    account = _bank(db)
    cp = _ozon(db, prepaid=False)
    pay_counterparty(cp, dt.date(2026, 11, 20), Decimal("500.00"), bank_account=account,
                     comment="Оплата по заказу 0161382282-0009 от 19.11.2026", adjust_balance=False)
    # Ещё не оплаченный заказ постарше: аванс по FIFO сначала уходит ему,
    # и у нового заказа «остаток» уже не равен сумме по выписке.
    waiting = _invoice(db, cp, "300.00", "Заказ Ozon 0161382282-0014: скобы", kind=ExpenseKind.CHARGE,
                       number="0161382282-0014")
    order = _invoice(db, cp, "1774.00", "Заказ Ozon 0161382282-0015: картридж", kind=ExpenseKind.CHARGE,
                     number="0161382282-0015")
    from app.accounting import reallocate_counterparty_expenses
    reallocate_counterparty_expenses(cp)
    _debit(db, account, "1274.00", mail_invoices.OZON_INN, "Оплата по заказу 0161382282-0015 от 04.12.2026", day=4)
    db.commit()

    assert auto_settle_statement_lines() == 1
    _debit(db, account, "300.00", mail_invoices.OZON_INN, "Оплата по заказу 0161382282-0014 от 05.12.2026", day=5)
    db.commit()
    assert auto_settle_statement_lines() == 1

    db.expire_all()
    paid = lambda e: sum(a.amount for a in db.get(Expense, e.id).allocations)  # noqa: E731
    assert paid(order) == Decimal("1774.00") and paid(waiting) == Decimal("300.00")
    assert counterparty_balance(db.get(Counterparty, cp.id)) == 0


def test_closing_document_not_duplicated(app, db, monkeypatch):
    """УПД уже приложен вручную; у предоплатного — начисление по заказу уже есть."""
    _make_settings(db)
    cp = _ozon(db, prepaid=True)
    manual = _invoice(db, cp, "561.00", "Зажим прокалывающий для СИП 6-95/1,5-16мм, ответвительный прокол",
                      kind=ExpenseKind.CHARGE)
    db.add(Document(doc_type=DocumentType.UTD, title="doclegal_Upd_signed.pdf", date=dt.date(2026, 12, 4),
                    counterparty_id=cp.id,
                    expense_id=manual.id, is_internal=True))
    charge = _invoice(db, cp, "1774.00", "Картридж MLT-D108S/ML-1610D3 (2 штуки) для Samsung", kind=ExpenseKind.CHARGE)
    db.commit()
    monkeypatch.setattr(mail_client, "_connect_imap", lambda settings: FakeImapConn(
        {1: _ozon_closing_email("0011"), 2: _ozon_closing_email("0012")}))
    _fake_pdf_text(monkeypatch)

    log = mail_invoices.import_mail_invoices()
    assert "0161382282-0012" in log and "0161382282-0011" not in log
    assert db.query(Expense).filter_by(counterparty_id=cp.id).count() == 2
    assert [d.number for d in charge.documents] == ["175198096"]
    assert len(manual.documents) == 1
