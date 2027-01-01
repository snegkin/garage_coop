"""
Планирование сметы на сайте («Финансы за год» → «Планирование сметы»).

Смета года — позиции BudgetItem по разделам (BudgetSection — членский или
целевой). Здесь её можно составить и поправить без CSV:
- разделы: добавить, переименовать, членский/целевой, удалить;
- позиции: добавить, изменить (кол-во × цена или сумма), вернуть
  рассчитанную сумму (земельный налог, возмещение), удалить, сдвинуть;
- взять позиции из смет прошлых лет — рядом их план и факт (сколько
  реально потрачено), чтобы заложить реальную сумму;
- заложить возмещение людям: долг кооператива человеку за траты прошлых
  лет за свой счёт или начисленную оплату труда, которую не на что было
  выплатить, — позицией «Возмещение затрат: ФИО» (BudgetItem.person_id).
  Факт по ней — выплаты этому человеку за год (year_report._plan_fact);
- отметить траты прошлого года, сделанные вне сметы, на последующее
  одобрение общим собранием (Expense.retro_approval) — список уходит в
  годовой отчёт председателя. В сумму новой сметы они не входят: деньги
  уже потрачены.

Маршруты на том же blueprint, что и отчёт (url_prefix /year-report), только
председателю. Действия — AJAX-формы (data-ajax), ответ — та же страница.
"""
import datetime as dt
from decimal import Decimal, InvalidOperation

from flask import abort, flash, redirect, render_template, request, url_for
from sqlalchemy.orm import selectinload

from . import audit, database
from .accounting import cooperative_balance, garage_fee_excluded, land_tax_total
from .auth import roles_required
from .i18n import fmt2, translate as _
from .models import AnnualReport, BankAccount, BudgetItem, BudgetSection, BudgetYear, Cooperative, Expense, FeeType, Garage, MemberAccount, Person, RoleEnum
from .year_report import (
    _plan_fact, _redirect_back, bp, cap, guess_section_target, is_land_tax_section, is_target_fee, owed_people,
    parse_money,
)

REIMBURSE_SECTION = "Возмещение затрат людям"
PREVIOUS_YEARS_SHOWN = 3


# --- Данные страницы --------------------------------------------------------

def year_sections(year: int) -> list[dict]:
    """Разделы сметы года по порядку позиций, с позициями; разделы, у
    которых позиций пока нет (только что добавленные), — в конце."""
    items = (database.db_session.query(BudgetItem).filter(BudgetItem.year == year)
             .order_by(BudgetItem.position, BudgetItem.id).all())
    rows = {row.name: row for row in database.db_session.query(BudgetSection).filter(BudgetSection.year == year)}
    saved = {name: row.is_target for name, row in rows.items()}
    sections: dict[str, dict] = {}
    for item in items:
        sections.setdefault(item.section, {"name": item.section, "items": []})["items"].append(item)
    for name in saved:
        sections.setdefault(name, {"name": name, "items": []})
    result = list(sections.values())
    for sec in result:
        sec["kind_saved"] = sec["name"] in saved
        sec["is_target"] = saved[sec["name"]] if sec["name"] in saved else guess_section_target(sec["name"])
        sec["amount"] = sum((i.amount for i in sec["items"]), Decimal("0"))
        sec["note"] = rows[sec["name"]].note if sec["name"] in rows else None
    return result


def garage_units(target: bool) -> Decimal:
    """На сколько обычных гаражей делится смета: сумма коэффициентов гаражей,
    которым начисляется членский (target=False) или целевой взнос, — так же
    считает массовое начисление, поэтому взнос «с гаража» собирает ровно
    сумму сметы. Гаражи за территорией, заброшенные и прочие исключённые
    правилами начисления не входят. 0 — такого взноса у кооператива нет
    (ни одного открытого счёта)."""
    fee_type = next((
        ft for ft in database.db_session.query(FeeType).join(MemberAccount)
        .filter(MemberAccount.is_archived.is_(False)).distinct().order_by(FeeType.id)
        if (is_target_fee(ft) if target else ft.code == "membership")), None)
    if fee_type is None:
        return Decimal("0")
    garages = database.db_session.query(Garage).options(
        selectinload(Garage.ownerships), selectinload(Garage.meters), selectinload(Garage.fee_exceptions))
    return sum((g.coefficient for g in garages if g.ownerships and not garage_fee_excluded(g, fee_type)), Decimal("0"))


def per_garage(amount: Decimal, units: Decimal) -> Decimal | None:
    return (amount / units).quantize(Decimal("0.01")) if amount and units else None


def carryover_applied(year: int, membership: Decimal, target: Decimal, target_units: Decimal) -> Decimal:
    """Сколько сметы покрывает остаток прошлого года. Вычитается из
    членского взноса (целевого взноса нет — из общей суммы, она вся
    собирается членским) и больше него быть не может: смету после этого
    могли урезать. Земельный налог не уменьшает — он по кадастру."""
    row = database.db_session.get(BudgetYear, year)
    if row is None:
        return Decimal("0")
    return min(row.carryover, membership if target_units else membership + target)


def _previous_budgets(year: int) -> list[dict]:
    """Сметы прошлых лет (до PREVIOUS_YEARS_SHOWN, новые сначала) — с
    фактом по каждой позиции; уже взятые в смету года отмечены."""
    have = {(i.section, i.name) for i in database.db_session.query(BudgetItem).filter(BudgetItem.year == year)}
    years = [y for (y,) in database.db_session.query(BudgetItem.year).filter(BudgetItem.year < year)
             .distinct().order_by(BudgetItem.year.desc()).limit(PREVIOUS_YEARS_SHOWN)]
    result = []
    for prev in years:
        plan_fact = _plan_fact(prev)
        sections = []
        for sec in plan_fact["sections"]:
            rows = [{"item": r["item"], "plan": r["plan"], "fact": r["fact"],
                     "taken": (r["item"].section, r["item"].name) in have}
                    for r in sec["items"] if r["item"].person_id is None]
            if rows:
                sections.append({"name": sec["name"], "plan": sec["plan"], "fact": sec["fact"], "rows": rows})
        result.append({"year": prev, "sections": sections, "plan": plan_fact["plan"], "fact": plan_fact["fact"]})
    return result


def _reimbursements(year: int) -> list[dict]:
    """Кому кооператив должен за прошлые годы (траты за свой счёт к
    возмещению, начисленная оплата труда) и сколько уже заложено в смету
    года. Долги этого же года не предлагаем: сама трата уже в факте года —
    возмещение в той же смете посчиталось бы дважды."""
    planned: dict[int, Decimal] = {}
    for item in database.db_session.query(BudgetItem).filter(BudgetItem.year == year,
                                                             BudgetItem.person_id.isnot(None)):
        planned[item.person_id] = planned.get(item.person_id, Decimal("0")) + item.amount
    rows = []
    for row in owed_people():
        person = row["person"]
        if person is None:
            continue
        unpaid = [u for u in row["unpaid"] if u["expense"].date.year < year]
        past = sum((u["left"] for u in unpaid), Decimal("0"))
        already = planned.pop(person.id, Decimal("0"))
        if past > 0 or already > 0:
            rows.append({"person": person, "counterparty": row["counterparty"], "owed": past,
                         "planned": already, "to_plan": max(past - already, Decimal("0")), "unpaid": unpaid})
    for person_id, already in planned.items():  # заложено, а долга уже нет (выплатили)
        person = database.db_session.get(Person, person_id)
        if person is not None:
            rows.append({"person": person, "counterparty": None, "owed": Decimal("0"), "planned": already,
                         "to_plan": Decimal("0"), "unpaid": []})
    return rows


def computed_amounts(year: int, reimbursements: list[dict]) -> dict[int, dict]:
    """Позиции сметы года, сумму которых сайт знает сам, а в смете стоит
    другая: {id позиции: {"amount", "source"}}. Земельный налог ("land_tax")
    — к уплате по кадастровой стоимости (accounting.land_tax_total),
    возмещение человеку ("debt") — долг ему за прошлые годы. Если налог или
    долг разбит на несколько позиций, доля каждой неизвестна — не предлагаем."""
    items = database.db_session.query(BudgetItem).filter(BudgetItem.year == year).all()
    result = {}

    def offer(candidates, amount, source):
        if amount and len(candidates) == 1 and candidates[0].amount != amount:
            result[candidates[0].id] = {"amount": amount, "source": source}

    offer([i for i in items if i.person_id is None and is_land_tax_section(i.section)],
          land_tax_total(database.db_session.query(Cooperative).first()), "land_tax")
    # Год сметы начался — возмещение уже могли выплачивать, и остаток долга
    # не равен тому, что закладывали.
    if year > dt.date.today().year:
        for row in reimbursements:
            offer([i for i in items if i.person_id == row["person"].id], row["owed"], "debt")
    return result


def retro_candidates(year: int, plan_fact: dict | None = None) -> list[dict]:
    """Траты года, сделанные вне сметы, — кандидаты на последующее
    одобрение общим собранием следующего года. Группы: позиции «не было в
    смете» (план 0, заведены по факту траты) и статьи из группы «вне сметы».
    У каждой траты — отмечена ли она на одобрение (Expense.retro_approval).
    Перерасход по позициям сметы сюда не входит — он виден в «Смете и факт»."""
    plan_fact = plan_fact if plan_fact is not None else _plan_fact(year)
    groups = []
    targets = {sec["name"]: sec["is_target"] for sec in year_sections(year)}
    for sec in plan_fact["sections"]:
        for row in sec["items"]:
            item = row["item"]
            if item.amount or item.person_id is not None or not row["expenses"]:
                continue
            expenses = [e["expense"] for e in row["expenses"]]
            groups.append({"key": f"item{item.id}", "name": item.name, "section": item.section,
                           "is_target": targets.get(item.section, False), "expenses": expenses})
    for group in plan_fact["off_groups"]:
        groups.append({"key": f"cat{len(groups)}", "name": group["name"] or _("Без статьи"), "section": None,
                       "is_target": False, "expenses": list(group["expenses"])})
    for group in groups:
        group["total"] = sum((e.amount for e in group["expenses"]), Decimal("0"))
        group["approval"] = [e for e in group["expenses"] if e.retro_approval]
        group["approval_total"] = sum((e.amount for e in group["approval"]), Decimal("0"))
    return groups


def retro_approval_list(year: int, plan_fact: dict | None = None) -> dict:
    """Что вынесено на последующее одобрение собранием: траты года вне
    сметы с отметкой retro_approval — по группам (позиция или статья)."""
    groups = [{"name": g["name"], "section": g["section"], "total": g["approval_total"],
               "expenses": [{"date": e.date, "what": e.description or e.category or "", "amount": e.amount}
                            for e in g["approval"]]}
              for g in retro_candidates(year, plan_fact) if g["approval"]]
    return {"groups": groups, "total": sum((g["total"] for g in groups), Decimal("0"))}


@bp.route("/plan")
@roles_required(RoleEnum.CHAIRMAN)
def plan_view():
    today = dt.date.today()
    year = request.args.get("year", type=int) or today.year + 1
    budget_years = {y for (y,) in database.db_session.query(BudgetItem.year).distinct()}
    years = sorted(budget_years | {today.year, today.year + 1, year})
    sections = year_sections(year)
    # Земельный налог — в смете, но начисляется своим взносом: на гараж
    # членского взноса не делится.
    land = sum((s["amount"] for s in sections if is_land_tax_section(s["name"])), Decimal("0"))
    membership = sum((s["amount"] for s in sections
                      if not s["is_target"] and not is_land_tax_section(s["name"])), Decimal("0"))
    target = sum((s["amount"] for s in sections if s["is_target"] and not is_land_tax_section(s["name"])), Decimal("0"))
    membership_units, target_units = garage_units(False), garage_units(True)
    carryover = carryover_applied(year, membership, target, target_units)
    reimbursements = _reimbursements(year)
    balance_dates = [d for (d,) in database.db_session.query(BankAccount.balance_updated_at)
                     .filter(BankAccount.is_archived.is_(False)) if d]
    return render_template(
        "year_report/plan.html",
        year=year, years=years, sections=sections,
        total=membership + target + land, membership=membership, target=target, land=land,
        carryover=carryover,
        # Остаток покрывает и целевые разделы, только когда целевого взноса нет.
        per_garage_membership=per_garage(max(membership - carryover, Decimal("0")), membership_units),
        per_garage_target=per_garage(target, target_units),
        per_garage_together=per_garage(membership + target - carryover, membership_units),
        previous=_previous_budgets(year),
        reimbursements=reimbursements, computed=computed_amounts(year, reimbursements),
        bank_balance=cooperative_balance(), bank_balance_date=max(balance_dates) if balance_dates else None,
        reimburse_section=REIMBURSE_SECTION,
        retro=retro_candidates(year - 1),
        annual_report=_annual_report(year - 1),
    )


def _annual_report(year: int) -> AnnualReport | None:
    return database.db_session.query(AnnualReport).filter_by(year=year).first()


PLAN_PRINT_PARTS = {"next_items", "fees", "retro"}


@bp.route("/plan/print")
@roles_required(RoleEnum.BOARD)
def plan_print():
    """Печать одной сметы года — без остального годового отчёта, даже если
    он ещё не начат. Открыта и правлению — только просмотр: ссылку кидают
    в чат, чтобы обсудить смету до общего собрания. Смета, утверждённая собранием, печатается из снимка
    отчёта, как утверждена, а не из текущих правок."""
    from .annual_reports import report_data
    year = request.args.get("year", type=int) or dt.date.today().year + 1
    # Отчёта за прошлый год нет — временный, в базу не попадает.
    report = _annual_report(year - 1) or AnnualReport(year=year - 1, status=AnnualReport.STATUS_DRAFT)
    if any(part in request.args for part in PLAN_PRINT_PARTS):
        parts = {part for part in PLAN_PRINT_PARTS if request.args.get(part) == "1"}
    else:
        parts = set(PLAN_PRINT_PARTS)
    data = report_data(report)
    return render_template(
        "year_report/plan_print.html", report=report, parts=parts, d=data, today=dt.date.today(),
        chairman=database.db_session.query(Person).filter(Person.is_chairman.is_(True)).first(), **data)


@bp.route("/plan/carryover", methods=["POST"])
@roles_required(RoleEnum.CHAIRMAN)
def plan_carryover():
    """«Покрывается остатком прошлого года»: пусто или 0 — не покрывается."""
    year = request.form.get("year", type=int)
    if year is None:
        abort(400)
    raw = (request.form.get("carryover") or "").strip()
    amount = parse_money(raw) if raw else Decimal("0")
    sections = [s for s in year_sections(year) if not is_land_tax_section(s["name"])]
    has_target_fee = bool(garage_units(True))
    limit = sum((s["amount"] for s in sections if not (has_target_fee and s["is_target"])), Decimal("0"))
    if amount is None or not amount.is_finite() or amount < 0:
        flash(_("Укажите сумму, которую покрывает остаток."), "danger")
        return _plan_redirect(year)
    if amount > limit:
        flash(_("Остатком можно покрыть не больше {amount} ₽ — столько собирается членским взносом.",
                amount=fmt2(limit)), "danger")
        return _plan_redirect(year)
    row = database.db_session.get(BudgetYear, year)
    if row is None:
        row = BudgetYear(year=year)
        database.db_session.add(row)
    row.carryover = amount.quantize(Decimal("0.01"))
    database.db_session.commit()
    return _plan_redirect(year)


# --- Позиции ----------------------------------------------------------------

def _plan_redirect(year: int):
    return _redirect_back(year) if request.referrer else redirect(url_for("year_report.plan_view", year=year))


def _amounts(form) -> tuple[Decimal | None, Decimal | None, Decimal | None]:
    """Кол-во, цена, сумма из формы позиции: есть кол-во и цена — сумма =
    кол-во × цена, иначе — как введена."""
    try:
        quantity = Decimal((form.get("quantity") or "").replace(" ", "").replace(",", ".")) \
            if (form.get("quantity") or "").strip() else None
    except InvalidOperation:
        quantity = None
    price = parse_money(form.get("price"))
    amount = parse_money(form.get("amount"))
    if quantity is not None and price is not None:
        amount = (quantity * price).quantize(Decimal("0.01"))
    if quantity is not None and (quantity <= 0 or quantity >= Decimal("1e10")):
        quantity = None
    return quantity, price, amount


def _renumber(year: int, ordered: list[BudgetItem]) -> None:
    for position, item in enumerate(ordered):
        item.position = position


def _ordered_items(year: int) -> list[BudgetItem]:
    """Позиции года по разделам (в порядке year_sections) — новая позиция
    раздела встаёт в конец своего раздела, а не всей сметы."""
    return [item for sec in year_sections(year) for item in sec["items"]]


def _ensure_section(year: int, name: str, is_target: bool | None = None) -> None:
    row = database.db_session.query(BudgetSection).filter_by(year=year, name=name).first()
    if row is None:
        database.db_session.add(BudgetSection(
            year=year, name=name, is_target=guess_section_target(name) if is_target is None else is_target))
    elif is_target is not None:
        row.is_target = is_target


def _section_name(raw: str | None) -> str:
    return cap(" ".join((raw or "").split()), BudgetSection.__table__.c.name) or ""


def _insert_item(year: int, section: str, item: BudgetItem) -> None:
    ordered = _ordered_items(year)
    last = max((i for i, it in enumerate(ordered) if it.section == section), default=None)
    ordered.insert(len(ordered) if last is None else last + 1, item)
    database.db_session.add(item)
    _renumber(year, ordered)


@bp.route("/plan/items/new", methods=["POST"])
@roles_required(RoleEnum.CHAIRMAN)
def plan_add_item():
    """Новая позиция: в разделе сметы или, из окна «Добавить в смету» у
    траты прошлого года, — в новом разделе (new_section, kind)."""
    f = request.form
    year = f.get("year", type=int)
    section = _section_name(f.get("section"))
    kind = None
    if not section:
        section = _section_name(f.get("new_section"))
        # Раздел с таким названием уже есть — его назначение не меняем.
        if section not in {s["name"] for s in year_sections(year)}:
            kind = f.get("kind") == "target"
    name = " ".join((f.get("name") or "").split())
    if year is None or not section:
        abort(400)
    quantity, price, amount = _amounts(f)
    if not name or amount is None or amount < 0:
        flash(_("Укажите наименование и сумму (или кол-во и цену)."), "danger")
        return _plan_redirect(year)
    _ensure_section(year, section, kind)
    _insert_item(year, section, BudgetItem(year=year, section=section, name=name, quantity=quantity,
                                           price=price, amount=amount))
    database.db_session.commit()
    return _plan_redirect(year)


@bp.route("/plan/items/<int:item_id>/edit", methods=["POST"])
@roles_required(RoleEnum.CHAIRMAN)
def plan_edit_item(item_id):
    item = database.db_session.get(BudgetItem, item_id)
    if item is None:
        abort(404)
    f = request.form
    name = " ".join((f.get("name") or "").split())
    quantity, price, amount = _amounts(f)
    if not name or amount is None or amount < 0:
        flash(_("Укажите наименование и сумму (или кол-во и цену)."), "danger")
        return _plan_redirect(item.year)
    item.name, item.quantity, item.price, item.amount = name, quantity, price, amount
    database.db_session.commit()
    return _plan_redirect(item.year)


@bp.route("/plan/items/<int:item_id>/reset", methods=["POST"])
@roles_required(RoleEnum.CHAIRMAN)
def plan_reset_item(item_id):
    """Вернуть позиции рассчитанную сайтом сумму (см. computed_amounts)."""
    item = database.db_session.get(BudgetItem, item_id)
    if item is None:
        abort(404)
    computed = computed_amounts(item.year, _reimbursements(item.year)).get(item.id)
    if computed is not None:
        item.quantity, item.price, item.amount = None, None, computed["amount"]
        database.db_session.commit()
    return _plan_redirect(item.year)


@bp.route("/plan/items/<int:item_id>/delete", methods=["POST"])
@roles_required(RoleEnum.CHAIRMAN)
def plan_delete_item(item_id):
    item = database.db_session.get(BudgetItem, item_id)
    if item is None:
        abort(404)
    year = item.year
    # Расходы, отнесённые к позиции, остаются — просто без позиции (снова
    # подбираются автоматически).
    for expense in database.db_session.query(Expense).filter(Expense.budget_item_id == item.id):
        expense.budget_item_id = None
    database.db_session.delete(item)
    database.db_session.commit()
    return _plan_redirect(year)


@bp.route("/plan/items/<int:item_id>/move", methods=["POST"])
@roles_required(RoleEnum.CHAIRMAN)
def plan_move_item(item_id):
    """Сдвинуть позицию вверх/вниз внутри её раздела."""
    item = database.db_session.get(BudgetItem, item_id)
    if item is None:
        abort(404)
    ordered = _ordered_items(item.year)
    i = ordered.index(item)
    j = i - 1 if request.form.get("direction") == "up" else i + 1
    if 0 <= j < len(ordered) and ordered[j].section == item.section:
        ordered[i], ordered[j] = ordered[j], ordered[i]
        _renumber(item.year, ordered)
        database.db_session.commit()
    return _plan_redirect(item.year)


# --- Разделы ----------------------------------------------------------------

@bp.route("/plan/sections/new", methods=["POST"])
@roles_required(RoleEnum.CHAIRMAN)
def plan_add_section():
    year = request.form.get("year", type=int)
    name = _section_name(request.form.get("name"))
    if year is None:
        abort(400)
    if not name:
        flash(_("Укажите название раздела."), "danger")
        return _plan_redirect(year)
    _ensure_section(year, name, request.form.get("kind") == "target")
    database.db_session.commit()
    return _plan_redirect(year)


@bp.route("/plan/sections/rename", methods=["POST"])
@roles_required(RoleEnum.CHAIRMAN)
def plan_rename_section():
    year = request.form.get("year", type=int)
    old = _section_name(request.form.get("old"))
    new = _section_name(request.form.get("name"))
    if year is None or not old:
        abort(400)
    if not new or new == old:
        return _plan_redirect(year)
    if any(s["name"] == new for s in year_sections(year)):
        flash(_("Раздел «{name}» уже есть в смете.", name=new), "danger")
        return _plan_redirect(year)
    for item in database.db_session.query(BudgetItem).filter_by(year=year, section=old):
        item.section = new
    row = database.db_session.query(BudgetSection).filter_by(year=year, name=old).first()
    if row is not None:
        row.name = new
    database.db_session.commit()
    return _plan_redirect(year)


@bp.route("/plan/sections/note", methods=["POST"])
@roles_required(RoleEnum.CHAIRMAN)
def plan_section_note():
    """Обоснование раздела сметы — для годового отчёта председателя."""
    year = request.form.get("year", type=int)
    name = _section_name(request.form.get("section"))
    if year is None or not name:
        abort(400)
    _ensure_section(year, name)
    database.db_session.flush()
    row = database.db_session.query(BudgetSection).filter_by(year=year, name=name).one()
    row.note = (request.form.get("note") or "").strip() or None
    database.db_session.commit()
    return _plan_redirect(year)


@bp.route("/plan/sections/delete", methods=["POST"])
@roles_required(RoleEnum.CHAIRMAN)
def plan_delete_section():
    year = request.form.get("year", type=int)
    name = _section_name(request.form.get("name"))
    if year is None or not name:
        abort(400)
    items = database.db_session.query(BudgetItem).filter_by(year=year, section=name).all()
    if items:
        for expense in database.db_session.query(Expense).filter(
                Expense.budget_item_id.in_([i.id for i in items])):
            expense.budget_item_id = None
    total = sum((i.amount for i in items), Decimal("0"))
    for item in items:
        database.db_session.delete(item)
    database.db_session.query(BudgetSection).filter_by(year=year, name=name).delete()
    if items:
        audit.record("budget.section_delete",
                     summary=f"Из сметы {year} года удалён раздел «{name}»: {len(items)} позиций на "
                             f"{audit.format_amount(total)}")
    database.db_session.commit()
    return _plan_redirect(year)


# --- Из прошлых смет и возмещение -------------------------------------------

@bp.route("/plan/copy-items", methods=["POST"])
@roles_required(RoleEnum.CHAIRMAN)
def plan_copy_items():
    """Выбранные позиции смет прошлых лет — в смету года, в раздел с тем же
    названием (раздел создаётся с тем же назначением). Сумма — плановая
    или фактическая, как выбрано (amount_<id>)."""
    year = request.form.get("year", type=int)
    if year is None:
        abort(400)
    ids = [int(v) for v in request.form.getlist("item_id") if v.isdigit()]
    have = {(i.section, i.name) for i in database.db_session.query(BudgetItem).filter(BudgetItem.year == year)}
    added = 0
    for source in (database.db_session.query(BudgetItem).filter(BudgetItem.id.in_(ids), BudgetItem.year < year)
                   .order_by(BudgetItem.year.desc(), BudgetItem.position)):
        if (source.section, source.name) in have:
            continue
        amount = parse_money(request.form.get(f"amount_{source.id}"))
        if amount is None or amount < 0:
            amount = source.amount
        same = amount == source.amount
        prev_kind = database.db_session.query(BudgetSection).filter_by(year=source.year, name=source.section).first()
        _ensure_section(year, source.section, prev_kind.is_target if prev_kind else None)
        _insert_item(year, source.section, BudgetItem(
            year=year, section=source.section, name=source.name, amount=amount,
            quantity=source.quantity if same else None, price=source.price if same else None,
        ))
        database.db_session.flush()
        have.add((source.section, source.name))
        added += 1
    database.db_session.commit()
    if added:
        flash(_("В смету добавлено позиций: {count}.", count=added), "success")
    return _plan_redirect(year)


@bp.route("/plan/reimburse", methods=["POST"])
@roles_required(RoleEnum.CHAIRMAN)
def plan_reimburse():
    """Заложить в смету года возмещение человеку — позиция «Возмещение
    затрат: ФИО» в разделе REIMBURSE_SECTION (членский)."""
    year = request.form.get("year", type=int)
    person = database.db_session.get(Person, request.form.get("person_id", type=int) or 0)
    amount = parse_money(request.form.get("amount"))
    if year is None or person is None:
        abort(400)
    if amount is None or amount <= 0:
        flash(_("Укажите сумму возмещения."), "danger")
        return _plan_redirect(year)
    _ensure_section(year, REIMBURSE_SECTION, False)
    name = cap(f"Возмещение затрат: {person.full_name}", BudgetItem.__table__.c.name)
    existing = database.db_session.query(BudgetItem).filter_by(year=year, person_id=person.id).first()
    if existing is not None:
        existing.amount += amount
    else:
        _insert_item(year, REIMBURSE_SECTION, BudgetItem(year=year, section=REIMBURSE_SECTION, name=name,
                                                          amount=amount, person_id=person.id))
    audit.record("budget.reimburse",
                 summary=f"В смету {year} года заложено возмещение {person.full_name}: {audit.format_amount(amount)}")
    database.db_session.commit()
    flash(_("Возмещение заложено в смету {year} года.", year=year), "success")
    return _plan_redirect(year)


@bp.route("/plan/retro-approval", methods=["POST"])
@roles_required(RoleEnum.CHAIRMAN)
def plan_retro_approval():
    """Отметить траты прошлого года вне сметы на последующее одобрение
    собранием: форма шлёт все показанные траты (shown) и отмеченные
    (expense_id) — отметка ставится и снимается одним сохранением."""
    year = request.form.get("year", type=int)
    if year is None:
        abort(400)
    shown = {int(v) for v in (request.form.get("shown") or "").split(",") if v.strip().isdigit()}
    checked = {int(v) for v in request.form.getlist("expense_id") if v.isdigit()} & shown
    if shown:
        for expense in database.db_session.query(Expense).filter(Expense.id.in_(shown),
                                                                 Expense.date >= dt.date(year - 1, 1, 1),
                                                                 Expense.date <= dt.date(year - 1, 12, 31)):
            expense.retro_approval = expense.id in checked
        database.db_session.commit()
    return _plan_redirect(year)


# --- Позиция по факту трат («не было в смете») ------------------------------

@bp.route("/plan/items/from-expenses", methods=["POST"])
@roles_required(RoleEnum.CHAIRMAN)
def plan_item_from_expenses():
    """Позиция сметы с планом 0 для трат, которых в смете не было (из
    «Смета и факт»: выбор позиции у траты или группа «вне сметы»): раздел —
    существующий или новый, траты относятся к новой позиции. В «Смете и
    факт» видно, на что потрачено сверх сметы; в смету следующего года
    позицию можно взять по факту («Из прошлых смет»)."""
    f = request.form
    year = f.get("year", type=int)
    if year is None:
        abort(400)
    section = _section_name(f.get("section")) or _section_name(f.get("new_section"))
    name = cap(" ".join((f.get("name") or "").split()), BudgetItem.__table__.c.name)
    if not section or not name:
        flash(_("Укажите раздел и наименование позиции."), "danger")
        return _plan_redirect(year)
    new_section = not f.get("section")
    _ensure_section(year, section, (f.get("kind") == "target") if new_section else None)
    item = database.db_session.query(BudgetItem).filter_by(year=year, section=section, name=name).first()
    if item is None:
        item = BudgetItem(year=year, section=section, name=name, amount=Decimal("0"))
        _insert_item(year, section, item)
        database.db_session.flush()
    ids = [int(v) for v in (f.get("expense_ids") or "").split(",") if v.strip().isdigit()]
    expenses = database.db_session.query(Expense).filter(Expense.id.in_(ids)).all() if ids else []
    for expense in expenses:
        expense.budget_item_id, expense.off_budget = item.id, False
    database.db_session.commit()
    flash(_("Позиция «{name}» (не было в смете) — в разделе «{section}»; трат отнесено: {count}.",
            name=name, section=section, count=len(expenses)), "success")
    return _plan_redirect(year)
