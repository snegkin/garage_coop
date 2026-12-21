"""
Бланки ведомостей для сбора взносов и оплаты электроэнергии: председатель и
старшие по гаражам печатают их перед собранием и приёмом денег и заполняют
от руки. Ведомость года N — взносы за N и электроэнергия за N−1 (показания
за прошедший год снимают при сборе взносов на новый).

Сайт заполняет только известное: гараж, ФИО, переплату или долг, последние
показания. Когда взносы года начислены, начался сбор: всё внесённое с этого дня
(оплаты, показания) показывается в своих колонках, а переплата/долг и «Было» —
какими были к началу сбора. Чего ещё нет — пусто, под запись от руки.
"""
import datetime as dt
from decimal import Decimal

from flask import Blueprint, abort, g, render_template, request
from sqlalchemy import func
from sqlalchemy.orm import selectinload

from . import database
from .accounting import current_tariff, garage_fee_excluded
from .auth import roles_required
from .i18n import translate as _
from .models import (
    Charge, Cooperative, ElectricityMeter, ElectricityTariffKind, FeeType, Garage, GarageContact, GarageOwnership,
    GarageSupervisor, MemberAccount, Person, RoleEnum, garage_sort_key,
)
from .permissions import is_admin, is_chairman
from .supervisors import _chairman, format_spec, supervised_garage_ids

bp = Blueprint("collection_sheets", __name__, url_prefix="/finance/collection-sheets")

KINDS = {"both": "Взносы и электроэнергия", "dues": "Только взносы", "electricity": "Только электроэнергия"}
# С октября готовятся к сбору следующего года.
NEXT_YEAR_FROM_MONTH = 10


def _sees_all() -> bool:
    return is_chairman() or is_admin()


def can_print() -> bool:
    return _sees_all() or bool(g.user and supervised_garage_ids(g.user.person_id))


def _collection_start(year: int) -> dt.date | None:
    """Начало сбора за год — день первого начисления взносов этого года."""
    return database.db_session.query(func.min(Charge.created_on)).join(MemberAccount).join(FeeType).filter(
        Charge.year == year, FeeType.is_penalty.is_(False), FeeType.per_garage.is_(True)).scalar()


def _paid(payments, since: dt.date | None) -> tuple[Decimal, Decimal | None]:
    """Оплачено до начала сбора и с его начала (None — ещё ничего)."""
    before = sum((p.amount for p in payments if since is None or p.date < since), Decimal("0"))
    after = sum((p.amount for p in payments if since is not None and p.date >= since), Decimal("0"))
    return before, after or None


def _dues_cells(accounts: list[MemberAccount], garage: Garage, year: int, since: dt.date | None) -> dict:
    """Взносы человека по гаражу: баланс до начислений года year (без пени)
    и оплат с начала сбора, начисленное за год (None — ещё не начислено,
    впишут от руки) и оплаченное с начала сбора."""
    if not accounts:
        return {"balance": None, "charged": None, "paid": None, "exempt": False}
    charges = [c for a in accounts for c in a.charges]
    of_year = [c.amount for c in charges if c.year == year]
    before, paid = _paid([p for a in accounts for p in a.payments], since)
    return {
        "balance": before - sum((c.amount for c in charges if c.year < year), Decimal("0")),
        "charged": sum(of_year, Decimal("0")) if of_year else None,
        "paid": paid,
        "exempt": not of_year and all(garage_fee_excluded(garage, a.fee_type) for a in accounts),
    }


def _electricity_cells(garage: Garage, since: dt.date | None) -> dict:
    """Электроэнергия гаража: баланс и показания текущего счётчика к началу
    сбора; с начала сбора — новые показания, начислено по ним и оплачено."""
    def is_new(reading) -> bool:
        return since is not None and reading is not None and reading.reading_date >= since

    charged = [c.amount for c in garage.charges if is_new(c.reading)]
    before, paid = _paid(garage.payments, since)
    result = {
        "meter": bool(garage.meters) and not garage.power_off, "reading": None, "date": None, "fact": None, "fact_date": None,
        "balance": before - sum((c.amount for c in garage.charges if not is_new(c.reading)), Decimal("0")),
        "charged": sum(charged, Decimal("0")) if charged else None, "paid": paid,
    }
    if garage.meters:
        meter = max(garage.meters, key=lambda m: (m.installed_date or dt.date.min, m.id))
        readings = sorted(meter.readings, key=lambda r: (r.reading_date, r.id))
        old, new = [r for r in readings if not is_new(r)], [r for r in readings if is_new(r)]
        result["reading"] = old[-1].reading if old else meter.initial_reading
        result["date"] = old[-1].reading_date if old else None
        if new:
            result["fact"], result["fact_date"] = new[-1].reading, new[-1].reading_date
    return result


def _garage_rows(garages: list[Garage], year: int, with_empty: bool) -> list[dict]:
    """Гаражи ведомости: {number, people: [{name, contact, dues}], electricity, balance}.
    Собственников нет — лицо для связи; нет и его (и счётчика) — гараж
    попадает в ведомость только с with_empty (пустая строка под запись).
    Заброшенный — тоже с with_empty либо если по нему остался долг или переплата."""
    ids = [x.id for x in garages]
    by_owner: dict[tuple[int, int], list[MemberAccount]] = {}
    accounts = database.db_session.query(MemberAccount).options(
        selectinload(MemberAccount.fee_type), selectinload(MemberAccount.charges), selectinload(MemberAccount.payments),
    ).filter(MemberAccount.garage_id.in_(ids), MemberAccount.is_archived.is_(False)) if ids else []
    for account in accounts:
        if not account.fee_type.is_penalty:
            by_owner.setdefault((account.garage_id, account.person_id), []).append(account)
    rows = []
    since = _collection_start(year)
    for garage in garages:
        people = [
            {"name": o.person.full_name, "contact": False,
             "dues": _dues_cells(by_owner.get((garage.id, o.person_id), []), garage, year, since)}
            for o in sorted(garage.ownerships, key=lambda o: o.person.full_name)
        ]
        if not people:
            people = [{"name": ", ".join(sorted({c.person.full_name for c in garage.contacts})),
                       "contact": bool(garage.contacts), "dues": _dues_cells([], garage, year, since)}]
        electricity = _electricity_cells(garage, since)
        if with_empty or people[0]["name"] or electricity["meter"] or electricity["balance"]:
            known = [p["dues"]["balance"] for p in people if p["dues"]["balance"] is not None]
            dues = sum(known, Decimal("0")) if known else None
            power = electricity["balance"] if electricity["meter"] or electricity["balance"] else None
            # Переплата/долг — одной суммой на гараж; None — счетов нет, впишут от руки.
            both = None if dues is None and power is None else (dues or Decimal("0")) + (power or Decimal("0"))
            if garage.abandoned and not both and not with_empty:
                continue
            rows.append({"number": garage.number, "people": people, "electricity": electricity,
                         "balance": {"both": both, "dues": dues, "electricity": power}})
    return rows


@bp.route("/")
@roles_required(RoleEnum.BOARD)
def view():
    if not can_print():
        abort(403)
    s = database.db_session
    today = dt.date.today()
    years = [today.year, today.year + 1]
    year = request.args.get("year", type=int)
    if year not in years:
        year = years[1] if today.month >= NEXT_YEAR_FROM_MONTH else years[0]
    kind = request.args.get("kind")
    if kind not in KINDS:
        kind = "both"
    with_empty = request.args.get("empty") == "1"

    # Чьи ведомости: старший — свои; председатель — любого старшего, всех
    # (каждому свою, с новой страницы) или весь кооператив одной ведомостью.
    own_id = g.user.person_id
    by_person: dict[int, set[int]] = {}
    for garage_id, person_id in s.query(GarageSupervisor.garage_id, GarageSupervisor.person_id):
        by_person.setdefault(person_id, set()).add(garage_id)
    if not _sees_all():
        by_person = {own_id: by_person[own_id]}
    people = {p.id: p for p in s.query(Person).filter(Person.id.in_(by_person))} if by_person else {}
    seniors = sorted(people.values(), key=lambda p: p.full_name)
    options = [(str(p.id), p.full_name) for p in seniors]
    if _sees_all():
        options = ([("each", _("Всем старшим — каждому свою"))] if seniors else []) + options
        options.append(("all", _("Весь кооператив одной ведомостью")))
    codes = [option[0] for option in options]
    who = request.args.get("who")
    if who not in codes:
        who = str(own_id) if g.user.role != RoleEnum.CHAIRMAN and own_id in by_person else codes[0]

    garages = sorted(
        s.query(Garage).options(
            selectinload(Garage.ownerships).selectinload(GarageOwnership.person),
            selectinload(Garage.contacts).selectinload(GarageContact.person),
            selectinload(Garage.meters).selectinload(ElectricityMeter.readings),
            selectinload(Garage.charges).selectinload(Charge.reading), selectinload(Garage.payments), selectinload(Garage.fee_exceptions), selectinload(Garage.meters),
        ).filter(Garage.not_ours.is_(False)), key=garage_sort_key)
    if who == "all":
        groups = [(None, garages)]
    else:
        chosen = seniors if who == "each" else [people[int(who)]]
        groups = [(p, [x for x in garages if x.id in by_person[p.id]]) for p in chosen]
        if who == "each":
            taken = set().union(*by_person.values())
            # Без старшего — за председателем (supervisors.coverage).
            groups.append((_chairman(), [x for x in garages if x.id not in taken]))
    sheets = []
    for person, items in groups:
        rows = _garage_rows(items, year, with_empty)
        if rows:
            sheets.append({"person": person, "spec": format_spec(items) if who != "all" else "", "rows": rows})

    # Что вошло в «Начислено» — строкой под заголовком.
    charged_names = sorted({
        c.account.fee_type.name for c in s.query(Charge).filter(Charge.year == year, Charge.account_id.isnot(None))
        if not c.account.fee_type.is_penalty and c.account.garage_id is not None and not c.account.is_archived
    })
    return render_template(
        "finance/collection_sheets.html", sheets=sheets, years=years, year=year, kind=kind, kinds=KINDS,
        options=options, who=who, with_empty=with_empty, today=today, charged_names=charged_names,
        since=_collection_start(year),
        tariff=current_tariff(ElectricityTariffKind.MEMBER), coop=s.query(Cooperative).first(),
    )
