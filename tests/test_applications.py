"""
Заявления членов кооператива в правление: подача на бланке (только
собственник и только по своему гаражу), санитизация HTML редактора,
реквизиты заявителя на момент подачи, отметка «ознакомлен», ответ/отклонение
правлением с уведомлением заявителя, видимость на карточках гаража/человека.
"""
import datetime as dt

from app import notifications
from app.applications import sanitize_html
from app.models import (
    Application, ApplicationKind, ApplicationRead, ApplicationStatus, AuditLog, Phone, RoleEnum,
)

from tests.conftest import make_person, make_garage, make_ownership, make_user, login
import pytest

# Текст документов сверяется с обычными пробелами (см. conftest.plain_pages).
pytestmark = pytest.mark.usefixtures("plain_pages")


def _owner(db, username="owner", number="42"):
    person = make_person(
        db, full_name="Петров Пётр Петрович", residence_address="г. Город, ул. Улица, 1",
        passport_series="1234", passport_number="567890", passport_issue_date=dt.date(2015, 5, 6),
    )
    db.add(Phone(person_id=person.id, number="+79001234567"))
    garage = make_garage(db, number=number)
    make_ownership(db, garage, person)
    make_user(db, username, "pass1234", role=RoleEnum.MEMBER, person=person)
    db.commit()
    return person, garage


def _board(db, username="board1"):
    person = make_person(db, full_name="Сидоров Сидор Сидорович")
    make_user(db, username, "pass1234", role=RoleEnum.BOARD, person=person)
    db.commit()
    return person


def _submit(client, garage, body="<p>Прошу заменить счётчик.</p>", kind="other", title="о замене счётчика"):
    return client.post("/applications/new", data={
        "kind": kind, "garage_id": str(garage.id), "title": title, "body_html": body,
    })


def test_owner_submits_application_with_snapshot(db, client):
    person, garage = _owner(db)
    login(client, "owner", "pass1234")

    form = client.get(f"/applications/new?garage_id={garage.id}").get_data(as_text=True)
    assert 'contenteditable="true"' in form
    assert "Петрова Петра Петровича" in form  # «от кого» — в родительном падеже

    resp = _submit(client, garage)
    assert resp.status_code == 302

    application = db.query(Application).one()
    assert application.number == f"{dt.date.today().year}-1"
    assert application.kind == ApplicationKind.OTHER
    assert application.status == ApplicationStatus.SUBMITTED
    assert application.person_id == person.id and application.garage_id == garage.id
    assert application.garage_number == "42"
    assert application.applicant_address == "г. Город, ул. Улица, 1"
    assert "1234" in application.applicant_passport and "06.05.2015" in application.applicant_passport
    assert application.applicant_phone == "+7 900 123-45-67"
    assert db.query(AuditLog).filter_by(action="application.submit").count() == 1

    # Реквизиты — на момент подачи: правка профиля потом шапку не меняет.
    person.residence_address = "Новый адрес"
    db.commit()
    page = client.get(f"/applications/{application.id}").get_data(as_text=True)
    assert "г. Город, ул. Улица, 1" in page
    assert "Прошу заменить счётчик." in page


def test_numbers_increase_within_year(db, client):
    _person, garage = _owner(db)
    login(client, "owner", "pass1234")
    _submit(client, garage)
    _submit(client, garage)
    year = dt.date.today().year
    assert sorted(a.number for a in db.query(Application)) == [f"{year}-1", f"{year}-2"]


def test_non_owner_cannot_submit(db, client):
    person = make_person(db, full_name="Без Гаража")
    make_user(db, "noowner", "pass1234", person=person)
    other_garage = make_garage(db, number="7")
    db.commit()
    login(client, "noowner", "pass1234")

    assert client.get("/applications/new").status_code == 302
    _submit(client, other_garage)
    assert db.query(Application).count() == 0


def test_cannot_submit_for_someone_elses_garage(db, client):
    _owner(db)
    stranger_garage = make_garage(db, number="99")
    db.commit()
    login(client, "owner", "pass1234")

    resp = _submit(client, stranger_garage)
    assert resp.status_code == 200  # форма с ошибкой
    assert db.query(Application).count() == 0


def test_empty_body_rejected(db, client):
    _person, garage = _owner(db)
    login(client, "owner", "pass1234")
    resp = _submit(client, garage, body="<p>&nbsp;</p><p><br></p>")
    assert resp.status_code == 200
    assert db.query(Application).count() == 0


def test_sanitize_keeps_formatting_and_strips_dangerous():
    html = sanitize_html(
        '<p style="text-align: center; position: fixed">Текст</p>'
        '<span style="font-family: Arial; font-size: 16pt; background-image: url(x)">шрифт</span>'
        '<script>alert(1)</script><img src=x onerror=alert(1)><a href="javascript:x">ссылка</a>'
        '<font face="Arial">старый тег</font>'
    )
    assert "text-align: center" in html and "position" not in html
    assert "font-family: Arial" in html and "font-size: 16pt" in html and "background-image" not in html
    assert "<script" not in html and "<img" not in html and "<a" not in html and "<font" not in html
    assert "старый тег" in html and "ссылка" in html


def test_board_read_mark_and_visibility(db, client):
    _person, garage = _owner(db)
    board = _board(db)
    neighbour = make_person(db, full_name="Сосед Совладелец")
    make_ownership(db, garage, neighbour, share="0.5")
    make_user(db, "neighbour", "pass1234", person=neighbour)
    db.commit()

    login(client, "owner", "pass1234")
    _submit(client, garage)
    application = db.query(Application).one()
    client.get("/auth/logout")

    # Совладелец гаража чужое заявление не видит — ни по ссылке, ни на карточке гаража.
    login(client, "neighbour", "pass1234")
    assert client.get(f"/applications/{application.id}").status_code == 403
    assert f"/applications/{application.id}" not in client.get(f"/garages/{garage.id}").get_data(as_text=True)
    client.get("/auth/logout")

    login(client, "board1", "pass1234")
    page = client.get("/applications/").get_data(as_text=True)
    assert "новое" in page
    client.get(f"/applications/{application.id}")
    client.get(f"/applications/{application.id}")
    assert db.query(ApplicationRead).filter_by(application_id=application.id, person_id=board.id).count() == 1
    assert f"/applications/{application.id}" in client.get(f"/garages/{garage.id}").get_data(as_text=True)
    assert f"/applications/{application.id}" in client.get(f"/persons/{application.person_id}").get_data(as_text=True)


def test_board_answer_notifies_applicant(db, client, monkeypatch):
    person, garage = _owner(db)
    board = _board(db)
    login(client, "owner", "pass1234")
    _submit(client, garage)
    application = db.query(Application).one()
    client.get("/auth/logout")

    sent = []
    monkeypatch.setattr(notifications, "notify", lambda user, event, subject, body, **kw: sent.append((user.person_id, event, subject)))

    login(client, "board1", "pass1234")
    resp = client.post(f"/applications/{application.id}/decide", data={"decision": "answer", "response_html": "<p><br></p>"})
    assert resp.status_code == 302
    db.refresh(application)
    assert application.status == ApplicationStatus.SUBMITTED  # пустой ответ не принят

    client.post(f"/applications/{application.id}/decide", data={
        "decision": "answer", "response_html": "<p>Счётчик заменим в субботу.</p><script>x</script>",
    })
    db.refresh(application)
    assert application.status == ApplicationStatus.ANSWERED
    assert application.decided_by_person_id == board.id
    assert "<script" not in application.response_html
    assert (person.id, "my_requests", f"Ответ правления на заявление № {application.number}") in sent

    # Повторное решение не перезаписывает первое.
    client.post(f"/applications/{application.id}/decide", data={"decision": "reject"})
    db.refresh(application)
    assert application.status == ApplicationStatus.ANSWERED

    client.get("/auth/logout")
    login(client, "owner", "pass1234")
    page = client.get(f"/applications/{application.id}").get_data(as_text=True)
    assert "Счётчик заменим в субботу." in page
    assert '<p class="print-title">ОТВЕТ</p>' in page and '<p class="print-subtitle">на заявление</p>' in page


def test_board_reject_without_reason(db, client):
    _person, garage = _owner(db)
    _board(db)
    login(client, "owner", "pass1234")
    _submit(client, garage)
    application = db.query(Application).one()
    client.get("/auth/logout")

    login(client, "board1", "pass1234")
    client.post(f"/applications/{application.id}/decide", data={"decision": "reject", "response_html": ""})
    db.refresh(application)
    assert application.status == ApplicationStatus.REJECTED
    assert application.response_html is None
    assert "Правление рассмотрело Ваше заявление и отклонило его." in client.get(
        f"/applications/{application.id}").get_data(as_text=True)


def test_member_cannot_decide(db, client):
    _person, garage = _owner(db)
    login(client, "owner", "pass1234")
    _submit(client, garage)
    application = db.query(Application).one()
    client.post(f"/applications/{application.id}/decide", data={"decision": "answer", "response_html": "<p>Сам себе</p>"})
    db.refresh(application)
    assert application.status == ApplicationStatus.SUBMITTED


def test_pdf(db, client):
    _person, garage = _owner(db)
    login(client, "owner", "pass1234")
    _submit(client, garage)
    application = db.query(Application).one()
    resp = client.get(f"/applications/{application.id}/pdf")
    assert resp.status_code == 200
    assert resp.data[:4] == b"%PDF"


# ---------------------------------------------------------------------------
# Смена собственника по заявлению
# ---------------------------------------------------------------------------

import io

from app.models import (
    FeeType, GarageDocumentPhoto, GarageOwnership, GarageOwnershipEvent, MemberAccount, Charge, Person,
)
from app.accounting import balance


NEW_OWNER_FORM = {
    "no_full_name": "Новиков Николай Николаевич", "no_birth_date": "1980-02-03",
    "no_passport_series": "4321", "no_passport_number": "123456", "no_passport_issue_date": "2010-01-01",
    "no_registration_address": "г. Город, ул. Новая, 5", "no_phone": "+79007654321",
    "no_basis": "договор купли-продажи от 01.10.2026",
}


def _submit_ownership_change(client, garage, extra=None, files=None):
    data = {
        "kind": "ownership_change", "garage_id": str(garage.id), "title": "о смене собственника гаража",
        "body_html": "<p>Прошу сменить собственника.</p>", **NEW_OWNER_FORM, **(extra or {}),
    }
    if files:
        data["attachments"] = files
    return client.post("/applications/new", data=data, content_type="multipart/form-data")


def _fee_type_with_debt(db, person, garage, amount="500"):
    fee_type = FeeType(code="membership", name="Членский взнос", type_code="1")
    db.add(fee_type)
    db.flush()
    account = MemberAccount(person_id=person.id, garage_id=garage.id, fee_type_id=fee_type.id, account_number="10420")
    db.add(account)
    db.flush()
    db.add(Charge(account_id=account.id, year=2026, amount=amount))
    db.commit()
    return fee_type, account


def test_ownership_change_requires_new_owner_name(db, client):
    _person, garage = _owner(db)
    login(client, "owner", "pass1234")
    resp = _submit_ownership_change(client, garage, extra={"no_full_name": ""})
    assert resp.status_code == 200
    assert db.query(Application).count() == 0

    resp = _submit_ownership_change(client, garage, extra={"no_passport_series": "12ab"})
    assert resp.status_code == 200
    assert db.query(Application).count() == 0


def test_ownership_change_stores_new_owner_and_attachments(db, client):
    _person, garage = _owner(db)
    login(client, "owner", "pass1234")
    resp = _submit_ownership_change(client, garage, files=[(io.BytesIO(b"%PDF-1.4 test"), "договор.pdf")])
    assert resp.status_code == 302

    application = db.query(Application).one()
    assert application.new_owner_dict["full_name"] == "Новиков Николай Николаевич"
    assert [a.original_filename for a in application.attachments] == ["договор.pdf"]
    page = client.get(f"/applications/{application.id}").get_data(as_text=True)
    assert "Сведения о новом собственнике" in page and "03.02.1980" in page
    file_resp = client.get(f"/applications/attachments/{application.attachments[0].id}")
    assert file_resp.data == b"%PDF-1.4 test"


def test_board_transfers_sole_owner_to_new_person(db, client):
    person, garage = _owner(db)
    _board(db)
    _fee_type, old_account = _fee_type_with_debt(db, person, garage)
    login(client, "owner", "pass1234")
    _submit_ownership_change(client, garage, files=[(io.BytesIO(b"scan"), "договор.pdf")])
    application = db.query(Application).one()
    client.get("/auth/logout")

    login(client, "board1", "pass1234")
    page = client.get(f"/applications/{application.id}").get_data(as_text=True)
    assert "Провести смену собственника" in page
    form = {**NEW_OWNER_FORM, "target": "new", "carry_balance": "1", "comment": "По заявлению"}
    resp = client.post(f"/applications/{application.id}/transfer", data=form)
    assert resp.status_code == 302

    db.expire_all()
    new_person = db.query(Person).filter_by(full_name="Новиков Николай Николаевич").one()
    assert new_person.passport_number == "123456" and new_person.birth_date == dt.date(1980, 2, 3)
    assert [p.number for p in new_person.phones] == ["+7 900 765-43-21"]
    owners = db.query(GarageOwnership).filter_by(garage_id=garage.id).all()
    assert [(o.person_id, o.share) for o in owners] == [(new_person.id, 1)]

    # Долг перешёл на счёт нового собственника с тем же номером, старый — в архиве.
    db.refresh(old_account)
    assert old_account.is_archived and balance(old_account) == 0
    new_account = db.query(MemberAccount).filter_by(person_id=new_person.id, garage_id=garage.id).one()
    assert new_account.account_number == "10420" and balance(new_account) == -500

    application = db.get(Application, application.id)
    assert application.new_owner_person_id == new_person.id and application.transferred_at
    assert application.status == ApplicationStatus.SUBMITTED  # ответ — отдельным шагом
    assert db.query(GarageDocumentPhoto).filter_by(garage_id=garage.id, original_filename="договор.pdf").count() == 1
    assert db.query(GarageOwnershipEvent).filter_by(garage_id=garage.id).count() == 2

    page = client.get(f"/applications/{application.id}").get_data(as_text=True)
    assert "Провести смену собственника" not in page
    assert "Смена собственника гаража № 42" in page  # заготовка ответа

    resp = client.post(f"/applications/{application.id}/transfer", data=form)
    assert db.query(GarageOwnership).filter_by(garage_id=garage.id).count() == 1


def test_transfer_share_to_existing_person_without_carrying_debt(db, client):
    person, garage = _owner(db)
    _board(db)
    co_owner = make_person(db, full_name="Совладелец Второй")
    db.query(GarageOwnership).filter_by(person_id=person.id).one().share = "0.5"
    make_ownership(db, garage, co_owner, share="0.5")
    existing = make_person(db, full_name="новиков николай николаевич", email="old@example.com")
    _fee_type, old_account = _fee_type_with_debt(db, person, garage)
    login(client, "owner", "pass1234")
    _submit_ownership_change(client, garage)
    application = db.query(Application).one()
    client.get("/auth/logout")

    login(client, "board1", "pass1234")
    page = client.get(f"/applications/{application.id}").get_data(as_text=True)
    assert f'value="{existing.id}"' in page  # найден по ФИО без учёта регистра
    client.post(f"/applications/{application.id}/transfer", data={
        **NEW_OWNER_FORM, "no_email": "new@example.com", "target": str(existing.id), "comment": "",
    })

    db.expire_all()
    shares = {o.person_id: o.share for o in db.query(GarageOwnership).filter_by(garage_id=garage.id)}
    assert shares == {co_owner.id: dt_dec("0.5"), existing.id: dt_dec("0.5")}
    existing = db.get(Person, existing.id)
    assert existing.email == "old@example.com"  # заполненное не перезаписывается
    assert existing.passport_series == "4321"   # пустое дополнено
    old_account = db.get(MemberAccount, old_account.id)
    assert not old_account.is_archived and balance(old_account) == -500  # долг остался за прежним
    new_account = db.query(MemberAccount).filter_by(person_id=existing.id, garage_id=garage.id).one()
    assert new_account.account_number != "10420" and balance(new_account) == 0


def test_transfer_forbidden_for_member_and_other_kinds(db, client):
    _person, garage = _owner(db)
    _board(db)
    login(client, "owner", "pass1234")
    _submit_ownership_change(client, garage)
    application = db.query(Application).one()
    client.post(f"/applications/{application.id}/transfer", data={**NEW_OWNER_FORM, "target": "new"})
    assert db.query(GarageOwnership).filter_by(garage_id=garage.id).one().person_id == application.person_id

    _submit(client, garage)
    other = db.query(Application).filter_by(kind=ApplicationKind.OTHER).one()
    client.get("/auth/logout")
    login(client, "board1", "pass1234")
    client.post(f"/applications/{other.id}/transfer", data={**NEW_OWNER_FORM, "target": "new"})
    assert db.query(GarageOwnership).filter_by(garage_id=garage.id).one().person_id == application.person_id


def dt_dec(value):
    from decimal import Decimal
    return Decimal(value)


# ---------------------------------------------------------------------------
# Бумажное заявление, заведённое правлением
# ---------------------------------------------------------------------------

def _register(client, person, garage, scan=True, **extra):
    data = {
        "owner": f"{person.id}:{garage.id}", "kind": "ownership_change", "paper_date": "2026-10-15",
        "title": "о смене собственника гаража", **extra,
    }
    if scan:
        data["scan"] = [(io.BytesIO(b"%PDF-1.4 signed"), "заявление.pdf")]
    return client.post("/applications/register", data=data, content_type="multipart/form-data")


def test_board_registers_paper_application(db, client):
    person, garage = _owner(db)
    board = _board(db)
    login(client, "board1", "pass1234")

    form = client.get(f"/applications/register?garage_id={garage.id}").get_data(as_text=True)
    assert f'value="{person.id}:{garage.id}" selected' in form

    resp = _register(client, person, garage, attachments=[(io.BytesIO(b"contract"), "договор.pdf")])
    assert resp.status_code == 302
    application = db.query(Application).one()
    assert application.is_paper and application.body_html == ""
    assert application.number == "2026-1" and application.created_at.date() == dt.date(2026, 10, 15)
    assert application.applicant_address == "г. Город, ул. Улица, 1"
    assert [(a.original_filename, a.is_scan) for a in application.attachments] == [("заявление.pdf", True), ("договор.pdf", False)]
    assert db.query(ApplicationRead).filter_by(application_id=application.id, person_id=board.id).count() == 1
    assert db.query(AuditLog).filter_by(action="application.register").count() == 1

    page = client.get(f"/applications/{application.id}").get_data(as_text=True)
    assert "Подано на бумаге" in page and "<iframe" in page
    assert "Провести смену собственника" in page  # дальше — как обычное заявление
    scan_id = application.scans[0].id
    inline = client.get(f"/applications/attachments/{scan_id}?inline=1")
    assert inline.data == b"%PDF-1.4 signed" and "inline" in inline.headers["Content-Disposition"]

    # Заявитель видит своё бумажное заявление.
    client.get("/auth/logout")
    login(client, "owner", "pass1234")
    assert client.get(f"/applications/{application.id}").status_code == 200
    assert client.get(f"/applications/attachments/{scan_id}").status_code == 200


def test_paper_application_requires_scan_and_valid_owner(db, client):
    person, garage = _owner(db)
    _board(db)
    stranger = make_person(db, full_name="Не Собственник")
    db.commit()
    login(client, "board1", "pass1234")

    assert _register(client, person, garage, scan=False).status_code == 200
    assert _register(client, stranger, garage).status_code == 200
    assert _register(client, person, garage, paper_date="2999-01-01").status_code == 200
    assert db.query(Application).count() == 0


def test_member_cannot_register_paper_application(db, client):
    person, garage = _owner(db)
    login(client, "owner", "pass1234")
    resp = _register(client, person, garage)
    assert resp.status_code in (302, 403)
    assert db.query(Application).count() == 0


def test_paper_transfer_copies_scan_to_garage_documents(db, client):
    person, garage = _owner(db)
    _board(db)
    login(client, "board1", "pass1234")
    _register(client, person, garage)
    application = db.query(Application).one()
    client.post(f"/applications/{application.id}/transfer", data={**NEW_OWNER_FORM, "target": "new", "carry_balance": "1"})
    assert db.query(GarageDocumentPhoto).filter_by(garage_id=garage.id, original_filename="заявление.pdf").count() == 1
    client.post(f"/applications/{application.id}/decide", data={"decision": "answer", "response_html": "<p>Готово.</p>"})
    resp = client.get(f"/applications/{application.id}/pdf")
    assert resp.data[:4] == b"%PDF"


def test_member_submits_application_from_template(db, client):
    from app import documents
    from app.models import DocumentTemplate
    person, garage = _owner(db)
    _board(db)
    login(client, "board1", "pass1234")
    client.post("/documents/templates/defaults")
    complaint = db.query(DocumentTemplate).filter_by(name="Жалоба").one()
    join = db.query(DocumentTemplate).filter_by(name="Заявление о вступлении в кооператив").one()
    client.get("/auth/logout")

    login(client, "owner", "pass1234")
    form = client.get(f"/applications/new?garage_id={garage.id}&kind=template-{complaint.id}").get_data(as_text=True)
    assert "Бланки кооператива" in form and f'value="template-{complaint.id}" selected' in form
    assert f'value="template-{join.id}"' not in form  # вступление — не для членов
    assert "ЖАЛОБА" in form and "Прошу рассмотреть жалобу" in form

    # Не для членов — вид не принимается.
    assert _submit(client, garage, kind=f"template-{join.id}", title="").status_code == 200
    assert db.query(Application).count() == 0

    resp = _submit(client, garage, kind=f"template-{complaint.id}", title="на шум",
                   body="<p>Прошу рассмотреть жалобу на шум.</p>")
    assert resp.status_code == 302
    application = db.query(Application).one()
    assert application.kind == ApplicationKind.OTHER and application.template_id == complaint.id
    assert application.heading == "Жалоба"
    page = client.get(f"/applications/{application.id}").get_data(as_text=True)
    assert "Жалоба на шум" in page and "ЖАЛОБА" in page
    client.get("/auth/logout")

    login(client, "board1", "pass1234")
    client.post(f"/applications/{application.id}/decide", data={"decision": "answer", "response_html": "<p>Ответ.</p>"})
    page = client.get(f"/applications/{application.id}").get_data(as_text=True)
    assert '<p class="print-subtitle">на жалобу</p>' in page
    assert documents.member_templates()  # шаблоны на месте


def test_power_application_gets_contract(db, client, monkeypatch):
    from app.models import DocumentTemplate, IssuedDocument
    sent = []
    monkeypatch.setattr(notifications, "notify", lambda user, event, subject, body, **kw: sent.append((user.person_id, subject)))
    person, garage = _owner(db)
    _board(db)
    login(client, "board1", "pass1234")
    client.post("/documents/templates/defaults")
    power = db.query(DocumentTemplate).filter_by(name="Заявление на подключение к электрической сети").one()
    assert power.code == "power_application"
    client.get("/auth/logout")

    login(client, "owner", "pass1234")
    assert _submit(client, garage, kind=f"template-{power.id}", title="",
                   body="<p>Прошу подключить гараж.</p>").status_code == 302
    application = db.query(Application).one()
    page = client.get(f"/applications/{application.id}").get_data(as_text=True)
    assert "Договор о подключении к электросети" in page and "оформляет правление" in page
    assert "/documents/new?application_id=" not in page
    client.get("/auth/logout")

    # Договор оформляет любой член правления — по заявлению, с заявителем и гаражом.
    login(client, "board1", "pass1234")
    page = client.get(f"/applications/{application.id}").get_data(as_text=True)
    assert f"/documents/new?application_id={application.id}" in page and "Оформить договор" in page
    page = client.get(f"/documents/new?application_id={application.id}").get_data(as_text=True)
    assert "Договор по заявлению на подключение" in page and "ДОГОВОР о подключении гаража" in page
    assert "член Кооператива Петров Пётр Петрович, собственник гаража (бокса) № 42" in page
    client.post("/documents/new", data={
        "application_id": str(application.id), "issued_at": "2026-11-16",
        "title": "ДОГОВОР", "body_html": "<p>Договор.</p>",
    })
    db.refresh(application)
    contract = db.query(IssuedDocument).one()
    assert contract.template.code == "power_contract" and contract.person_id == person.id
    assert application.status == ApplicationStatus.ANSWERED and application.document_id == contract.id
    assert "подпишите его у председателя" in application.response_html
    assert (person.id, "Договор о подключении гаража № 42 готов") in sent
    page = client.get(f"/applications/{application.id}").get_data(as_text=True)
    assert f"/documents/{contract.id}" in page

    # Удалили договор — заявление снова ждёт решения.
    client.post(f"/documents/{contract.id}/delete")
    db.refresh(application)
    assert application.status == ApplicationStatus.SUBMITTED and application.document_id is None

    # По обычному заявлению документ не оформляется.
    other = Application(number="2026-99", kind=ApplicationKind.OTHER, title="", body_html="<p>x</p>",
                        person_id=person.id, garage_id=garage.id, applicant_name=person.full_name)
    db.add(other)
    db.commit()
    assert client.get(f"/documents/new?application_id={other.id}").status_code == 302


def test_applicant_header_phones_one_per_line(db, client):
    person, garage = _owner(db)
    db.add(Phone(person_id=person.id, number="+79007654321"))
    db.commit()
    login(client, "owner", "pass1234")
    form = client.get("/applications/new").get_data(as_text=True)
    assert "+7 900 123-45-67<br>+7 900 765-43-21" in form
