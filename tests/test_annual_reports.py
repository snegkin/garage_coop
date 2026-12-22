import datetime as dt
from io import BytesIO

from tests.conftest import make_user, login
from app.models import (
    RoleEnum, GeneralMeeting, AnnualReport, FeeRate, FeeType, Document, DocumentType,
)


def _make_meeting(db, is_annual_report_meeting=True, date=dt.date(2026, 3, 1)):
    meeting = GeneralMeeting(date=date, is_annual_report_meeting=is_annual_report_meeting)
    db.add(meeting)
    db.flush()
    return meeting


def _make_fee_type(db, code="membership", name="Членский взнос"):
    fee_type = FeeType(code=code, name=name, type_code="01", is_penalty=False)
    db.add(fee_type)
    db.flush()
    return fee_type


def test_member_cannot_create_report(db, client):
    make_user(db, "member1", "pass12345", role=RoleEnum.MEMBER)
    meeting = _make_meeting(db)
    db.commit()
    login(client, "member1", "pass12345")

    resp = client.post(f"/annual-reports/new/{meeting.id}", data={"year": "2026"})
    assert resp.status_code == 302
    assert db.query(AnnualReport).count() == 0


def test_board_cannot_create_report(db, client):
    make_user(db, "board1", "pass12345", role=RoleEnum.BOARD)
    meeting = _make_meeting(db)
    db.commit()
    login(client, "board1", "pass12345")

    resp = client.post(f"/annual-reports/new/{meeting.id}", data={"year": "2026"})
    assert resp.status_code == 302
    assert db.query(AnnualReport).count() == 0


def test_create_requires_annual_report_meeting(db, client):
    make_user(db, "chair1", "pass12345", role=RoleEnum.CHAIRMAN)
    meeting = _make_meeting(db, is_annual_report_meeting=False)
    db.commit()
    login(client, "chair1", "pass12345")

    resp = client.get(f"/annual-reports/new/{meeting.id}")
    assert resp.status_code == 404


def test_chairman_creates_report_with_documents_and_fee_rates(db, client):
    make_user(db, "chair1", "pass12345", role=RoleEnum.CHAIRMAN)
    meeting = _make_meeting(db)
    fee_type = _make_fee_type(db)
    db.commit()
    login(client, "chair1", "pass12345")

    resp = client.post(f"/annual-reports/new/{meeting.id}", data={
        "year": "2026",
        "budget_total": "150000",
        "comment": "Смета одобрена единогласно",
        "spending_report_file": (BytesIO(b"fake pdf"), "spending.pdf"),
        "accounting_report_file": (BytesIO(b"fake pdf"), "accounting.pdf"),
        f"rate_per_sqm_{fee_type.id}": "120.50",
    }, content_type="multipart/form-data")
    assert resp.status_code == 302

    report = db.query(AnnualReport).one()
    assert report.meeting_id == meeting.id
    assert report.year == 2026
    assert str(report.budget_total) == "150000.00"
    # Новый отчёт — черновик: утверждается отдельной кнопкой.
    assert report.status == "draft" and report.budget_approved is False

    spending_doc = db.get(Document, report.spending_report_document_id)
    accounting_doc = db.get(Document, report.accounting_report_document_id)
    assert spending_doc.doc_type == DocumentType.REPORT
    assert accounting_doc.doc_type == DocumentType.REPORT

    rates = db.query(FeeRate).filter_by(annual_report_id=report.id).all()
    assert len(rates) == 1
    assert rates[0].fee_type_id == fee_type.id
    assert str(rates[0].rate_per_sqm) == "120.50"


def test_create_twice_redirects_to_existing_report_edit(db, client):
    make_user(db, "chair1", "pass12345", role=RoleEnum.CHAIRMAN)
    meeting = _make_meeting(db)
    db.commit()
    login(client, "chair1", "pass12345")

    client.post(f"/annual-reports/new/{meeting.id}", data={"year": "2026"})
    report = db.query(AnnualReport).one()

    resp = client.get(f"/annual-reports/new/{meeting.id}")
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith(f"/annual-reports/{report.id}/edit")
    assert db.query(AnnualReport).count() == 1


def test_edit_replaces_document_and_clears_fee_rate(db, client):
    make_user(db, "chair1", "pass12345", role=RoleEnum.CHAIRMAN)
    meeting = _make_meeting(db)
    fee_type = _make_fee_type(db)
    db.commit()
    login(client, "chair1", "pass12345")

    client.post(f"/annual-reports/new/{meeting.id}", data={
        "year": "2026",
        "spending_report_file": (BytesIO(b"v1"), "v1.pdf"),
        f"rate_per_sqm_{fee_type.id}": "100",
    }, content_type="multipart/form-data")
    report = db.query(AnnualReport).one()
    old_doc_id = report.spending_report_document_id
    assert db.query(FeeRate).filter_by(annual_report_id=report.id).count() == 1

    resp = client.post(f"/annual-reports/{report.id}/edit", data={
        "year": "2026",
        "spending_report_file": (BytesIO(b"v2"), "v2.pdf"),
        f"rate_per_sqm_{fee_type.id}": "",
    }, content_type="multipart/form-data")
    assert resp.status_code == 302

    db.expire_all()
    report = db.query(AnnualReport).one()
    assert report.spending_report_document_id != old_doc_id
    new_doc = db.get(Document, report.spending_report_document_id)
    assert new_doc.file_name == "v2.pdf"
    assert db.query(FeeRate).filter_by(annual_report_id=report.id).count() == 0


def test_view_accessible_to_plain_member(db, client):
    make_user(db, "chair1", "pass12345", role=RoleEnum.CHAIRMAN)
    meeting = _make_meeting(db)
    db.commit()
    login(client, "chair1", "pass12345")
    client.post(f"/annual-reports/new/{meeting.id}", data={"year": "2026", "comment": "Отчёт готов"})
    report = db.query(AnnualReport).one()
    client.post(f"/annual-reports/{report.id}/status", data={"status": "board"})
    client.get("/auth/logout")

    make_user(db, "member1", "pass12345", role=RoleEnum.MEMBER)
    db.commit()
    login(client, "member1", "pass12345")

    resp = client.get(f"/annual-reports/{report.id}")
    assert resp.status_code == 200
    assert "Отчёт готов" in resp.get_data(as_text=True)


def test_meetings_list_shows_create_then_open_link(db, client):
    make_user(db, "chair1", "pass12345", role=RoleEnum.CHAIRMAN)
    meeting = _make_meeting(db)
    db.commit()
    login(client, "chair1", "pass12345")

    body = client.get("/meetings/").get_data(as_text=True)
    assert f"/annual-reports/new/{meeting.id}" in body

    client.post(f"/annual-reports/new/{meeting.id}", data={"year": "2026"})
    report = db.query(AnnualReport).one()

    body = client.get("/meetings/").get_data(as_text=True)
    assert f"/annual-reports/{report.id}" in body
    assert f"/annual-reports/new/{meeting.id}" not in body


def test_dashboard_links_to_last_report(db, client):
    make_user(db, "chair1", "pass12345", role=RoleEnum.CHAIRMAN)
    meeting = _make_meeting(db)
    db.commit()
    login(client, "chair1", "pass12345")
    client.post(f"/annual-reports/new/{meeting.id}", data={"year": "2026"})
    report = db.query(AnnualReport).one()

    body = client.get("/dashboard").get_data(as_text=True)
    assert f"/annual-reports/{report.id}" in body


def _report_with_next_budget(db, client):
    """Отчёт за 2026 год и смета на 2027-й: содержание, целевой ремонт и
    отдельная позиция земельного налога."""
    from decimal import Decimal
    from app.models import BudgetItem, BudgetSection
    make_user(db, "chair1", "pass12345", role=RoleEnum.CHAIRMAN)
    meeting = _make_meeting(db)
    db.add_all([
        BudgetSection(year=2027, name="Содержание", is_target=False),
        BudgetSection(year=2027, name="Ремонт дороги", is_target=True),
        BudgetSection(year=2027, name="Земельный налог", is_target=False),
        BudgetItem(year=2027, section="Содержание", name="Покос", amount=Decimal("3000"), position=1),
        BudgetItem(year=2027, section="Ремонт дороги", name="Щебень", amount=Decimal("8000"), position=2),
        BudgetItem(year=2027, section="Земельный налог", name="Земельный налог", amount=Decimal("5000"),
                   position=3),
    ])
    db.commit()
    login(client, "chair1", "pass12345")
    client.post(f"/annual-reports/new/{meeting.id}", data={"year": "2026"})
    return db.query(AnnualReport).one()


def test_report_data_splits_next_budget(app, db, client):
    from app.annual_reports import report_data
    report = _report_with_next_budget(db, client)
    with app.test_request_context():
        data = report_data(report)
    nb = data["next_budget"]
    assert data["next_year"] == 2027
    assert [s["name"] for s in nb["sections"]] == ["Содержание", "Ремонт дороги", "Земельный налог"]
    assert (float(nb["membership"]), float(nb["target"]), float(nb["land"]), float(nb["total"])) == \
        (3000.0, 8000.0, 5000.0, 16000.0)


def test_report_view_and_print_show_next_budget(db, client):
    report = _report_with_next_budget(db, client)
    page = client.get(f"/annual-reports/{report.id}")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert "Смета на 2027 год" in html and "Ремонт дороги" in html

    printed = client.get(f"/annual-reports/{report.id}/print")
    assert printed.status_code == 200
    text = printed.get_data(as_text=True)
    assert "Отчёт председателя за 2026 год" in text and "Щебень" in text
    # Без сметы 2026 года факт в «Итого» — прочерк, а не 0,00.
    assert "—" in text


def test_budget_totals_keep_land_tax_apart(db, client):
    from app.year_report import budget_totals_by_kind
    _report_with_next_budget(db, client)
    row = budget_totals_by_kind()[2027]
    assert row == {"membership": 3000.0, "target": 8000.0, "total": 11000.0, "land": 5000.0}


def test_section_note_saved_and_shown_in_report(db, client):
    from app.models import BudgetSection
    report = _report_with_next_budget(db, client)
    resp = client.post("/year-report/plan/sections/note",
                       data={"year": "2027", "section": "Ремонт дороги", "note": "  Ямы у ворот 12–20  "})
    assert resp.status_code == 302
    assert db.query(BudgetSection).filter_by(year=2027, name="Ремонт дороги").one().note == "Ямы у ворот 12–20"
    # Раздел без сохранённой строки: строка создаётся, тип — по названию.
    client.post("/year-report/plan/sections/note", data={"year": "2027", "section": "Новый", "note": "x"})
    assert db.query(BudgetSection).filter_by(year=2027, name="Новый").one().note == "x"

    assert "Ямы у ворот 12–20" in client.get("/year-report/plan?year=2027").get_data(as_text=True)
    assert "Ямы у ворот 12–20" in client.get(f"/annual-reports/{report.id}").get_data(as_text=True)
    assert "Ямы у ворот 12–20" in client.get(f"/annual-reports/{report.id}/print").get_data(as_text=True)


def test_chairman_texts_saved_and_printed(db, client):
    report = _report_with_next_budget(db, client)
    form = client.get(f"/annual-reports/{report.id}/edit").get_data(as_text=True)
    # Заготовка линии развития — из проекта сметы.
    assert "js-draft" in form and "На 2027 год предлагается смета на 16" in form

    client.post(f"/annual-reports/{report.id}/edit", data={
        "year": "2026", "summary_text": "Заменили проводку в ряду А.",
        "development_text": "Предлагаем отремонтировать дорогу.",
    })
    db.expire_all()
    assert (report.summary_text, report.development_text) == \
        ("Заменили проводку в ряду А.", "Предлагаем отремонтировать дорогу.")
    page = client.get(f"/annual-reports/{report.id}").get_data(as_text=True)
    assert "Заменили проводку в ряду А." in page and "Предлагаем отремонтировать дорогу." in page

    printed = client.get(f"/annual-reports/{report.id}/print").get_data(as_text=True)
    assert "1. Что сделано за 2026 год" in printed
    assert "Линия развития на 2027 год" in printed
    assert printed.index("Линия развития на 2027 год") < printed.index("Проект сметы на 2027 год")
    without = client.get(f"/annual-reports/{report.id}/print?summary=0&development=0").get_data(as_text=True)
    assert "Заменили проводку" not in without and "Предлагаем отремонтировать" not in without


def test_new_report_form_offers_drafts(db, client):
    make_user(db, "chair1", "pass12345", role=RoleEnum.CHAIRMAN)
    meeting = _make_meeting(db)
    db.commit()
    login(client, "chair1", "pass12345")
    resp = client.get(f"/annual-reports/new/{meeting.id}")
    assert resp.status_code == 200
    assert "js-draft" in resp.get_data(as_text=True)
    assert db.query(AnnualReport).count() == 0


def test_draft_without_meeting_hidden_from_members(db, client):
    make_user(db, "chair1", "pass12345", role=RoleEnum.CHAIRMAN)
    make_user(db, "member1", "pass12345", role=RoleEnum.MEMBER)
    db.commit()
    login(client, "chair1", "pass12345")
    assert client.get("/annual-reports/new").status_code == 200
    resp = client.post("/annual-reports/new", data={"year": "2026", "summary_text": "Черновик"})
    assert resp.status_code == 302
    report = db.query(AnnualReport).one()
    assert (report.status, report.meeting_id) == ("draft", None)
    assert client.get(f"/annual-reports/{report.id}").status_code == 200
    # Второй отчёт за тот же год не заводится — открывается правка первого.
    again = client.post("/annual-reports/new", data={"year": "2026"})
    assert again.headers["Location"].endswith(f"/annual-reports/{report.id}/edit")
    assert db.query(AnnualReport).count() == 1
    client.get("/auth/logout")

    login(client, "member1", "pass12345")
    assert client.get(f"/annual-reports/{report.id}").status_code == 404
    assert client.get(f"/annual-reports/{report.id}/print").status_code == 404
    assert f"/annual-reports/{report.id}" not in client.get("/annual-reports/").get_data(as_text=True)


def test_creating_from_meeting_attaches_existing_draft(db, client):
    make_user(db, "chair1", "pass12345", role=RoleEnum.CHAIRMAN)
    meeting = _make_meeting(db)
    db.commit()
    login(client, "chair1", "pass12345")
    client.post("/annual-reports/new", data={"year": "2026"})
    client.post(f"/annual-reports/new/{meeting.id}", data={"year": "2026"})
    report = db.query(AnnualReport).one()
    assert report.meeting_id == meeting.id


def test_approval_freezes_budget_and_rates(db, client):
    from decimal import Decimal
    from app.models import BudgetItem
    report = _report_with_next_budget(db, client)
    fee_type = _make_fee_type(db)
    db.commit()
    client.post(f"/annual-reports/{report.id}/edit", data={
        "year": "2026", "meeting_id": str(report.meeting_id), f"fixed_amount_{fee_type.id}": "1000"})

    # Из черновика сразу утвердить нельзя — только через правление.
    assert client.post(f"/annual-reports/{report.id}/status", data={"status": "approved"}).status_code == 400
    client.post(f"/annual-reports/{report.id}/status", data={"status": "board"})
    client.post(f"/annual-reports/{report.id}/status", data={"status": "approved"})
    db.expire_all()
    assert report.status == "approved" and report.budget_approved and report.snapshot
    assert report.approved_on == report.meeting.date
    assert report.budget_total == Decimal("16000.00")

    # Смету правят после собрания — утверждённый отчёт показывает прежнюю.
    db.query(BudgetItem).filter_by(year=2027, name="Щебень").one().amount = Decimal("9000")
    db.commit()
    page = client.get(f"/annual-reports/{report.id}").get_data(as_text=True)
    assert "16000,00" in page and "сейчас 17000,00 ₽" in page
    printed = client.get(f"/annual-reports/{report.id}/print").get_data(as_text=True)
    assert "Смета на 2027 год" in printed and "Проект сметы" not in printed
    assert "8000,00" in printed

    # Ставки и год в правке не меняются.
    client.post(f"/annual-reports/{report.id}/edit", data={
        "year": "2030", "meeting_id": str(report.meeting_id), f"fixed_amount_{fee_type.id}": "5",
        "summary_text": "Текст можно править"})
    db.expire_all()
    assert report.year == 2026 and report.fee_rates[0].fixed_amount == Decimal("1000.00")
    assert report.summary_text == "Текст можно править"

    # Массовое начисление на 2027 год предлагает утверждённую ставку.
    body = client.get("/finance/mass-charge").get_data(as_text=True)
    assert '"2027": {"membership": {"fixed": 1000.0, "per_sqm": null}}' in body

    client.post(f"/annual-reports/{report.id}/status", data={"status": "board"})
    db.expire_all()
    assert report.status == "board" and report.snapshot is None and not report.budget_approved
    assert "сейчас 17000" not in client.get(f"/annual-reports/{report.id}").get_data(as_text=True)


def test_approval_requires_meeting(db, client):
    make_user(db, "chair1", "pass12345", role=RoleEnum.CHAIRMAN)
    db.commit()
    login(client, "chair1", "pass12345")
    client.post("/annual-reports/new", data={"year": "2026"})
    report = db.query(AnnualReport).one()
    client.post(f"/annual-reports/{report.id}/status", data={"status": "board"})
    client.post(f"/annual-reports/{report.id}/status", data={"status": "approved"})
    db.expire_all()
    assert report.status == "board" and report.snapshot is None


def test_retro_approval_in_report_and_frozen(db, client):
    """Траты 2026 года вне сметы, отмеченные на одобрение, — в отчёте, его
    печати и заготовке линии развития; при утверждении замораживаются."""
    from decimal import Decimal
    from app.models import BudgetItem, Counterparty, Expense, ExpenseKind
    report = _report_with_next_budget(db, client)
    db.add(BudgetItem(year=2026, section="Содержание", name="Покос", amount=Decimal("3000"), position=0))
    cp = Counterparty(name="Магазин")
    db.add(cp)
    db.flush()
    bench = Expense(counterparty_id=cp.id, date=dt.date(2026, 8, 2), amount=Decimal("1200"), category="Благоустройство",
                    description="Скамейка у ворот", kind=ExpenseKind.CHARGE, off_budget=True, retro_approval=True)
    db.add(bench)
    db.commit()

    page = client.get(f"/annual-reports/{report.id}").get_data(as_text=True)
    assert "Вне сметы 2026 — на одобрение" in page and "Скамейка у ворот" in page
    printed = client.get(f"/annual-reports/{report.id}/print").get_data(as_text=True)
    assert "Расходы 2026 года вне сметы — на одобрение" in printed and "1200,00" in printed
    form = client.get(f"/annual-reports/{report.id}/edit").get_data(as_text=True)
    assert "На одобрение собранию — расходы 2026 года" in form

    client.post(f"/annual-reports/{report.id}/status", data={"status": "board"})
    client.post(f"/annual-reports/{report.id}/status", data={"status": "approved"})
    bench = db.get(Expense, bench.id)
    bench.retro_approval = False
    db.commit()
    printed = client.get(f"/annual-reports/{report.id}/print").get_data(as_text=True)
    assert "Скамейка у ворот" in printed and "02.08.2026" in printed


def test_budget_printed_alone(db, client):
    """Печать одной сметы: без отчёта — проект (отчёт при этом не
    создаётся), после утверждения — в утверждённом виде."""
    from decimal import Decimal
    from app.models import BudgetItem
    report = _report_with_next_budget(db, client)
    plan = client.get("/year-report/plan?year=2027").get_data(as_text=True)
    assert "/year-report/plan/print?year=2027" in plan and f'/annual-reports/{report.id}"' in plan
    printed = client.get("/year-report/plan/print?year=2027").get_data(as_text=True)
    assert "Проект сметы на 2027 год" in printed and "Щебень" in printed and "Взносы на 2027 год" in printed
    assert "Отчёт председателя" not in printed
    short = client.get("/year-report/plan/print?year=2027&next_items=0&fees=0").get_data(as_text=True)
    assert "Ремонт дороги" in short and "Щебень" not in short and "Взносы на 2027 год" not in short

    for status in ("board", "approved"):
        client.post(f"/annual-reports/{report.id}/status", data={"status": status})
    db.query(BudgetItem).filter_by(year=2027, name="Щебень").one().amount = Decimal("9000")
    db.commit()
    printed = client.get("/year-report/plan/print?year=2027").get_data(as_text=True)
    assert "утверждена общим собранием" in printed and "Проект сметы" not in printed
    assert "8000,00" in printed and "9000,00" not in printed

    db.delete(db.get(AnnualReport, report.id))
    db.commit()
    assert "Проект сметы на 2027 год" in client.get("/year-report/plan/print?year=2027").get_data(as_text=True)
    assert db.query(AnnualReport).count() == 0
    assert "Составить отчёт за 2026 год" in client.get("/year-report/plan?year=2027").get_data(as_text=True)


def test_board_sees_budget_by_link_before_meeting(db, client):
    """Обсуждение до собрания: печать сметы открыта правлению (без правки),
    рядовому члену — нет."""
    _report_with_next_budget(db, client)
    assert 'id="boardLink"' in client.get("/year-report/plan?year=2027").get_data(as_text=True)
    make_user(db, "board1", "pass12345", role=RoleEnum.BOARD)
    make_user(db, "member1", "pass12345", role=RoleEnum.MEMBER)
    db.commit()
    client.get("/logout")
    login(client, "board1", "pass12345")
    resp = client.get("/year-report/plan/print?year=2027")
    assert resp.status_code == 200 and "Щебень" in resp.get_data(as_text=True)
    assert "/year-report/plan?year=2027" not in resp.get_data(as_text=True)
    assert client.get("/year-report/plan?year=2027").status_code == 302
    client.get("/logout")
    login(client, "member1", "pass12345")
    assert client.get("/year-report/plan/print?year=2027").status_code == 302


def test_site_documents_instead_of_files(db, client):
    """Учёт вёлся на сайте — отчёт о расходах и финансовая отчётность
    формируются сами; свой файл заменяет документ, его можно убрать."""
    import datetime as dt
    from decimal import Decimal
    from app.models import Counterparty, Expense, ExpenseKind
    report = _report_with_next_budget(db, client)
    url = f"/annual-reports/{report.id}"
    assert "doc=spending" not in client.get(url).get_data(as_text=True)  # трат на сайте нет — и документа нет

    cp = Counterparty(name="Магазин")
    db.add(cp)
    db.flush()
    db.add(Expense(counterparty_id=cp.id, date=dt.date(2026, 8, 2), amount=Decimal("1200"), category="Благоустройство",
                   kind=ExpenseKind.CHARGE))
    db.commit()
    page = client.get(url).get_data(as_text=True)
    assert "doc=spending" in page and "doc=accounting" in page
    assert "Документ по данным сайта" in client.get(f"{url}/edit").get_data(as_text=True)
    printed = client.get(f"{url}/print?doc=spending").get_data(as_text=True)
    assert "Отчёт о расходах за 2026 год" in printed and "1200,00" in printed
    assert "Отчёт председателя за" not in printed and "Взносы на 2027 год" not in printed
    assert "Финансовая отчётность за 2026 год" in client.get(f"{url}/print?doc=accounting").get_data(as_text=True)

    form = {"year": "2026", "meeting_id": str(report.meeting_id)}
    client.post(f"{url}/edit", data={**form, "spending_report_file": (BytesIO(b"x"), "own.pdf")},
                content_type="multipart/form-data")
    page = client.get(url).get_data(as_text=True)
    assert "own.pdf" in page and "doc=spending" not in page and "doc=accounting" in page
    client.post(f"{url}/edit", data={**form, "remove_spending_report_file": "1"})
    assert "doc=spending" in client.get(url).get_data(as_text=True)


def test_money_section_and_carry_over(app, db, client):
    """«Деньги кооператива»: собрано/потрачено по направлениям, остаток
    складывается из банка, наличных, авансов и долгов; следующий отчёт
    берёт остаток из прошлого — и из утверждённого снимка."""
    import datetime as dt
    from decimal import Decimal
    from app.accounting import pay_counterparty
    from app.annual_reports import report_data
    from app.models import BankAccount, Counterparty, Expense, ExpenseKind
    make_user(db, "chair1", "pass12345", role=RoleEnum.CHAIRMAN)
    meeting = _make_meeting(db)
    db.commit()
    login(client, "chair1", "pass12345")
    client.post(f"/annual-reports/new/{meeting.id}", data={"year": "2025"})
    report = db.query(AnnualReport).one()
    assert "Впишите остаток средств" in client.get(f"/annual-reports/{report.id}").get_data(as_text=True)

    # Пустой комментарий — пустое поле, а не «None».
    assert ">None<" not in client.get(f"/annual-reports/{report.id}/edit").get_data(as_text=True)

    account = BankAccount(bank_name="Банк", checking_account="40703810000000000001", balance=Decimal("700"))
    power, host, tax = Counterparty(name="ТНС"), Counterparty(name="Хостинг"), Counterparty(name="ФНС")
    db.add_all([account, power, host, tax])
    db.flush()
    db.add_all([  # счёт за декабрь не оплачен, у хостинга аванс 200, налог — наличными
        Expense(counterparty_id=power.id, date=dt.date(2025, 12, 31), amount=Decimal("400"), category="Электроэнергия",
                kind=ExpenseKind.CHARGE),
        Expense(counterparty_id=host.id, date=dt.date(2025, 5, 1), amount=Decimal("100"), category="Сайт и связь",
                kind=ExpenseKind.CHARGE),
        Expense(counterparty_id=tax.id, date=dt.date(2025, 5, 1), amount=Decimal("50"), category="Земельный налог",
                kind=ExpenseKind.CHARGE)])
    db.flush()
    pay_counterparty(host, dt.date(2025, 5, 1), Decimal("300"), bank_account=account, adjust_balance=False)
    pay_counterparty(tax, dt.date(2025, 5, 1), Decimal("50"))
    db.commit()
    client.post(f"/annual-reports/{report.id}/edit", data={"year": "2025", "meeting_id": str(meeting.id),
                                                          "opening_balance": "1 000,00"})
    db.expire_all()
    with app.test_request_context():
        money = report_data(report)["money"]
    assert {r["key"]: r["spent"] for r in money["directions"]} == {
        "needs": Decimal("100"), "land_tax": Decimal("50"), "electricity": Decimal("400")}
    assert money["closing"] == Decimal("450")
    assert (money["bank"], money["cash"], money["advances"], money["debts"]) == (700, -50, 200, 400)
    assert money["other"] == 0
    assert "Остаток на 31.12.2025" in client.get(f"/annual-reports/{report.id}/print").get_data(as_text=True)

    for status in ("board", "approved"):
        client.post(f"/annual-reports/{report.id}/status", data={"status": status})
    db.query(Expense).filter_by(counterparty_id=power.id).one().amount = Decimal("999")
    db.commit()
    client.post("/annual-reports/new", data={"year": "2026"})
    following = db.query(AnnualReport).filter_by(year=2026).one()
    with app.test_request_context():
        money = report_data(following)["money"]
    assert following.opening_balance is None and money["opening"] == Decimal("450") and money["cash"] == -50
