"""Правила разбора писем со счетами (app/mail_rules.py) и страница админа
«Почта → Разбор писем» (mailbox.import_rules)."""
from app import mail_client, mail_invoices, mail_rules
from app.models import Expense, MailImportRule
from tests.conftest import login
from tests.test_mail_invoices import _fake_pdf_text, _ozon, _ozon_email
from tests.test_mailbox import FakeImapConn, _make_board, _make_chairman, _make_settings


def test_defaults_without_rows(app, db):
    rules = mail_rules.rules()
    assert rules[mail_rules.TNS].sender_domain == "tns-e.ru"
    assert rules[mail_rules.TNS].counterparty_inn is None
    assert rules[mail_rules.OZON_INVOICE].counterparty_inn == mail_rules.OZON_INN


def test_matches_ignores_case_and_yo(app, db):
    rule = mail_rules.rules()[mail_rules.OZON_INVOICE]
    assert mail_rules.matches(rule, "mailer@sender.ozon.ru", "Счёт для  оплаты заказа № 0161382282-0011")
    assert not mail_rules.matches(rule, "x@ozon-bonus.example", "Счет для оплаты заказа № 0161382282-0011")


def test_imap_from_criterion():
    assert mail_invoices._imap_from(["a.ru"]) == 'FROM "a.ru"'
    assert mail_invoices._imap_from(["a.ru", "b.ru", "c.ru"]) == 'OR FROM "a.ru" OR FROM "b.ru" FROM "c.ru"'


def _run(db, monkeypatch, messages):
    _make_settings(db)
    db.commit()
    monkeypatch.setattr(mail_client, "_connect_imap", lambda settings: FakeImapConn(messages))
    _fake_pdf_text(monkeypatch)
    return mail_invoices.import_mail_invoices()


def test_disabled_rule_skips_letters(app, db, monkeypatch):
    cp = _ozon(db)
    db.add(MailImportRule(source=mail_rules.OZON_INVOICE, enabled=False))
    assert "новых нет" in _run(db, monkeypatch, {1: _ozon_email("0011")})
    assert db.query(Expense).filter_by(counterparty_id=cp.id).count() == 0


def test_changed_domain_and_subject(app, db, monkeypatch):
    cp = _ozon(db)
    db.add(MailImportRule(source=mail_rules.OZON_INVOICE, enabled=True, sender_domain="newozon.example",
                          subject_contains="Счет для оплаты заказа"))
    log = _run(db, monkeypatch, {1: _ozon_email("0011", sender="bills@newozon.example"),
                                 2: _ozon_email("0012")})
    assert "0161382282-0011" in log and "0161382282-0012" not in log
    assert db.query(Expense).filter_by(counterparty_id=cp.id).count() == 1


def test_page_admin_only_and_ajax_save(app, db, client):
    _make_board(db)
    login(client, "board1", "pass1234")
    assert client.get("/mailbox/import-rules").status_code == 302
    client.get("/auth/logout")

    _make_chairman(db)
    login(client, "chair1", "pass1234")
    page = client.get("/mailbox/import-rules")
    assert page.status_code == 200 and "tns-e.ru" in page.get_data(as_text=True)

    ajax = {"X-Requested-With": "XMLHttpRequest"}
    bad = client.post("/mailbox/import-rules/tns", data={"enabled": "1", "counterparty_inn": "123"}, headers=ajax)
    assert bad.status_code == 400

    resp = client.post("/mailbox/import-rules/tns", headers=ajax,
                       data={"sender_domain": "@Yar.TNS-E.ru", "subject_contains": " Комплект  документов ",
                             "counterparty_inn": "7606052264"})
    assert resp.status_code == 200 and resp.get_json()["ok"]
    rule = mail_rules.rules()[mail_rules.TNS]
    assert not rule.enabled
    assert (rule.sender_domain, rule.subject_contains, rule.counterparty_inn) == (
        "yar.tns-e.ru", "Комплект документов", "7606052264")
    assert 'id="rule-tns"' in resp.get_json()["html"]
