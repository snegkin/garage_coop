"""УПД Бегета из почты (app/beget_mail.py).

tests/fixtures/beget/*.txt — вывод `pdftotext -layout` настоящих УПД за
август и сентябрь 2026, покупатель заменён на тестового."""
import datetime as dt
import email.policy
import pathlib
from decimal import Decimal
from email.message import EmailMessage

from app import beget_mail, mail_client, mail_invoices, mail_rules
from app.accounting import counterparty_balance
from app.models import (
    Cooperative, Counterparty, CounterpartyPayment, Document, DocumentType, Expense, ExpenseKind,
)
from tests.test_mailbox import FakeImapConn, _make_settings

FIXTURES = pathlib.Path(__file__).parent / "fixtures" / "beget"
TEXTS = {name: (FIXTURES / f"{name}.txt").read_text(encoding="utf-8")
         for name in ("upd-23006090", "upd-23006090-P", "upd-23214261-P")}
BEGET_INN = "7801451618"


def _beget_email(*pdfs, date="Fri, 02 Oct 2026 14:40:18 +0300", sender="no-reply@beget.ru"):
    msg = EmailMessage(policy=email.policy.default)
    # Как у Бегета: «P» в «Pасчетные» — латинская.
    msg["Subject"] = 'LTD Beget: Pасчетные документы от ООО "Бегет"  (аккаунт: gmtest)'
    msg["From"] = f"LTD Beget <{sender}>"
    msg["To"] = "pravlenie@example.com"
    msg["Date"] = date
    msg.set_content("Документы во вложении.")
    for name in pdfs:
        msg.add_attachment(b"%PDF-1.4 " + name.encode(), maintype="application", subtype="pdf",
                           filename=f"x/{name}.pdf")
    return msg.as_bytes()


def _setup(db, prepaid=True):
    db.add(Cooperative(full_name='ГМ "ТЕСТ"', inn="7600000001", kpp="760001001", ogrn="1027600000000"))
    cp = Counterparty(name='ООО "Бегет"', inn=BEGET_INN, prepaid=prepaid)
    db.add(cp)
    db.flush()
    # Пополнение баланса: счёт на оплату и платёж по нему.
    db.add(Expense(counterparty_id=cp.id, date=dt.date(2026, 8, 21), amount=Decimal("10000.00"),
                   category="Сайт и связь", description="Пополнение баланса",
                   kind=ExpenseKind.INVOICE if prepaid else ExpenseKind.CHARGE))
    db.add(CounterpartyPayment(counterparty_id=cp.id, date=dt.date(2026, 8, 21), amount=Decimal("10000.00"),
                               adjusts_bank_balance=False))
    db.flush()
    return cp


def _run(db, monkeypatch, messages, days=None):
    _make_settings(db)
    db.commit()
    monkeypatch.setattr(mail_client, "_connect_imap", lambda settings: FakeImapConn(messages))
    monkeypatch.setattr(mail_invoices, "pdf_text", lambda data: TEXTS[data.split(b" ", 1)[1].decode()])
    return mail_invoices.import_mail_invoices(days) if days else mail_invoices.import_mail_invoices()


def test_parse_upd():
    upd = beget_mail.parse_beget_upd(TEXTS["upd-23214261-P"])
    assert upd.number == "23214261/П" and upd.date == dt.date(2026, 9, 30)
    assert upd.amount == Decimal("480.00")
    assert upd.seller_inn == BEGET_INN and upd.buyer_inn == "7600000001"
    assert [(i.short_name(), i.amount) for i in upd.items] == [
        ("Управление конфигурацией VPS 1 CPU/1024 RAM/10240 SSD", Decimal("330.00")),
        ("Управление IP-адресацией", Decimal("150.00")),
    ]
    with_vat = beget_mail.parse_beget_upd(TEXTS["upd-23006090"])
    assert with_vat.number == "23006090" and with_vat.amount == Decimal("168.36")
    assert [i.name for i in with_vat.items] == ["Регистрация домена гм-восход.рф на 1 год"]
    # Перенос названия на втором листе не цепляет шапку таблицы.
    three = beget_mail.parse_beget_upd(TEXTS["upd-23006090-P"])
    assert three.amount == Decimal("78.64") and len(three.items) == 3
    assert sum(i.amount for i in three.items) == three.amount


def test_lookalike_subject_matches_rule(app, db):
    rule = mail_rules.rules()[mail_rules.BEGET]
    assert mail_rules.matches(rule, "no-reply@beget.ru", 'LTD Beget: Pасчетные документы от ООО "Бегет"')
    assert not mail_rules.matches(rule, "no-reply@beget.ru", "LTD Beget: Зачислен платеж. Аккаунт gmtest")


def test_import_books_charge_against_advance(app, db, monkeypatch):
    cp = _setup(db)
    assert counterparty_balance(cp) == Decimal("10000.00")
    log = _run(db, monkeypatch, {1: _beget_email("upd-23214261-P")})
    assert "начисление 480.00 ₽ по УПД № 23214261/П заведено" in log, log

    expense = db.query(Expense).filter_by(kind=ExpenseKind.CHARGE).one()
    assert expense.amount == Decimal("480.00") and expense.date == dt.date(2026, 9, 30)
    assert expense.category == "Сайт и связь"
    assert expense.description.startswith("Бегет за сентябрь 2026, УПД № 23214261/П: ")
    assert "Управление IP-адресацией 150,00 ₽" in expense.description
    doc = expense.documents[0]
    assert doc.doc_type == DocumentType.UTD and doc.number == "23214261/П" and doc.is_internal
    db.expire_all()
    assert counterparty_balance(db.get(Counterparty, cp.id)) == Decimal("9520.00")

    # Повтор ничего не дублирует.
    assert "новых нет" in mail_invoices.import_mail_invoices()
    assert db.query(Expense).filter_by(kind=ExpenseKind.CHARGE).count() == 1 and db.query(Document).count() == 1


def test_two_upds_in_one_letter_make_one_charge(app, db, monkeypatch):
    _setup(db)
    log = _run(db, monkeypatch, {1: _beget_email("upd-23006090", "upd-23006090-P",
                                                 date="Wed, 02 Sep 2026 14:28:05 +0300")}, days=120)
    assert "247.00 ₽" in log, log
    expense = db.query(Expense).filter_by(kind=ExpenseKind.CHARGE).one()
    assert expense.amount == Decimal("247.00") and expense.description.startswith("Бегет за август 2026")
    assert sorted(d.number for d in expense.documents) == ["23006090", "23006090/П"]


def test_links_documents_uploaded_by_hand(app, db, monkeypatch):
    cp = _setup(db)
    manual = Document(doc_type=DocumentType.UTD, number="23214261/П", date=dt.date(2026, 9, 30),
                      title="Договор-оферта", counterparty_id=cp.id, is_internal=True, file_path="old.pdf")
    db.add(manual)
    _run(db, monkeypatch, {1: _beget_email("upd-23214261-P")})
    assert db.query(Document).count() == 1
    assert manual.expense is not None and manual.expense.amount == Decimal("480.00")


def test_attaches_to_charge_entered_by_hand(app, db, monkeypatch):
    cp = _setup(db)
    expense = Expense(counterparty_id=cp.id, date=dt.date(2026, 9, 30), amount=Decimal("480.00"),
                      category="Сайт и связь", description="VPS за сентябрь", kind=ExpenseKind.CHARGE)
    db.add(expense)
    log = _run(db, monkeypatch, {1: _beget_email("upd-23214261-P")})
    assert f"приложены к расходу #{expense.id}" in log
    assert db.query(Expense).filter_by(kind=ExpenseKind.CHARGE).count() == 1
    assert [d.number for d in expense.documents] == ["23214261/П"]


def test_not_prepaid_is_skipped(app, db, monkeypatch):
    _setup(db, prepaid=False)
    log = _run(db, monkeypatch, {1: _beget_email("upd-23214261-P")})
    assert "не включена «Предоплата»" in log
    assert db.query(Expense).count() == 1 and db.query(Document).count() == 0


def test_foreign_buyer_and_payment_notice_skipped(app, db, monkeypatch):
    _setup(db)
    db.query(Cooperative).one().inn = "7699999999"
    notice = EmailMessage(policy=email.policy.default)
    notice["Subject"] = "LTD Beget: Зачислен платеж. Аккаунт gmtest"
    notice["From"] = "LTD Beget <no-reply@beget.com>"
    notice["Date"] = "Fri, 02 Oct 2026 12:31:33 +0300"
    notice.set_content("Зачислен платёж")
    log = _run(db, monkeypatch, {1: notice.as_bytes(), 2: _beget_email("upd-23214261-P")})
    assert "не наш" in log
    assert db.query(Document).count() == 0


def test_upload_eml_files_on_rules_page(app, db, client, monkeypatch):
    """Письма из бэкапа, которых нет на сервере почты: загрузка .eml на
    странице «Разбор писем» — тот же разбор, без ограничения давности."""
    import io
    from tests.test_mail_rules import _make_chairman, login
    _setup(db)
    _make_chairman(db)
    db.commit()
    monkeypatch.setattr(mail_invoices, "pdf_text", lambda data: TEXTS[data.split(b" ", 1)[1].decode()])
    login(client, "chair1", "pass1234")
    old = _beget_email("upd-23006090", "upd-23006090-P", date="Wed, 02 Sep 2025 14:28:05 +0300")
    ajax = {"X-Requested-With": "XMLHttpRequest"}

    def upload(*files):
        resp = client.post("/mailbox/import-rules/upload", headers=ajax, content_type="multipart/form-data",
                           data={"eml": [(io.BytesIO(raw), name) for name, raw in files]})
        assert resp.status_code == 200
        return resp.get_json()["html"]

    html = upload(("a.eml", old), ("b.eml", b"Subject: hi\r\nFrom: x@example.com\r\n\r\nhello"))
    assert "247.00 ₽" in html and "b.eml: не письмо со счётом" in html
    assert db.query(Expense).filter_by(kind=ExpenseKind.CHARGE).one().amount == Decimal("247.00")
    assert "a.eml: уже разобрано раньше" in upload(("a.eml", old))
