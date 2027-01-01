"""
Планирование сметы на сайте (app/budget_plan.py): разделы и позиции,
позиции из прошлых смет, возмещение людям в смете следующего года.
"""
import datetime as dt
from decimal import Decimal

from app.models import BudgetItem, BudgetSection, Counterparty, Expense, ExpenseKind, RoleEnum
from tests.conftest import login, make_person, make_user


def _chairman(db, client):
    make_user(db, "chair", "pass12345", role=RoleEnum.CHAIRMAN)
    db.commit()
    login(client, "chair", "pass12345")


def _items(db, year):
    return db.query(BudgetItem).filter_by(year=year).order_by(BudgetItem.position).all()


def test_plan_page_only_for_chairman(app, db, client):
    make_user(db, "member", "pass12345", role=RoleEnum.MEMBER)
    db.commit()
    login(client, "member", "pass12345")
    assert client.get("/year-report/plan?year=2027").status_code in (302, 403)


def test_sections_and_items_editing(app, db, client):
    _chairman(db, client)
    referer = {"Referer": "http://localhost/year-report/plan?year=2027"}
    assert client.get("/year-report/plan?year=2027").status_code == 200

    resp = client.post("/year-report/plan/sections/new", data={"year": "2027", "name": "Ремонт дороги", "kind": "target"},
                       headers=referer)
    assert resp.status_code == 302 and resp.headers["Location"].endswith("/year-report/plan?year=2027")
    assert db.query(BudgetSection).filter_by(year=2027, name="Ремонт дороги").one().is_target

    client.post("/year-report/plan/items/new", data={"year": "2027", "section": "Ремонт дороги", "name": "Щебень",
                                                     "quantity": "3", "price": "4 500,00", "amount": ""})
    client.post("/year-report/plan/items/new", data={"year": "2027", "section": "Содержание", "name": "Покос",
                                                     "amount": "3000"})
    client.post("/year-report/plan/items/new", data={"year": "2027", "section": "Ремонт дороги", "name": "Грейдер",
                                                     "amount": "8000"})
    items = _items(db, 2027)
    # Новая позиция раздела встаёт в конец своего раздела, а не всей сметы.
    assert [(i.section, i.name, i.amount) for i in items] == [
        ("Ремонт дороги", "Щебень", Decimal("13500.00")),
        ("Ремонт дороги", "Грейдер", Decimal("8000.00")),
        ("Содержание", "Покос", Decimal("3000.00")),
    ]
    gravel, grader = items[0], items[1]

    client.post(f"/year-report/plan/items/{gravel.id}/edit", data={"name": "Щебень фр. 20-40", "quantity": "4",
                                                                  "price": "4500", "amount": "1"})
    client.post(f"/year-report/plan/items/{grader.id}/move", data={"direction": "up"})
    db.expire_all()
    assert [(i.name, i.amount) for i in _items(db, 2027)][:2] == [("Грейдер", Decimal("8000.00")),
                                                                  ("Щебень фр. 20-40", Decimal("18000.00"))]

    client.post("/year-report/plan/sections/rename", data={"year": "2027", "old": "Ремонт дороги", "name": "Дорога"})
    db.expire_all()
    assert {i.section for i in _items(db, 2027)} == {"Дорога", "Содержание"}
    assert db.query(BudgetSection).filter_by(year=2027, name="Дорога").one().is_target

    # Удаление позиции: расход, отнесённый к ней, остаётся без позиции.
    cp = Counterparty(name="Подрядчик")
    db.add(cp)
    db.flush()
    mowing = next(i for i in _items(db, 2027) if i.name == "Покос")
    expense = Expense(counterparty_id=cp.id, date=dt.date(2027, 6, 1), amount=Decimal("3000"), category="Хоз. работы",
                      kind=ExpenseKind.CHARGE, budget_item_id=mowing.id)
    db.add(expense)
    db.commit()
    client.post(f"/year-report/plan/items/{mowing.id}/delete")
    db.expire_all()
    assert db.get(Expense, expense.id).budget_item_id is None

    client.post("/year-report/plan/sections/delete", data={"year": "2027", "name": "Дорога"})
    db.expire_all()
    assert _items(db, 2027) == [] and db.query(BudgetSection).filter_by(year=2027, name="Дорога").first() is None


def test_copy_items_from_previous_budget_with_actual_amount(app, db, client):
    _chairman(db, client)
    db.add(BudgetSection(year=2026, name="Замена проводки", is_target=True))
    wire = BudgetItem(year=2026, section="Замена проводки", name="Кабель", quantity=Decimal("100"),
                      price=Decimal("300"), amount=Decimal("30000"), position=0)
    snow = BudgetItem(year=2026, section="Содержание", name="Уборка снега", amount=Decimal("15000"), position=1)
    db.add_all([wire, snow])
    db.commit()
    body = client.get("/year-report/plan?year=2027").get_data(as_text=True)
    assert "Смета 2026" in body and "Уборка снега" in body

    client.post("/year-report/plan/copy-items", data={"year": "2027", "item_id": [str(wire.id), str(snow.id)],
                                                      f"amount_{wire.id}": "30 000,00",
                                                      f"amount_{snow.id}": "20000"})
    items = {i.name: i for i in _items(db, 2027)}
    assert items["Кабель"].amount == Decimal("30000") and items["Кабель"].quantity == Decimal("100")
    assert items["Уборка снега"].amount == Decimal("20000") and items["Уборка снега"].price is None
    assert db.query(BudgetSection).filter_by(year=2027, name="Замена проводки").one().is_target
    # Повторно та же позиция не добавляется.
    client.post("/year-report/plan/copy-items", data={"year": "2027", "item_id": [str(snow.id)]})
    assert len(_items(db, 2027)) == 2


def test_reimbursement_planned_and_paid_in_plan_fact(app, db, client):
    """Человек потратил за свой счёт в 2026, кооперативу не из чего вернуть —
    возмещение закладывается в смету 2027; выплата в 2027 — факт позиции."""
    from app.accounting import pay_counterparty
    from app.year_report import _person_counterparty, _plan_fact
    _chairman(db, client)
    person = make_person(db, full_name="Егоров Станислав Николаевич")
    with app.test_request_context():
        cp = _person_counterparty(person)
    db.add(Expense(counterparty_id=cp.id, date=dt.date(2026, 7, 25), amount=Decimal("905"), category="Прочее",
                   description="Детали — за свой счёт, к возмещению", kind=ExpenseKind.CHARGE, person_id=person.id))
    db.commit()

    body = client.get("/year-report/plan?year=2027").get_data(as_text=True)
    assert "Егоров Станислав Николаевич" in body and "Заложить в смету" in body
    # Долг этого же года в смету этого же года не предлагается (трата уже в факте года).
    assert "Заложить в смету" not in client.get("/year-report/plan?year=2026").get_data(as_text=True)

    client.post("/year-report/plan/reimburse", data={"year": "2027", "person_id": str(person.id), "amount": "905"})
    item = db.query(BudgetItem).filter_by(year=2027).one()
    assert item.person_id == person.id and item.amount == Decimal("905")
    assert item.section == "Возмещение затрат людям"
    assert db.query(BudgetSection).filter_by(year=2027, name="Возмещение затрат людям").one().is_target is False

    pay_counterparty(cp, dt.date(2027, 3, 1), Decimal("905"), comment="Возмещение", adjust_balance=False)
    db.commit()
    with app.test_request_context("/year-report/?year=2027"):
        pf = _plan_fact(2027)
    row = pf["sections"][0]["items"][0]
    assert row["fact"] == Decimal("905") and pf["fact"] == Decimal("905")


def test_item_from_off_budget_expenses(app, db, client):
    """Траты, которых не было в смете, — новой позицией с планом 0 (в
    существующем или новом разделе); в «Смете и факт» они уже не вне сметы."""
    from app.year_report import _plan_fact
    _chairman(db, client)
    db.add(BudgetItem(year=2026, section="Содержание", name="Покос", amount=Decimal("3000"), position=0))
    cp = Counterparty(name="Ubiquiti")
    db.add(cp)
    db.flush()
    cams = [Expense(counterparty_id=cp.id, date=dt.date(2026, 7, d), amount=Decimal(a), category="Видеонаблюдение",
                    kind=ExpenseKind.CHARGE, off_budget=True) for d, a in ((1, "13691"), (4, "2400"))]
    db.add_all(cams)
    db.commit()
    body = client.get("/year-report/?year=2026").get_data(as_text=True)
    assert "сделать позицией сметы" in body and "новая позиция (не было в смете)" in body

    resp = client.post("/year-report/plan/items/from-expenses", data={
        "year": "2026", "section": "", "new_section": "Видеонаблюдение", "kind": "target",
        "name": "Wi-Fi мост и камеры", "expense_ids": ",".join(str(e.id) for e in cams)},
        headers={"Referer": "http://localhost/year-report/?year=2026"})
    assert resp.status_code == 302 and "/year-report/?year=2026" in resp.headers["Location"]
    item = db.query(BudgetItem).filter_by(year=2026, name="Wi-Fi мост и камеры").one()
    assert item.amount == 0 and item.section == "Видеонаблюдение"
    assert db.query(BudgetSection).filter_by(year=2026, name="Видеонаблюдение").one().is_target
    db.expire_all()
    assert all(db.get(Expense, e.id).budget_item_id == item.id and not db.get(Expense, e.id).off_budget for e in cams)
    with app.test_request_context("/year-report/?year=2026"):
        pf = _plan_fact(2026)
    assert pf["off_total"] == 0
    row = next(r for s in pf["sections"] for r in s["items"] if r["item"].id == item.id)
    assert row["plan"] == 0 and row["fact"] == Decimal("16091")
    assert "не было в смете" in client.get("/year-report/?year=2026").get_data(as_text=True)
    # В планировании следующего года — «из прошлых смет» с фактом как суммой по умолчанию.
    body = client.get("/year-report/plan?year=2027").get_data(as_text=True)
    assert "Wi-Fi мост и камеры" in body and "16091,00" in body


def test_off_budget_spending_marked_for_retro_approval(app, db, client):
    """Траты года вне сметы (и по позиции «не было в смете») отмечаются в
    планировании сметы следующего года на одобрение собранием задним
    числом; в сумму новой сметы они не входят."""
    from app.budget_plan import retro_approval_list
    _chairman(db, client)
    db.add_all([
        BudgetItem(year=2026, section="Содержание", name="Покос", amount=Decimal("3000"), position=0),
        BudgetItem(year=2026, section="Видеонаблюдение", name="Камеры", amount=Decimal("0"), position=1),
    ])
    cp = Counterparty(name="Магазин")
    db.add(cp)
    db.flush()
    cams_item = db.query(BudgetItem).filter_by(year=2026, name="Камеры").one()
    camera = Expense(counterparty_id=cp.id, date=dt.date(2026, 7, 1), amount=Decimal("5000"), category="Видеонаблюдение",
                     description="Камера у ворот", kind=ExpenseKind.CHARGE, budget_item_id=cams_item.id)
    bench = Expense(counterparty_id=cp.id, date=dt.date(2026, 8, 2), amount=Decimal("1200"), category="Благоустройство",
                    description="Скамейка", kind=ExpenseKind.CHARGE, off_budget=True)
    mowing = Expense(counterparty_id=cp.id, date=dt.date(2026, 6, 1), amount=Decimal("3000"), category="Хоз. работы",
                     kind=ExpenseKind.CHARGE, budget_item_id=db.query(BudgetItem).filter_by(name="Покос").one().id)
    db.add_all([camera, bench, mowing])
    db.commit()

    body = client.get("/year-report/plan?year=2027").get_data(as_text=True)
    assert "Вне сметы 2026 — на одобрение" in body
    assert "Камера у ворот" in body and "Скамейка" in body and f'value="{mowing.id}"' not in body

    shown = f"{camera.id},{bench.id}"
    client.post("/year-report/plan/retro-approval", data={"year": "2027", "shown": shown, "expense_id": [str(camera.id)]})
    db.expire_all()
    assert db.get(Expense, camera.id).retro_approval and not db.get(Expense, bench.id).retro_approval
    with app.test_request_context():
        retro = retro_approval_list(2026)
    assert [(g["name"], g["total"]) for g in retro["groups"]] == [("Камеры", Decimal("5000.00"))]
    assert retro["groups"][0]["expenses"][0]["what"] == "Камера у ворот"
    # Смета 2027 не выросла.
    assert not _items(db, 2027)

    # Снять отметку — тем же сохранением формы.
    client.post("/year-report/plan/retro-approval", data={"year": "2027", "shown": shown})
    db.expire_all()
    assert not db.get(Expense, camera.id).retro_approval


def test_item_like_last_year_spending(app, db, client):
    """«+» у траты вне сметы: такая же позиция в новой смете — в новом или
    существующем разделе; назначение существующего раздела не меняется."""
    _chairman(db, client)
    db.add(BudgetItem(year=2026, section="Содержание", name="Покос", amount=Decimal("3000"), position=0))
    cp = Counterparty(name="Карьер")
    db.add(cp)
    db.flush()
    db.add(Expense(counterparty_id=cp.id, date=dt.date(2026, 8, 2), amount=Decimal("12000"), category="Хоз. работы",
                   description="Заказ отсыпки", kind=ExpenseKind.CHARGE, off_budget=True))
    db.commit()
    body = client.get("/year-report/plan?year=2027").get_data(as_text=True)
    assert 'data-name="Заказ отсыпки"' in body and 'data-name="Хоз. работы"' in body and 'id="retroItemModal"' in body

    data = {"year": "2027", "section": "", "new_section": "Дорога", "kind": "target"}
    client.post("/year-report/plan/items/new", data={**data, "name": "Заказ отсыпки", "amount": "12 000,00"})
    client.post("/year-report/plan/items/new", data={**data, "kind": "membership", "name": "Хоз. работы", "amount": "500"})
    assert [(i.section, i.name, i.amount) for i in _items(db, 2027)] == [
        ("Дорога", "Заказ отсыпки", Decimal("12000.00")), ("Дорога", "Хоз. работы", Decimal("500.00"))]
    assert db.query(BudgetSection).filter_by(year=2027, name="Дорога").one().is_target
    assert not db.query(Expense).one().retro_approval


def test_quantity_shown_as_plain_number(app, db, client):
    """Круглое кол-во — «20», а не «2E+1»; дробное — с запятой."""
    _chairman(db, client)
    db.add_all([BudgetItem(year=2027, section="Банк", name=n, quantity=Decimal(q), price=Decimal("200"),
                           amount=Decimal(q) * 200, position=i)
                for i, (n, q) in enumerate((("Платёжки", "20"), ("Щебень", "2.5")))])
    db.commit()
    body = client.get("/year-report/plan?year=2027").get_data(as_text=True)
    assert 'value="20" aria-label="Кол-во"' in body and 'value="2,5" aria-label="Кол-во"' in body


def test_fee_per_garage_counts_only_charged_garages(app, db, client):
    """Взнос «с гаража» делится на гаражи, которым он начисляется (с учётом
    размера), а не на все счета; числа счетов в смете нет."""
    from app.budget_plan import garage_units
    from app.models import FeeType, Garage, GarageOwnership, MemberAccount
    _chairman(db, client)
    person = make_person(db)
    fee = FeeType(code="membership", name="Членский взнос", type_code="1")
    db.add(fee)
    db.flush()
    for number, coefficient, abandoned in (("1", "1", False), ("2", "1", False), ("3", "0.5", False), ("4", "1", True)):
        garage = Garage(number=number, area_sqm=Decimal("24"), coefficient=Decimal(coefficient), abandoned=abandoned)
        db.add(garage)
        db.flush()
        db.add(GarageOwnership(garage_id=garage.id, person_id=person.id, share=Decimal("1")))
        db.add(MemberAccount(person_id=person.id, garage_id=garage.id, fee_type_id=fee.id, account_number=f"1{number}"))
    db.add(BudgetSection(year=2027, name="Содержание", is_target=False))
    db.add(BudgetItem(year=2027, section="Содержание", name="Покос", amount=Decimal("5000"), position=1))
    db.commit()
    with app.test_request_context():
        assert garage_units(False) == Decimal("2.5") and garage_units(True) == 0
    for url in ("/year-report/plan?year=2027", "/year-report/plan/print?year=2027"):
        html = client.get(url).get_data(as_text=True)
        assert "≈ 2000,00 ₽" in html and "счетов:" not in html


def test_carryover_lowers_membership_fee(app, db, client):
    """Остаток прошлого года вычитается до расчёта членского взноса; итог
    сметы прежний, больше сметы вписать нельзя, урезанная смета не уводит
    взнос в минус."""
    from app.annual_reports import freeze_snapshot, report_data, thaw_snapshot
    from app.models import AnnualReport, BudgetYear, FeeType, Garage, GarageOwnership, MemberAccount
    _chairman(db, client)
    person = make_person(db)
    fee = FeeType(code="membership", name="Членский взнос", type_code="1")
    garage = Garage(number="1", area_sqm=Decimal("24"), coefficient=Decimal("2"))
    db.add_all([fee, garage])
    db.flush()
    db.add(GarageOwnership(garage_id=garage.id, person_id=person.id, share=Decimal("1")))
    db.add(MemberAccount(person_id=person.id, garage_id=garage.id, fee_type_id=fee.id, account_number="11"))
    db.add(BudgetSection(year=2027, name="Содержание", is_target=False))
    db.add(BudgetSection(year=2027, name="Земельный налог", is_target=False))
    item = BudgetItem(year=2027, section="Содержание", name="Покос", amount=Decimal("5000"), position=1)
    db.add_all([item, BudgetItem(year=2027, section="Земельный налог", name="Налог", amount=Decimal("700"), position=2)])
    db.commit()

    def save(value):
        return client.post("/year-report/plan/carryover", data={"year": 2027, "carryover": value}, follow_redirects=True)

    def stored():
        db.expire_all()
        row = db.get(BudgetYear, 2027)
        return row.carryover if row else None

    save("1 000,50")
    assert stored() == Decimal("1000.50")
    for url in ("/year-report/plan?year=2027", "/year-report/plan/print?year=2027"):
        html = client.get(url).get_data(as_text=True)
        assert "Покрывается остатком прошлого года" in html and "≈ 1999,75 ₽" in html
        assert "4699,50" in html and "5700,00" in html
    with app.test_request_context():
        data = report_data(AnnualReport(year=2026, status="draft"))
        frozen = thaw_snapshot(freeze_snapshot(data))
        assert frozen["next_budget"]["carryover"] == Decimal("1000.50")
    for bad in ("5000,01", "-1", "NaN", "много"):
        save(bad)
        assert stored() == Decimal("1000.50"), bad
    item = db.get(BudgetItem, item.id)
    item.amount = Decimal("400")
    db.commit()
    with app.test_request_context():
        data = report_data(AnnualReport(year=2026, status="draft"))
        assert data["next_budget"]["carryover"] == Decimal("400") and data["fees"]["membership"]["per_garage"] in (None, 0)
    save("")
    assert stored() == 0
    assert "Собирается взносами" not in client.get("/year-report/plan/print?year=2027").get_data(as_text=True)


def _reset_shown(client, year):
    return client.get(f"/year-report/plan?year={year}").get_data(as_text=True).count('/reset"')


def test_reset_land_tax_to_cadastral(app, db, client):
    from app.models import Cooperative
    _chairman(db, client)
    db.add_all([
        BudgetItem(year=2026, section="Содержание", name="Покос", amount=3000, position=0),
        BudgetItem(year=2027, section="Содержание", name="Покос", amount=5000, position=0),
        BudgetItem(year=2027, section="Земельный налог", name="Земельный налог", quantity=1, price=56000,
                   amount=56000, position=1),
    ])
    coop = db.query(Cooperative).first()
    if coop is None:
        coop = Cooperative(full_name="ГСК Тест", inn="7610037501", kpp="761001001", ogrn="1027600000000")
        db.add(coop)
    coop.cadastral_value = None
    db.commit()
    assert _reset_shown(client, 2027) == 0  # считать не из чего

    coop.cadastral_value, coop.land_tax_rate_percent = Decimal("3892792.20"), Decimal("1.5")
    db.commit()
    body = client.get("/year-report/plan?year=2027").get_data(as_text=True)
    assert _reset_shown(client, 2027) == 1 and "Подставить налог по кадастровой стоимости" in body

    mowing, tax = _items(db, 2027)
    for item in (mowing, tax):
        client.post(f"/year-report/plan/items/{item.id}/reset")
    db.expire_all()
    assert (tax.quantity, tax.price, tax.amount) == (None, None, Decimal("58391.88"))
    assert mowing.amount == 5000  # обычная позиция — как ввели
    assert _reset_shown(client, 2027) == 0


def test_reset_reimbursement_to_debt(app, db, client):
    from app.year_report import _person_counterparty
    _chairman(db, client)
    year = dt.date.today().year + 1
    person = make_person(db, full_name="Егоров Станислав Николаевич")
    with app.test_request_context():
        cp = _person_counterparty(person)
    db.add(Expense(counterparty_id=cp.id, date=dt.date(year - 1, 1, 5), amount=Decimal("905"), category="Прочее",
                   description="Детали — за свой счёт, к возмещению", kind=ExpenseKind.CHARGE, person_id=person.id))
    db.commit()
    client.post("/year-report/plan/reimburse", data={"year": str(year), "person_id": str(person.id), "amount": "700"})
    item = _items(db, year)[0]
    assert _reset_shown(client, year) == 1
    client.post(f"/year-report/plan/items/{item.id}/reset")
    db.expire_all()
    assert item.amount == Decimal("905")
    assert _reset_shown(client, year) == 0
