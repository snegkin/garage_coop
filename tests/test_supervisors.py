"""
Старшие по гаражам (app/supervisors.py): председатель назначает, у старшего
списки гаражей и людей по умолчанию — только его, выбор охвата запоминается.
"""
import datetime as dt

from app.models import (
    Charge, Cooperative, FeeType, GarageSupervisor, MemberAccount, Payment, RoleEnum, User,
)
from app.models import GarageMapShape
from app.supervisors import format_spec

from tests.conftest import login, make_garage, make_ownership, make_person, make_user


def _garages(db, numbers):
    return [make_garage(db, number=n) for n in numbers]


def test_format_spec(db):
    garages = _garages(db, ["1", "2", "3", "5", "61а", "1н", "2н", "3н", "Б"])
    assert format_spec(garages) == "1-3, 5, 1н-3н, 61а, Б"
    assert format_spec([g for g in garages if g.number in ("1", "2")]) == "1, 2"


def _setup(db):
    g1, g2, g3 = _garages(db, ["1", "2", "3"])
    db.add(GarageMapShape(kind="garage", garage_id=g3.id, points="[[0,0],[10,0],[10,10],[0,10]]"))
    owner1, owner3 = make_person(db, "Иванов Иван"), make_person(db, "Петров Пётр")
    make_ownership(db, g1, owner1)
    make_ownership(db, g3, owner3)
    senior = make_person(db, "Старший Ряда")
    make_user(db, "senior", "pass12345", role=RoleEnum.BOARD, person=senior)
    chair = make_person(db, "Председатель")
    make_user(db, "chair", "pass12345", role=RoleEnum.CHAIRMAN, person=chair)
    db.commit()
    return senior, [g1, g2, g3]


def test_chairman_assigns_and_senior_sees_only_his(client, db):
    senior, garages = _setup(db)
    login(client, "chair", "pass12345")
    g1, g2 = garages[0], garages[1]
    page = client.get(f"/garages/supervisors/edit?person_id={senior.id}").get_data(as_text=True)
    assert "supSvg" in page
    # гараж 3 нарисован на схеме, 1 и 2 — нет: они галочками под схемой
    assert f'id="supG{g1.id}"' in page and f'id="supG{garages[2].id}"' not in page
    client.post(f"/garages/supervisors/edit?person_id={senior.id}", data={"garage_id": [g1.id, g2.id, 99999]})
    assert {s.garage_id for s in db.query(GarageSupervisor)} == {g1.id, g2.id}
    # у председателя своих гаражей нет — «Мои» не предлагаются, «Старшие» есть
    body = client.get("/persons/").get_data(as_text=True)
    assert "Мои гаражи" not in body and "Старшие (1)" in body
    client.get("/auth/logout")

    login(client, "senior", "pass12345")
    body = client.get("/garages/").get_data(as_text=True)
    assert "Мои гаражи (2)" in body
    assert 'data-sort-value="3"' not in body
    body = client.get("/persons/").get_data(as_text=True)
    assert "Иванов Иван" in body and "Петров Пётр" not in body
    # «Все» — запоминается
    body = client.get("/persons/?scope=all").get_data(as_text=True)
    assert "Петров Пётр" in body
    assert "Петров Пётр" in client.get("/persons/").get_data(as_text=True)
    assert db.query(User).filter_by(username="senior").one().persons_scope == "all"


def test_member_cannot_manage(client, db):
    senior, garages = _setup(db)
    login(client, "senior", "pass12345")
    assert client.get("/garages/supervisors/").status_code == 403
    client.post(f"/garages/supervisors/edit?person_id={senior.id}", data={"garage_id": [garages[0].id]})
    assert db.query(GarageSupervisor).count() == 0


def test_delete_supervisor(client, db):
    senior, garages = _setup(db)
    login(client, "chair", "pass12345")
    client.post(f"/garages/supervisors/edit?person_id={senior.id}", data={"garage_id": [garages[2].id]})
    assert "Старший Ряда" in client.get("/garages/supervisors/").get_data(as_text=True)
    client.post(f"/garages/supervisors/{senior.id}/delete")
    assert db.query(GarageSupervisor).count() == 0


def _account_with_charges(db, garage, person):
    fee = FeeType(code="member", name="Членский взнос")
    db.add(fee)
    db.flush()
    account = MemberAccount(person_id=person.id, garage_id=garage.id, fee_type_id=fee.id, account_number="20230")
    db.add(account)
    db.flush()
    # заведённое на сайте внесено раньше импорта тетради — всё равно выше
    site = Charge(account_id=account.id, year=2026, amount=700, comment="С сайта", created_on=dt.date(2026, 12, 18))
    db.add(site)
    db.flush()
    db.add(Charge(account_id=account.id, year=2026, amount=1000, comment="По тетради"))
    db.add(Payment(account_id=account.id, date=dt.date(2026, 12, 18), amount=1, comment="Первый платёж"))
    db.flush()
    db.add(Payment(account_id=account.id, date=dt.date(2026, 12, 18), amount=2, comment="Второй платёж"))
    db.commit()
    return account, site


def test_supervisor_full_access_setting(client, db):
    senior, garages = _setup(db)
    other = make_person(db, "Обычный Правленец")
    other_user = make_user(db, "board", "pass12345", role=RoleEnum.BOARD, person=other)
    coop = Cooperative(full_name="ГСК", inn="1", kpp="1", ogrn="1")
    db.add(coop)
    db.add(GarageSupervisor(person_id=senior.id, garage_id=garages[0].id))
    account, charge = _account_with_charges(db, garages[0], senior)
    url = f"/finance/member-accounts/{account.id}"
    delete = f"{url}/charges/{charge.id}/delete"

    # выключено — как раньше
    login(client, "senior", "pass12345")
    body = client.get(url).get_data(as_text=True)
    assert delete not in body
    assert body.index("С сайта") < body.index("По тетради")
    assert body.index("Второй платёж") < body.index("Первый платёж")
    client.post(delete)
    assert db.query(Charge).filter_by(id=charge.id).count() == 1
    assert client.get("/finance/mass-charge").status_code == 302
    client.get("/auth/logout")

    login(client, "chair", "pass12345")
    # включает только админ, председателю без этой отметки — нет
    rights = "/persons/accounts/supervisor-rights"
    client.post(rights, data={"supervisors_full_access": "1"})
    db.refresh(coop)
    assert not coop.supervisors_full_access
    db.query(User).filter_by(username="chair").one().is_admin = True
    db.commit()
    assert "supervisorsFullAccess" in client.get("/persons/accounts").get_data(as_text=True)
    client.post(rights, data={"supervisors_full_access": "1"})
    db.refresh(coop)
    assert coop.supervisors_full_access
    # правка реквизитов галочку не сбрасывает
    client.post("/cooperative/edit", data={"full_name": "ГСК", "inn": "1", "kpp": "1", "ogrn": "1"})
    db.refresh(coop)
    assert coop.supervisors_full_access
    client.get("/auth/logout")

    # правление без гаражей прав не получает и пароль старшего не сбрасывает
    login(client, "board", "pass12345")
    assert client.get("/finance/mass-charge").status_code == 302
    senior_user = db.query(User).filter_by(username="senior").one()
    old_hash = senior_user.password_hash
    client.post(f"/persons/{senior.id}/account/reset-password")
    db.refresh(senior_user)
    assert senior_user.password_hash == old_hash
    client.get("/auth/logout")

    login(client, "senior", "pass12345")
    assert client.get("/finance/mass-charge").status_code == 200
    assert delete in client.get(url).get_data(as_text=True)
    client.post(delete)
    assert db.query(Charge).filter_by(id=charge.id).count() == 0
    # сама роль не меняется, технические разделы админа закрыты
    db.refresh(senior_user)
    assert senior_user.role == RoleEnum.BOARD and other_user.role == RoleEnum.BOARD
    assert client.get("/admin/features/").status_code == 302
    assert client.get("/persons/accounts").status_code == 302
    client.post(rights, data={})
    db.refresh(coop)
    assert coop.supervisors_full_access


def test_person_card_hides_accounts_of_other_rows(client, db):
    """У человека гаражи в рядах разных старших: старшему — счета и баланс
    по своим гаражам, остальные строки скрыты до снятия галочки."""
    import re
    senior, (g1, g2, g3) = _setup(db)
    person = make_person(db, "Сидоров Сидор")
    make_ownership(db, g1, person)
    make_ownership(db, g2, person)
    db.add(GarageSupervisor(person_id=senior.id, garage_id=g1.id))
    fee = FeeType(code="member", name="Членский взнос")
    db.add(fee)
    db.flush()
    accounts = [MemberAccount(person_id=person.id, garage_id=x.id, fee_type_id=fee.id, account_number=f"2000{x.id}")
                for x in (g1, g2)]
    db.add_all(accounts)
    db.flush()
    db.add_all([Charge(account_id=accounts[0].id, year=2026, amount=111),
                Charge(account_id=accounts[1].id, year=2026, amount=222)])
    db.commit()
    url = f"/persons/{person.id}"

    def hidden_rows(html):
        return set(re.findall(r'<tr data-account-row="(\d+)" data-foreign hidden', html))

    login(client, "senior", "pass12345")
    html = client.get(url).get_data(as_text=True)
    assert 'id="personAccountsOwnOnly"' in html
    assert hidden_rows(html) == {str(accounts[1].id)}
    html = client.get("/persons/").get_data(as_text=True)
    assert 'data-sort-value="-111' in html and "333" not in re.findall(r'data-sort-value="(-[\d.]+)"', html)
    assert 'data-sort-value="-333' in client.get("/persons/?scope=all").get_data(as_text=True)
    client.get("/auth/logout")

    login(client, "chair", "pass12345")  # председателю — всё
    html = client.get(url).get_data(as_text=True)
    assert 'id="personAccountsOwnOnly"' not in html and not hidden_rows(html)


def test_coverage_orphans_and_overlaps(client, db):
    senior, (g1, g2, g3) = _setup(db)
    other = make_person(db, "Второй Старший")
    chair = db.query(User).filter_by(username="chair").one().person
    chair.is_chairman = True
    db.commit()
    login(client, "chair", "pass12345")
    page = "/garages/supervisors/"

    # никто не назначен — не предупреждаем, отвечает председатель
    html = client.get(page).get_data(as_text=True)
    assert "Без старшего" not in html and "За все гаражи отвечает председатель — Председатель." in html
    client.post("/garages/supervisors/orphans", data={"action": "chairman", "garage_id": [g1.id]})
    assert db.query(GarageSupervisor).count() == 0

    db.add_all([GarageSupervisor(person_id=senior.id, garage_id=g1.id),
                GarageSupervisor(person_id=other.id, garage_id=g1.id)])
    db.commit()
    for url in (page, f"/garages/supervisors/edit?person_id={senior.id}"):
        html = client.get(url).get_data(as_text=True)
        assert "Без старшего (2): 2, 3" in html
        assert "У нескольких старших: 1 — " in html

    # 2 — не наш: больше не напоминаем, можно вернуть; закреплённый (1) не трогается
    orphans = "/garages/supervisors/orphans"
    client.post(orphans, data={"action": "not_ours", "garage_id": [g1.id, g2.id]})
    db.expire_all()
    assert g2.not_ours and not g1.not_ours
    html = client.get(page).get_data(as_text=True)
    assert "Без старшего (1): 3" in html and "Не нашего кооператива: 2" in html
    client.post(orphans, data={"action": "ours"})
    assert "Без старшего (2): 2, 3" in client.get(page).get_data(as_text=True)

    client.post(orphans, data={"action": "chairman", "garage_id": [g2.id, g3.id]})
    assert {s.garage_id for s in db.query(GarageSupervisor).filter_by(person_id=chair.id)} == {g2.id, g3.id}
    db.query(GarageSupervisor).filter_by(person_id=other.id).delete()
    db.commit()
    html = client.get(page).get_data(as_text=True)
    assert "Все гаражи распределены, пересечений нет." in html and "alert-warning py-2" not in html


def test_orphans_to_chairman_forbidden_for_senior(client, db):
    senior, garages = _setup(db)
    db.add(GarageSupervisor(person_id=senior.id, garage_id=garages[0].id))
    db.add(Cooperative(full_name="ГСК", inn="1", kpp="1", ogrn="1"))
    db.commit()
    login(client, "senior", "pass12345")
    client.post("/garages/supervisors/orphans", data={"action": "chairman", "garage_id": [garages[1].id]})
    client.post("/persons/accounts/supervisor-rights", data={"supervisors_full_access": "1"})
    assert db.query(GarageSupervisor).count() == 1
    assert not db.query(Cooperative).filter(Cooperative.supervisors_full_access.is_(True)).count()


def test_statistics_scope_switch(client, db):
    """Статистика, оплата по гаражам, должники, панель: старшему — по своим
    гаражам, переключатель «Все» — по кооперативу; выбор общий для страниц."""
    import re
    senior, (g1, g2, g3) = _setup(db)
    person = make_person(db, "Сидоров Сидор")
    make_ownership(db, g1, person)
    make_ownership(db, g2, person)
    db.add(GarageSupervisor(person_id=senior.id, garage_id=g1.id))
    db.add(Cooperative(full_name="ГСК", inn="1", kpp="1", ogrn="1"))
    fee = FeeType(code="member", name="Членский взнос")
    db.add(fee)
    db.flush()
    owner3 = g3.ownerships[0].person
    year = dt.date.today().year
    for garage, who, amount in ((g1, person, 111), (g2, person, 222), (g3, owner3, 444)):
        account = MemberAccount(person_id=who.id, garage_id=garage.id, fee_type_id=fee.id, account_number=f"2000{garage.id}")
        db.add(account)
        db.flush()
        db.add(Charge(account_id=account.id, fee_type_id=fee.id, year=year, amount=amount))
    db.commit()

    stats, data, dues = "/finance/member-accounts/stats", "/finance/member-accounts/collection-progress", "/finance/dues-by-garage"

    def total():
        return client.get(f"{data}?year={year}").get_json()["total_charged"]

    def debts(html):
        return sorted(re.findall(r'class="debtor-debt-amount">([\d,.\s]+)<', html))

    login(client, "senior", "pass12345")
    html = client.get(stats).get_data(as_text=True)
    assert "Мои гаражи (1)" in html and "111,00" in html and "777,00" not in html
    assert total() == 111
    printed = client.get(stats + "/print").get_data(as_text=True)
    assert "по гаражам 1" in printed and "777,00" not in printed
    html = client.get(dues).get_data(as_text=True)
    assert "Сидоров" in html and "444,00" not in html
    html = client.get("/legal-docs/debtors").get_data(as_text=True)
    assert debts(html) == ["111,00"] and "Петров Пётр" not in html
    assert "111,00" in client.get("/dashboard").get_data(as_text=True)

    html = client.get(f"{stats}?scope=all&collection_year={year}").get_data(as_text=True)
    assert "777,00" in html
    assert total() == 777  # выбор запомнен и общий
    assert "по гаражам 1" not in client.get(stats + "/print").get_data(as_text=True)
    assert debts(client.get("/legal-docs/debtors").get_data(as_text=True)) == ["333,00", "444,00"]
    assert "777,00" in client.get("/dashboard").get_data(as_text=True)
    client.get("/auth/logout")

    # председатель и сам старший — по умолчанию весь кооператив, но переключить может
    chair = db.query(User).filter_by(username="chair").one()
    db.add(GarageSupervisor(person_id=chair.person_id, garage_id=g3.id))
    db.commit()
    login(client, "chair", "pass12345")
    assert "777,00" in client.get(stats).get_data(as_text=True)
    assert "777,00" not in client.get(stats + "?scope=mine").get_data(as_text=True)
    client.get("/auth/logout")

    # не старший — переключателя нет
    make_user(db, "board", "pass12345", role=RoleEnum.BOARD, person=make_person(db, "Обычный Правленец"))
    db.commit()
    login(client, "board", "pass12345")
    html = client.get(stats).get_data(as_text=True)
    assert "777,00" in html and "Мои гаражи" not in html
