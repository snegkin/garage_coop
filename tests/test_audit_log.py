"""
Тесты на журнал аудита: денежные/ролевые операции создают запись с верным
actor'ом, журнал виден правлению и недоступен рядовому члену.

Также покрыты недавние правки удобства чтения журнала (app/audit.py:
format_amount/format_date/entity_url, governance/audit_log.html): ФИО в
текстах записей сокращены до "Фамилия И.О." (person.short_name — та же
логика, что уже применялась в комментариях зачёта между счетами, см.
finance.transfer_member_account_funds), суммы и даты — в фиксированном
русском формате независимо от локали действующего лица/смотрящего, и
ссылка "↗" на карточку сущности (человек/контрагент/счёт) там, где она есть.
"""
import datetime as dt
import re
from decimal import Decimal

from app import audit
from app.models import RoleEnum, AuditLog, FeeType, MemberAccount, Phone

from tests.conftest import make_person, make_garage, make_ownership, make_user, login


def _csrf(html: str) -> str:
    m = re.search(r'name="csrf-token" content="([^"]+)"', html)
    return m.group(1) if m else ""


def test_member_charge_creates_audit_entry(app, db, client):
    person = make_person(db)
    garage = make_garage(db)
    make_ownership(db, garage, person)
    fee_type = FeeType(code="10", name="Членский взнос")
    db.add(fee_type)
    db.flush()
    account = MemberAccount(person_id=person.id, garage_id=garage.id, fee_type_id=fee_type.id, account_number="10001")
    db.add(account)
    board_person = make_person(db, full_name="Board")
    make_user(db, "boarduser", "pass1234", role=RoleEnum.BOARD, person=board_person)
    db.commit()

    login(client, "boarduser", "pass1234")
    resp = client.post(
        f"/finance/member-accounts/{account.id}/charges/add",
        data={"year": "2026", "amount": "500.00"},
    )
    assert resp.status_code == 302

    entries = db.query(AuditLog).filter_by(action="charge.create").all()
    assert len(entries) == 1
    assert entries[0].actor_username == "boarduser"
    assert "500,00 ₽" in entries[0].summary  # audit.format_amount — всегда с запятой и ₽, вне зависимости от локали
    # дата заведения — для пени по начислению, заведённому после срока оплаты
    from app.models import Charge
    assert db.query(Charge).filter_by(account_id=account.id).one().created_on == dt.date.today()


def test_login_creates_audit_entry_with_correct_actor(app, db, client):
    board_person = make_person(db, full_name="Board")
    make_user(db, "boarduser", "pass1234", role=RoleEnum.BOARD, person=board_person)
    db.commit()

    login(client, "boarduser", "pass1234")

    entries = db.query(AuditLog).filter_by(action="auth.login").all()
    assert len(entries) == 1
    assert entries[0].actor_username == "boarduser"


def test_failed_login_creates_audit_entry(app, db, client):
    board_person = make_person(db, full_name="Board")
    make_user(db, "boarduser", "pass1234", role=RoleEnum.BOARD, person=board_person)
    db.commit()

    login(client, "boarduser", "wrong-password")

    entries = db.query(AuditLog).filter_by(action="auth.login_failed").all()
    assert len(entries) == 1
    assert "boarduser" in entries[0].summary
    assert entries[0].actor_user_id is None  # неудачный логин — актёр неизвестен


def test_failed_login_with_phone_as_username_shows_linked_account(app, db, client):
    """Человек перепутал вкладки входа и ввёл номер телефона в поле обычного
    логина (не воспользовался вкладкой «По телефону») — этот номер привязан
    к чьей-то карточке с учётной записью, поэтому в журнале рядом с номером
    в скобках должен появиться логин, к которому он привязан."""
    person = make_person(db, full_name="Телефонов Телефон Телефонович")
    db.add(Phone(person_id=person.id, number="+7 915 977-83-61"))
    make_user(db, "realuser", "pass1234", role=RoleEnum.MEMBER, person=person)
    db.commit()

    login(client, "+79159778361", "wrong-password")

    entries = db.query(AuditLog).filter_by(action="auth.login_failed").all()
    assert len(entries) == 1
    assert "+79159778361" in entries[0].summary
    assert "«realuser»" in entries[0].summary


def test_failed_login_with_unknown_phone_shows_no_extra_hint(app, db, client):
    """Номер телефона не найден ни у одного человека — журнал показывает
    только сам введённый логин, без пометки в скобках (гадать не о чем)."""
    login(client, "+79159778361", "wrong-password")

    entries = db.query(AuditLog).filter_by(action="auth.login_failed").all()
    assert len(entries) == 1
    assert entries[0].summary == "Неудачная попытка входа: логин «+79159778361»"


def test_failed_login_with_phone_person_without_account_shows_no_hint(app, db, client):
    """Номер найден, но у этого человека нет учётной записи — подсказывать
    в скобках нечего, журнал остаётся без пометки."""
    person = make_person(db, full_name="Безаккаунтов Без Аккаунтович")
    db.add(Phone(person_id=person.id, number="+7 915 977-83-61"))
    db.commit()

    login(client, "+79159778361", "wrong-password")

    entries = db.query(AuditLog).filter_by(action="auth.login_failed").all()
    assert len(entries) == 1
    assert entries[0].summary == "Неудачная попытка входа: логин «+79159778361»"


def test_role_change_creates_audit_entry(app, db, client):
    person = make_person(db, full_name="Future Board Member")
    user = make_user(db, "futureboard", "pass1234", role=RoleEnum.MEMBER, person=person)
    db.commit()

    from app.permissions import sync_user_role
    person.is_board_member = True
    sync_user_role(person)
    db.commit()

    entries = db.query(AuditLog).filter_by(action="role.change").all()
    assert len(entries) == 1
    assert "member" in entries[0].summary
    assert "board" in entries[0].summary


def test_audit_log_visible_to_board(app, db, client):
    board_person = make_person(db, full_name="Board")
    make_user(db, "boarduser", "pass1234", role=RoleEnum.BOARD, person=board_person)
    db.commit()

    login(client, "boarduser", "pass1234")
    resp = client.get("/governance/audit-log")
    assert resp.status_code == 200


def test_audit_log_hidden_from_member(app, db, client):
    person = make_person(db)
    garage = make_garage(db)
    make_ownership(db, garage, person)
    make_user(db, "member1", "pass1234", role=RoleEnum.MEMBER, person=person)
    db.commit()

    login(client, "member1", "pass1234")
    resp = client.get("/governance/audit-log")
    assert resp.status_code == 302


def test_password_reset_creates_audit_entry(app, db, client):
    person = make_person(db, full_name="Some Member")
    member_user = make_user(db, "targetuser", "oldpass123", role=RoleEnum.MEMBER, person=person)
    chairman_person = make_person(db, full_name="Chairman")
    make_user(db, "chairuser", "pass1234", role=RoleEnum.CHAIRMAN, person=chairman_person)
    db.commit()

    login(client, "chairuser", "pass1234")
    resp = client.post(f"/persons/{person.id}/account/reset-password", data={"password": "newpass456"})
    assert resp.status_code == 302

    entries = db.query(AuditLog).filter_by(action="account.password_reset").all()
    assert len(entries) == 1
    assert entries[0].actor_username == "chairuser"
    assert "targetuser" in entries[0].summary


def test_format_amount_is_locale_independent_comma_with_currency():
    assert audit.format_amount(Decimal("1234.5")) == "1234,50 ₽"
    assert audit.format_amount(1000) == "1000,00 ₽"


def test_format_date_is_always_russian_dd_mm_yyyy():
    assert audit.format_date(dt.date(2026, 3, 5)) == "05.03.2026"


def test_entity_url_known_types(app):
    with app.test_request_context():
        assert audit.entity_url("person", 7).endswith("/persons/7")
        assert audit.entity_url("counterparty", 3).endswith("/counterparties/3")
        assert audit.entity_url("member_account", 9).endswith("/finance/member-accounts/9")


def test_entity_url_unknown_type_or_missing_id_returns_none(app):
    with app.test_request_context():
        assert audit.entity_url("bank_account", 1) is None
        assert audit.entity_url("person", None) is None
        assert audit.entity_url(None, None) is None


def test_charge_summary_uses_short_name_not_full_name(app, db, client):
    person = make_person(db, full_name="Долгополов Иван Петрович")
    garage = make_garage(db, number="80")
    make_ownership(db, garage, person)
    fee_type = FeeType(code="short1", name="Членский взнос")
    db.add(fee_type)
    db.flush()
    account = MemberAccount(person_id=person.id, garage_id=garage.id, fee_type_id=fee_type.id, account_number="20001")
    db.add(account)
    board_person = make_person(db, full_name="Board Two")
    make_user(db, "boarduser2", "pass1234", role=RoleEnum.BOARD, person=board_person)
    db.commit()

    login(client, "boarduser2", "pass1234")
    client.post(f"/finance/member-accounts/{account.id}/charges/add", data={"year": "2026", "amount": "100.00"})

    entry = db.query(AuditLog).filter_by(action="charge.create").one()
    assert "Долгополов И.П." in entry.summary
    assert "Долгополов Иван Петрович" not in entry.summary


def test_audit_log_page_shows_entity_link_for_person(app, db, client):
    person = make_person(db, full_name="Ссылков Пётр Ссылкович")
    make_user(db, "chair2", "pass1234", role=RoleEnum.CHAIRMAN)
    db.commit()

    login(client, "chair2", "pass1234")
    reason = "тестовая причина"
    client.post(f"/persons/{person.id}/archive", data={"reason": reason})

    resp = client.get("/governance/audit-log")
    html = resp.get_data(as_text=True)
    assert f'href="/persons/{person.id}"' in html
    assert "Ссылков П.С." in html


# ---------------------------------------------------------------------------
# Схлопывание повторных правок одной сущности (audit._coalesce_target)
# ---------------------------------------------------------------------------

def _wiki_entries(db, page_id):
    return db.query(AuditLog).filter_by(entity_type="wiki", entity_id=page_id).order_by(AuditLog.id).all()


def _board_login(db, client, username="boarduser"):
    make_user(db, username, "pass1234", role=RoleEnum.BOARD, person=make_person(db, full_name=username))
    db.commit()
    login(client, username, "pass1234")


def test_repeated_edits_of_same_page_collapse_into_one_entry(app, db, client):
    from app.models import WikiPage
    page = WikiPage(title="Модульбанк", slug="modulbank", body="x")
    db.add(page)
    db.commit()
    _board_login(db, client)

    client.post(f"/wiki/{page.id}/edit", data={"title": "Модульбанк", "body": "1"})
    first = _wiki_entries(db, page.id)[0]
    first.created_at -= dt.timedelta(minutes=30)
    db.commit()
    old_time = first.created_at
    client.post(f"/wiki/{page.id}/edit", data={"title": "Модульбанк 2", "body": "2"})

    entries = _wiki_entries(db, page.id)
    assert len(entries) == 1
    assert entries[0].created_at > old_time  # время сдвинуто на последнюю правку
    assert "Модульбанк 2" in entries[0].summary


def test_edit_right_after_create_updates_create_entry(app, db, client):
    from app.models import WikiPage
    _board_login(db, client)
    client.post("/wiki/new", data={"title": "Модульбанк", "body": "1"})
    page = db.query(WikiPage).filter_by(title="Модульбанк").one()
    client.post(f"/wiki/{page.id}/edit", data={"title": "Модульбанк", "body": "2"})

    entries = _wiki_entries(db, page.id)
    assert [e.action for e in entries] == ["wiki.create"]


def test_edit_after_window_or_by_other_user_is_separate_entry(app, db, client):
    from app.models import WikiPage
    page = WikiPage(title="Стр", slug="str", body="x")
    db.add(page)
    db.commit()
    _board_login(db, client)
    client.post(f"/wiki/{page.id}/edit", data={"title": "Стр", "body": "1"})
    entry = _wiki_entries(db, page.id)[0]
    entry.created_at -= audit.COALESCE_WINDOW + dt.timedelta(minutes=1)
    db.commit()
    client.post(f"/wiki/{page.id}/edit", data={"title": "Стр", "body": "2"})
    assert len(_wiki_entries(db, page.id)) == 2

    client.get("/logout")
    _board_login(db, client, "otherboard")
    client.post(f"/wiki/{page.id}/edit", data={"title": "Стр", "body": "3"})
    assert len(_wiki_entries(db, page.id)) == 3


def test_non_edit_actions_never_collapse(app, db):
    user = make_user(db, "boarduser", "pass1234", role=RoleEnum.BOARD, person=make_person(db))
    db.commit()
    with app.test_request_context():
        audit.record("payment.create", "Платёж 1", entity_type="member_account", entity_id=1, actor=user)
        db.flush()
        audit.record("payment.create", "Платёж 2", entity_type="member_account", entity_id=1, actor=user)
        db.commit()
    assert db.query(AuditLog).filter_by(action="payment.create").count() == 2


def test_repeated_settings_saves_collapse(app, db):
    # «Настройки входа через Яндекс/VK обновлены» трижды за утро — одна строка
    user = make_user(db, "boarduser", "pass1234", role=RoleEnum.BOARD, person=make_person(db))
    other = make_user(db, "other", "pass1234", role=RoleEnum.BOARD, person=make_person(db, full_name="Другой"))
    db.commit()
    with app.test_request_context():
        audit.record("external_login.settings_save", "включены: —", actor=user)
        db.flush()
        audit.record("auth.login", "вход", entity_type="user", entity_id=user.id, actor=user)
        db.flush()
        audit.record("external_login.settings_save", "включены: Яндекс ID", actor=user)
        db.flush()
        audit.record("max.settings_save", "MAX", actor=user)  # другое действие — отдельно
        db.flush()
        audit.record("external_login.settings_save", "включены: Яндекс ID, VK ID", actor=other)
        db.commit()
    rows = db.query(AuditLog).filter_by(action="external_login.settings_save").order_by(AuditLog.id).all()
    assert [r.summary for r in rows] == ["включены: Яндекс ID", "включены: Яндекс ID, VK ID"]
    assert db.query(AuditLog).filter_by(action="max.settings_save").count() == 1
