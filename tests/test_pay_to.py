"""
Приём платежей без расчётного счёта (Cooperative.payment_method, app/pay_to.py):
вместо ПД-4 — «Кому платить», телефон и банк для СБП вписывает сам получатель,
у кооператива без юрлица нигде нет пустых «ИНН».
"""
from decimal import Decimal

import pytest

from app import documents, pay_to
from app.models import Charge, Cooperative, GarageSupervisor, PD4Document, PersonalAccount, Phone, RoleEnum

from tests.conftest import login, make_garage, make_ownership, make_person, make_user


@pytest.fixture
def coop(db):
    row = Cooperative(full_name="Гаражный кооператив", inn="", kpp="", ogrn="", payment_method="cash_sbp")
    db.add(row)
    chairman = make_person(db, full_name="Главный Пётр Ильич")
    chairman.is_chairman = True
    senior = make_person(db, full_name="Старший Иван Петрович")
    owner = make_person(db, full_name="Владелец Олег Львович")
    first, second = make_garage(db, number="501"), make_garage(db, number="502")
    make_ownership(db, first, owner)
    make_ownership(db, second, senior)
    db.add(Phone(person_id=senior.id, number="89001112233"))
    for garage in (first, second):
        db.add(GarageSupervisor(person_id=senior.id, garage_id=garage.id))
        db.add(PersonalAccount(garage_id=garage.id, account_number=f"{garage.number}01"))
        db.add(Charge(garage_id=garage.id, year=2026, amount=Decimal("500.00")))
    make_user(db, "owner1", "pass12345", role=RoleEnum.MEMBER, person=owner)
    make_user(db, "senior1", "pass12345", role=RoleEnum.BOARD, person=senior)
    make_user(db, "chair1", "pass12345", role=RoleEnum.CHAIRMAN, person=chairman)
    db.commit()
    row.senior, row.first, row.chairman = senior, first, chairman
    return row


def _page(client, url="/pd4/print"):
    resp = client.get(url)
    assert resp.status_code == 200
    return resp.get_data(as_text=True)


def test_owner_sees_whom_to_pay(db, client, coop):
    login(client, "owner1", "pass12345")
    html = _page(client)
    assert "Старший Иван Петрович" in html and "+7 900 111-22-33" in html and "500,00" in html
    assert "Главный Пётр Ильич" not in html
    assert "переводом по СБП" not in html  # получатель не вписал телефон и банк
    assert "ИЗВЕЩЕНИЕ" not in html
    assert db.query(PD4Document).count() == 0
    assert "Старший Иван Петрович" in _page(client, f"/pd4/print?garage_id={coop.first.id}")
    assert client.get("/pd4/print/pdf").status_code == 302


def test_senior_pays_chairman(client, coop):
    login(client, "senior1", "pass12345")
    assert "Главный Пётр Ильич" in _page(client)


def test_chairman_own_garage(db, client, coop):
    make_ownership(db, make_garage(db, number="503"), coop.chairman)
    db.commit()
    login(client, "chair1", "pass12345")
    assert "Платежи принимаете вы сами" in _page(client)


def test_recipient_sets_sbp_himself(db, client, coop):
    login(client, "senior1", "pass12345")
    assert "sbp_phone" in _page(client, "/cabinet/profile")
    client.post("/cabinet/profile/sbp", data={"sbp_phone": "89005554433"})
    db.expire_all()
    assert coop.senior.sbp_phone is None  # без банка — не сохраняется
    client.post("/cabinet/profile/sbp", data={"sbp_phone": "89005554433", "sbp_bank": "Т-Банк"})
    client.get("/auth/logout")
    login(client, "owner1", "pass12345")
    html = _page(client)
    assert "+7 900 555-44-33" in html and "Т-Банк" in html
    assert 'data-copy="500"' in html and 'data-copy="Гараж 501, Электроэнергия"' in html
    assert "sbp_phone" not in _page(client, "/cabinet/profile")
    assert client.post("/cabinet/profile/sbp", data={"sbp_phone": "1"}).status_code == 403

    db.query(Cooperative).update({"payment_method": "cash"})
    db.commit()
    assert "Т-Банк" not in _page(client)


def test_guest_does_not_see_recipients(client, coop):
    assert client.get("/pd4/print").status_code == 302
    html = _page(client, "/cooperative/")
    assert "111-22-33" not in html and "Старший Иван Петрович" not in html


def test_settings_form(db, client, coop):
    login(client, "chair1", "pass12345")
    assert "Как принимаются платежи" in _page(client, "/cooperative/edit")
    data = {"full_name": "Гаражный кооператив", "inn": "", "kpp": "", "ogrn": ""}
    client.post("/cooperative/edit", data={**data, "payment_method": "bank"})
    assert pay_to.payment_method() == "bank"
    client.post("/cooperative/edit", data={**data, "payment_method": "что-то"})
    assert pay_to.payment_method() == "bank"
    assert "ИЗВЕЩЕНИЕ" in _page_as_owner(client)


def _page_as_owner(client):
    client.get("/auth/logout")
    login(client, "owner1", "pass12345")
    return _page(client)


@pytest.mark.parametrize("body, expected", [
    ("{{кооператив}} (ИНН {{ИНН}}, КПП {{КПП}}, ОГРН {{ОГРН}}) в лице", "Гаражный кооператив в лице"),
    ("{{кооператив}} (ИНН {{ИНН}}, ОГРН {{ОГРН}}, адрес: г. Рыбинск)", "Гаражный кооператив (адрес: г. Рыбинск)"),
    ("{{кооператив}}<br>ИНН {{ИНН}}, КПП {{КПП}}<br>ОГРН {{ОГРН}}<br>Адрес", "Гаражный кооператив<br>Адрес"),
    ("получатель {{кооператив}}, ИНН {{ИНН}}, КПП {{КПП}}, р/с", "получатель Гаражный кооператив, р/с"),
    ("<tr><td>ИНН / КПП</td><td>{{ИНН}} / {{КПП}}</td></tr><tr><td>ОГРН</td><td>{{ОГРН}}</td></tr>", ""),
])
def test_blank_forms_without_legal_ids(db, coop, body, expected):
    import datetime as dt
    ctx = documents.Context(dt.date(2026, 12, 22))
    assert documents.fill(body, ctx) == expected
    coop.inn, coop.kpp, coop.ogrn = "7600000000", "760000000", "1027600000000"
    db.commit()
    assert "7600000000" in documents.fill(body, documents.Context(dt.date(2026, 12, 22)))


def test_policy_and_statement_without_inn(client, coop):
    login(client, "owner1", "pass12345")
    for url in ("/privacy", "/cooperative/"):
        assert "ИНН" not in _page(client, url)
