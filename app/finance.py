import datetime as dt
import re
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace

from flask import Blueprint, render_template, request, redirect, url_for, flash, g, abort, jsonify
from sqlalchemy import or_, func
from sqlalchemy.orm import selectinload

from . import database
from . import audit
from . import notifications
from . import gifts
from . import offsets
from . import payment_edit
from .i18n import translate as _, fmt2, parse_decimal, format_date
from .auth import admin_required, login_required, roles_required
from .permissions import can_view_member_account, is_board, is_chairman, is_privileged
from .supervisors import data_scope, format_spec, supervised_garage_ids
from .models import garage_sort_key
from .models import (
    GarageOwnership, Charge, Payment, ChargeAllocation, Garage, PersonalAccount,
    FeeType, MemberAccount, Person, RoleEnum,
    Cooperative, BankAccount, BankStatementLine, Counterparty, CounterpartyPayment, BudgetItem,
)
from .bank_sync import is_aggregate_registry_payment, refund_exists
from .accounting import (
    bank_accounts_with_history,
    get_settings, electricity_account_number, member_account_number, person_member_account_number,
    owner_index_for, balance as _balance,
    compute_land_tax, fee_exclusion_reason, garage_fee_excluded, reallocate_member_charges, dues_due_date, get_primary_bank_account,
    split_amount_by_shares,
)

bp = Blueprint("finance", __name__, url_prefix="/finance")
bp.add_app_template_global(payment_edit.paired_payment_ids)
bp.add_app_template_global(payment_edit.bank_payment_ids)


# ---------------------------------------------------------------------------
# Расчётные счета кооператива (реквизиты, баланс, интеграция с банком —
# сами счета создаются/редактируются на этой странице, роуты создания
# остались в cooperative.py вместе с остальными реквизитами кооператива)
# ---------------------------------------------------------------------------

@bp.route("/bank-accounts")
@roles_required(RoleEnum.BOARD)
def bank_accounts():
    accounts = (
        database.db_session.query(BankAccount)
        .order_by(BankAccount.is_archived, BankAccount.is_primary.desc(), BankAccount.bank_name)
        .all()
    )
    return render_template(
        "finance/bank_accounts.html", bank_accounts=accounts,
        accounts_with_history=bank_accounts_with_history(),
    )


# ---------------------------------------------------------------------------
# Виды взносов
# ---------------------------------------------------------------------------

@bp.route("/fee-types")
@roles_required(RoleEnum.BOARD)
def fee_types():
    types = database.db_session.query(FeeType).order_by(FeeType.name).all()
    return render_template("finance/fee_types.html", types=types, electricity_type_code=get_settings().type_code)


@bp.route("/fee-types/new", methods=["POST"])
@roles_required(RoleEnum.CHAIRMAN)
def create_fee_type():
    f = request.form
    type_code = f.get("type_code") or None
    if type_code and type_code == get_settings().type_code:
        flash(_(
            "Код счёта «{code}» зарезервирован за электричеством (см. /finance/account-format) — выберите другой.",
            code=type_code,
        ), "danger")
        return redirect(url_for("finance.fee_types"))
    database.db_session.add(FeeType(
        code=f["code"],
        name=f["name"],
        comment=f.get("comment") or None,
        type_code=type_code,
        is_penalty=bool(f.get("is_penalty")),
    ))
    audit.record("fee_type.create", f"Добавлен вид взноса: {f['name']} ({f['code']})")
    database.db_session.commit()
    flash(_("Вид взноса добавлен."), "success")
    return redirect(url_for("finance.fee_types"))


# ---------------------------------------------------------------------------
# Лицевые счета на электричество (по гаражу)
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Лицевые счета членов кооператива (земельный налог, взносы, пени — по гаражу и виду взноса)
# ---------------------------------------------------------------------------

def _account_label(account: MemberAccount) -> dict:
    """Строка счёта в развёрнутых таблицах статистики: номер ЛС, гараж,
    владелец (ссылку на карточку счёта строит шаблон по id — функция
    вызывается и вне запроса)."""
    return {
        "id": account.id,
        "number": account.account_number,
        "garage": account.garage.number if account.garage else None,
        "person": account.person.full_name,
        "person_id": account.person_id,
    }


# Электроэнергия в отчётах по взносам — вместо id вида взноса.
ELECTRICITY = "electricity"


def _electricity_name() -> str:
    fee_type = database.db_session.query(FeeType).filter_by(code="electricity").first()
    return fee_type.name if fee_type else _("Электроэнергия")


def _electricity_by_owner(garage_ids: set[int] | None = None, year: int | None = None) -> list[dict]:
    """Электроэнергия в отчётах по взносам: её счёт — один на гараж, а здесь
    делится между собственниками по их долям. -> [{label (как
    _account_label), charged, paid}]. year — начислено за год и собрано из
    этого по конец года; без year — все начисления и оплаты. Собственников
    нет — одной строкой на гараж."""
    garages = database.db_session.query(Garage).options(
        selectinload(Garage.ownerships).selectinload(GarageOwnership.person), selectinload(Garage.account),
        selectinload(Garage.meters), selectinload(Garage.payments),
        selectinload(Garage.charges).selectinload(Charge.allocations).selectinload(ChargeAllocation.payment),
    ).filter(*([] if garage_ids is None else [Garage.id.in_(garage_ids)]))
    result = []
    for garage in garages:
        if year is None:
            if not garage.meters and not garage.charges and not garage.payments:
                continue
            charged = sum((c.amount for c in garage.charges), Decimal("0"))
            paid = sum((p.amount for p in garage.payments), Decimal("0"))
        else:
            charges = [c for c in garage.charges if c.year == year]
            if not charges:
                continue
            charged = sum((c.amount for c in charges), Decimal("0"))
            paid = sum((a.amount for c in charges for a in c.allocations if a.payment.date <= dt.date(year, 12, 31)),
                       Decimal("0"))
        label = {"id": None, "garage_id": garage.id, "garage": garage.number,
                 "number": garage.account.account_number if garage.account else "—"}
        owners = {o.person_id: o for o in sorted(garage.ownerships, key=lambda o: o.person.full_name)}
        if not owners:
            # person_id — свой у каждого гаража: группировка по владельцу не слепит их в одного.
            result.append({"label": {**label, "person": _("Собственник не указан"), "person_id": -garage.id},
                           "charged": charged, "paid": paid})
            continue
        total_share = sum((o.share for o in owners.values()), Decimal("0"))
        shares = {pid: o.share / total_share for pid, o in owners.items()}
        charged_parts, paid_parts = split_amount_by_shares(charged, shares), split_amount_by_shares(paid, shares)
        for person_id, ownership in owners.items():
            result.append({"label": {**label, "person": ownership.person.full_name, "person_id": person_id},
                           "charged": charged_parts[person_id], "paid": paid_parts[person_id]})
    return result


def _fee_filter(by_garage: bool = False) -> dict:
    """Какие виды взноса показывать в отчёте — галочки по всем видам, по
    которым есть начисления или платежи (by_garage — только те, что на
    гараж, и без пени: для «Оплаты взносов по гаражам»), и электроэнергии
    (счета гаражей). Выбор — в адресе (?fees=1,5,electricity); без него
    отмечено всё.
    -> types (для finance/_fee_filter.html), fees — выбранное для расчётов,
    param — для ссылок."""
    s = database.db_session
    used = {ft_id for model in (Charge, Payment) for (ft_id,) in s.query(MemberAccount.fee_type_id).join(
        model, model.account_id == MemberAccount.id).distinct()}
    types = [(str(ft.id), ft.id, ft.name) for ft in s.query(FeeType).filter(FeeType.id.in_(used)).order_by(FeeType.name)
             if not by_garage or (ft.per_garage and not ft.is_penalty)]
    if any(s.query(model.id).filter(model.garage_id.isnot(None)).first() for model in (Charge, Payment)):
        types.append((ELECTRICITY, ELECTRICITY, _electricity_name()))
    param = request.args.get("fees")
    asked = param.split(",") if param is not None else [key for key, _id, _name in types]
    return {
        "types": [{"key": key, "name": name, "checked": key in asked} for key, _id, name in types],
        "fees": {type_id for key, type_id, _name in types if key in asked},
        "param": param,
    }


def _of_fees(fees: set | None) -> list:
    """Условие «счета выбранных видов взноса» (_fee_filter); None — все
    (без электроэнергии — так считает годовой отчёт)."""
    return [] if fees is None else [MemberAccount.fee_type_id.in_([x for x in fees if x != ELECTRICITY])]


def _has_power(fees: set | None) -> bool:
    return fees is not None and ELECTRICITY in fees


def _electricity_years() -> list[int]:
    return [y for (y,) in database.db_session.query(Charge.year).filter(Charge.garage_id.isnot(None)).distinct()]


def _account_stats(rows: list[tuple[MemberAccount, Decimal]], electricity: list[dict] = ()) -> dict:
    """Статистика по видам счетов для finance/member_account_stats.html — считается
    из уже посчитанных балансов (rows), без отдельных SQL-запросов.

    Архивные счета (закрываются при смене собственника гаража, см. миграцию
    archive member accounts on ownership transfer) в статистику не входят —
    тот же смысл "долга", что и на дашборде (main.py:_debt_summary).

    accounts — счета с ненулевым балансом (долг или переплата) для
    разворачиваемой строки вида взноса: сначала самые большие долги, потом
    переплаты по убыванию; счета с нулевым балансом не показываются.

    electricity — электроэнергия по владельцам (_electricity_by_owner), ещё
    один вид взноса."""
    entries = [(a.fee_type_id, a.fee_type.name, _account_label(a), balance) for a, balance in rows if not a.is_archived]
    entries += [("electricity", _electricity_name(), r["label"], r["paid"] - r["charged"]) for r in electricity]
    by_type: dict = {}
    for type_id, type_name, label, balance in entries:
        stat = by_type.setdefault(type_id, {
            "name": type_name, "count": 0, "debt_count": 0, "overpay_count": 0,
            "total_debt": Decimal("0"), "total_overpay": Decimal("0"), "total_balance": Decimal("0"),
            "accounts": [],
        })
        stat["count"] += 1
        stat["total_balance"] += balance
        if balance < 0:
            stat["debt_count"] += 1
            stat["total_debt"] += balance
        elif balance > 0:
            stat["overpay_count"] += 1
            stat["total_overpay"] += balance
        if balance != 0:
            stat["accounts"].append({**label, "balance": balance})
    for stat in by_type.values():
        stat["accounts"].sort(key=lambda a: (a["balance"] > 0, -abs(a["balance"])))
    by_type_list = sorted(by_type.values(), key=lambda s: s["name"])
    return {
        "by_type": by_type_list,
        "total_count": sum(s["count"] for s in by_type_list),
        "total_debt_accounts": sum(s["debt_count"] for s in by_type_list),
        "total_overpay_accounts": sum(s["overpay_count"] for s in by_type_list),
        "total_debt": sum((s["total_debt"] for s in by_type_list), Decimal("0")),
        "total_overpay": sum((s["total_overpay"] for s in by_type_list), Decimal("0")),
        "total_balance": sum((s["total_balance"] for s in by_type_list), Decimal("0")),
    }


def _own_accounts(garage_ids: set[int] | None) -> list:
    """Условие «счета этих гаражей» (supervisors.data_scope); None — все."""
    return [] if garage_ids is None else [MemberAccount.garage_id.in_(garage_ids)]


def account_stats_now(garage_ids: set[int] | None = None, fees: set | None = None) -> dict:
    """_account_stats по всем действующим счетам (или только счетам гаражей
    garage_ids) на сегодня — для «Статистики взносов» и годового отчёта
    председателя."""
    accs = (
        database.db_session.query(MemberAccount)
        .options(selectinload(MemberAccount.person), selectinload(MemberAccount.garage),
                 selectinload(MemberAccount.fee_type), selectinload(MemberAccount.charges),
                 selectinload(MemberAccount.payments))
        .filter(MemberAccount.is_archived.is_(False), *_own_accounts(garage_ids), *_of_fees(fees))
        .all()
    )
    return _account_stats([(a, _balance(a)) for a in accs], _electricity_by_owner(garage_ids) if _has_power(fees) else [])


def collection_rate_at_due(progress: dict | None) -> float | None:
    """Процент собранного к крайнему сроку оплаты по уставу — последняя
    точка кривой _collection_progress не позже срока; None, если срок не
    задан или ещё не наступил."""
    if not progress or not progress["due_date_iso"] or progress["due_date_iso"] > dt.date.today().isoformat():
        return None
    return next((p["rate"] for p in reversed(progress["points"]) if p["date"] <= progress["due_date_iso"]), 0.0)


def _collection_years(fees: set | None = None) -> list[int]:
    """Годы, за которые есть хоть одно начисление по активным счетам
    членов (без пени) — список для выбора года на графике собираемости,
    по возрастанию. fees — только выбранные виды взноса (_fee_filter)."""
    years = {
        y for (y,) in database.db_session.query(Charge.year)
        .join(MemberAccount, Charge.account_id == MemberAccount.id)
        .join(FeeType, MemberAccount.fee_type_id == FeeType.id)
        .filter(MemberAccount.is_archived.is_(False), FeeType.is_penalty.is_(False), *_of_fees(fees))
        .distinct()
    }
    return sorted(years | set(_electricity_years() if _has_power(fees) else []))


def _collection_progress(coop: Cooperative | None, year: int, garage_ids: set[int] | None = None,
                         fees: set | None = None) -> dict | None:
    """
    Собираемость взносов ВНУТРИ одного выбранного года — по активным
    счетам членов (без пени), нарастающим итогом ПО ДНЯМ: какая доля
    начисленного за год уже была оплачена на каждый день. Нужно видеть
    саму динамику сбора платежей в течение года (на что похожа кривая —
    ровная, скачком к сроку, растянутая до конца года), а не только
    годовые итоги "к сроку"/"на сегодня" одним числом или помесячную
    ступеньку (см. историю в context.md — так график выглядел раньше).

    Точки — только на дни, когда реально был хоть один платёж (плюс
    искусственные первая точка 1 января (0% или доля, оплаченная авансом
    ещё до начала года) и последняя точка на конец
    года/сегодня — с последним достигнутым значением, чтобы линия
    визуально доходила до края графика, а не обрывалась на последнем
    платеже); между точками Chart.js рисует "ступеньку" (stepped: true в
    шаблоне) — значение не растёт плавно между платежами, это неверно
    показывало бы деньги как поступающие непрерывно.

    День платежа берётся по ДАТЕ ПЛАТЕЖА (Payment.date), не по дате
    начисления — важно, когда человек реально заплатил. Платежи за это же
    начисление, сделанные уже в СЛЕДУЮЩЕМ году (просрочка через границу
    года), в кривую этого года не попадают — они про динамику следующего
    года, а не этого; итог на конец года поэтому может быть меньше
    итоговой собираемости "на сегодня" из более ранних версий этого
    графика, если часть долга гасится уже после Нового года — это
    ожидаемо, а не баг. Оплата же ЗАРАНЕЕ (в декабре за следующий год) —
    собрано: она учитывается на 1 января, иначе у заплатившего числился бы
    долг.

    Разнесение — через ChargeAllocation (точное FIFO), группировка по дню
    — в Python, не SQL (нет `func.strftime` — не используется больше нигде
    в проекте, ORM-объекты собираются и группируются на стороне
    приложения, как и everywhere else, напр. main._collection_rate).

    by_type — та же сумма, разбитая по видам взноса (таблица под графиком):
    начислено за год, собрано (теми же платежами по конец года, что и
    кривая — итог таблицы совпадает с последней точкой графика), долг =
    начислено − собрано и процент собранного. accounts — счета этого вида
    с долгом за год (status: unpaid — ничего не собрано, partial — часть)
    для разворачиваемой строки; полностью оплаченные не показываются,
    переплаты за год не бывает — разнесение не превышает начисление.

    None, если за этот год не было ни одного начисления — тогда графику
    нечего показывать. Даты в возвращаемых точках — уже ISO-строки (не
    date), чтобы результат можно было напрямую отдать в шаблон через
    |tojson.

    fees — только эти виды взноса (_fee_filter); электроэнергия среди них —
    ещё одним видом, по владельцам гаражей (_electricity_by_owner).
    """
    charged_by_account = (
        database.db_session.query(MemberAccount.id, func.sum(Charge.amount))
        .join(FeeType, MemberAccount.fee_type_id == FeeType.id)
        .join(Charge, Charge.account_id == MemberAccount.id)
        .filter(MemberAccount.is_archived.is_(False), FeeType.is_penalty.is_(False), Charge.year == year,
                *_own_accounts(garage_ids), *_of_fees(fees))
        .group_by(MemberAccount.id)
        .all()
    )
    accounts = {
        a.id: a for a in database.db_session.query(MemberAccount)
        .options(selectinload(MemberAccount.person), selectinload(MemberAccount.garage),
                 selectinload(MemberAccount.fee_type))
        .filter(MemberAccount.id.in_([acc_id for acc_id, _amount in charged_by_account]))
    } if charged_by_account else {}
    charged_by_type_map: dict[int, tuple[str, Decimal]] = {}
    for acc_id, amount in charged_by_account:
        ft = accounts[acc_id].fee_type
        name, total = charged_by_type_map.get(ft.id, (ft.name, Decimal("0")))
        charged_by_type_map[ft.id] = (name, total + amount)
    charged_by_type = [(ft_id, name, amount) for ft_id, (name, amount) in charged_by_type_map.items()]
    power = _electricity_by_owner(garage_ids, year) if _has_power(fees) else []
    if power:
        charged_by_type.append(("electricity", _electricity_name(), sum((r["charged"] for r in power), Decimal("0"))))
    total_charged = sum((amount for _id, _name, amount in charged_by_type), Decimal("0"))
    if total_charged == 0:
        return None

    year_start = dt.date(year, 1, 1)
    year_end = dt.date(year, 12, 31)
    allocations = (
        database.db_session.query(ChargeAllocation.amount, Payment.date, FeeType.id, MemberAccount.id)
        .join(Charge, ChargeAllocation.charge_id == Charge.id)
        .join(MemberAccount, Charge.account_id == MemberAccount.id)
        .join(FeeType, MemberAccount.fee_type_id == FeeType.id)
        .join(Payment, ChargeAllocation.payment_id == Payment.id)
        .filter(
            MemberAccount.is_archived.is_(False), FeeType.is_penalty.is_(False),
            Charge.year == year, Payment.date <= year_end,
            *_own_accounts(garage_ids), *_of_fees(fees),
        )
        .all()
    )
    if power:
        # Для кривой — по дням; на владельцев не делится, дневная сумма та же.
        allocations += [
            (amount, date, "electricity", None) for amount, date in
            database.db_session.query(ChargeAllocation.amount, Payment.date)
            .join(Charge, ChargeAllocation.charge_id == Charge.id)
            .join(Payment, ChargeAllocation.payment_id == Payment.id)
            .filter(Charge.garage_id.isnot(None), Charge.year == year, Payment.date <= year_end,
                    *([] if garage_ids is None else [Charge.garage_id.in_(garage_ids)]))
        ]
    paid_by_day: dict[dt.date, Decimal] = {}
    paid_by_type: dict = {}
    paid_by_account: dict[int, Decimal] = {}
    for amount, payment_date, fee_type_id, account_id in allocations:
        payment_date = max(payment_date, year_start)  # аванс с прошлых лет — собрано на 1 января
        paid_by_day[payment_date] = paid_by_day.get(payment_date, Decimal("0")) + amount
        paid_by_type[fee_type_id] = paid_by_type.get(fee_type_id, Decimal("0")) + amount
        paid_by_account[account_id] = paid_by_account.get(account_id, Decimal("0")) + amount

    def _rate(amount: Decimal, total: Decimal = total_charged) -> float:
        return float((amount / total * 100).quantize(Decimal("0.1"))) if total else 0.0

    def _type_row(name: str, charged: Decimal, collected: Decimal) -> dict:
        return {
            "name": name, "charged": float(charged), "collected": float(collected),
            "debt": float(charged - collected), "rate": _rate(collected, charged),
        }

    debtors_by_type: dict = {}
    for type_id, label, charged, collected in [
        *((accounts[acc_id].fee_type_id, _account_label(accounts[acc_id]), charged,
           paid_by_account.get(acc_id, Decimal("0"))) for acc_id, charged in charged_by_account),
        *(("electricity", r["label"], r["charged"], r["paid"]) for r in power),
    ]:
        if collected >= charged:
            continue
        row = _type_row("", charged, collected)
        del row["name"]
        row.update(label, status="partial" if collected > 0 else "unpaid")
        debtors_by_type.setdefault(type_id, []).append(row)
    for debtors in debtors_by_type.values():
        debtors.sort(key=lambda r: -r["debt"])

    by_type = sorted(
        ({**_type_row(name, charged, paid_by_type.get(ft_id, Decimal("0"))),
          "accounts": debtors_by_type.get(ft_id, [])}
         for ft_id, name, charged in charged_by_type),
        key=lambda r: r["name"],
    )
    total_collected = sum(paid_by_type.values(), Decimal("0"))

    running = paid_by_day.pop(year_start, Decimal("0"))
    points = [{"date": year_start.isoformat(), "rate": _rate(running)}]
    for day in sorted(paid_by_day):
        running += paid_by_day[day]
        points.append({"date": day.isoformat(), "rate": _rate(running)})

    end_date = min(year_end, dt.date.today()) if year == dt.date.today().year else year_end
    if points[-1]["date"] != end_date.isoformat():
        points.append({"date": end_date.isoformat(), "rate": _rate(running)})

    due_date = dues_due_date(coop, year) if coop else None
    return {
        "year": year,
        "points": points,
        "due_date_iso": due_date.isoformat() if due_date is not None else None,
        "due_date": format_date(due_date) if due_date is not None else None,
        "total_charged": float(total_charged),
        "by_type": by_type,
        "total": _type_row("", total_charged, total_collected),
    }


@bp.route("/member-accounts")
@roles_required(RoleEnum.BOARD)
def member_accounts():
    """Общего списка лицевых счетов больше нет: счета видны в карточке
    человека (там же «+ Счёт»), долги — в «Должниках», списание пени по
    всем счетам — на странице «Пеня». Старые ссылки ведут к «Людям»."""
    return redirect(url_for("persons.list_persons"))


@bp.route("/member-accounts/stats")
@roles_required(RoleEnum.BOARD)
def member_account_stats():
    """
    Статистика взносов — отдельная страница (пункт «Статистика взносов» в
    меню «Кооператив»), вынесена со списка счетов: статистика по видам
    счетов на сегодня + график собираемости за выбранный год с разбивкой
    по видам взноса под ним.
    """
    coop = database.db_session.query(Cooperative).first()

    # Год для графика собираемости — из query-параметра (переключатель на
    # странице, обычный GET, без AJAX), иначе последний год с начислениями
    # (обычно текущий) — самый вероятный интерес правления по умолчанию.
    flt = _fee_filter()
    collection_years = _collection_years(flt["fees"])
    collection_year = request.args.get("collection_year", type=int)
    if collection_year not in collection_years:
        collection_year = collection_years[-1] if collection_years else dt.date.today().year

    own = data_scope()
    return render_template(
        "finance/member_account_stats.html", scopes=own["scopes"], scope=own["scope"],
        account_stats=account_stats_now(own["garage_ids"], flt["fees"]), flt=flt,
        collection_years=collection_years, collection_year=collection_year,
        collection_progress=_collection_progress(coop, collection_year, own["garage_ids"], flt["fees"]),
    )


def _group_by_owner(accounts: list[dict], amount_key: str) -> list[dict]:
    """Счета печатного списка — группами по владельцу: группы по убыванию
    суммы, внутри — счета по убыванию суммы (amount_key — уже со знаком,
    положительная величина долга/переплаты)."""
    groups: dict[int, dict] = {}
    for account in accounts:
        group = groups.setdefault(account["person_id"], {"person": account["person"], "accounts": [], "total": 0})
        group["accounts"].append(account)
        group["total"] += account[amount_key]
    for group in groups.values():
        group["accounts"].sort(key=lambda a: -a[amount_key])
    return sorted(groups.values(), key=lambda g: (-g["total"], g["person"]))


@bp.route("/member-accounts/stats/print")
@roles_required(RoleEnum.BOARD)
def member_account_stats_print():
    """
    Печатная версия «Статистики взносов» — тот же расчёт, что и на
    странице, оформленный документом с пояснениями (бланк кооператива,
    чёрно-белые таблицы). Что включить в списки счетов — те же чекбоксы,
    что на странице (debt/over — балансы, unpaid/partial — долги за год),
    кнопка «Печать» на странице передаёт их текущее состояние.
    """
    own = data_scope()
    flt = _fee_filter()
    stats = account_stats_now(own["garage_ids"], flt["fees"])
    coop = database.db_session.query(Cooperative).first()
    collection_years = _collection_years(flt["fees"])
    year = request.args.get("year", type=int)
    if year not in collection_years:
        year = collection_years[-1] if collection_years else dt.date.today().year
    progress = _collection_progress(coop, year, own["garage_ids"], flt["fees"])

    rate_at_due = collection_rate_at_due(progress)

    shown = {key: request.args.get(key, "1") == "1" for key in ("debt", "over", "unpaid", "partial")}
    debt_accounts = _group_by_owner([
        dict(a, fee_type=s["name"], amount=-a["balance"])
        for s in stats["by_type"] for a in s["accounts"] if a["balance"] < 0
    ], "amount")
    over_accounts = _group_by_owner([
        dict(a, fee_type=s["name"], amount=a["balance"])
        for s in stats["by_type"] for a in s["accounts"] if a["balance"] > 0
    ], "amount")
    year_debtors = _group_by_owner([
        dict(a, fee_type=r["name"]) for r in (progress["by_type"] if progress else [])
        for a in r["accounts"] if shown[a["status"]]
    ], "debt")
    return render_template(
        "finance/member_account_stats_print.html",
        own_garages=format_spec(database.db_session.query(Garage).filter(Garage.id.in_(own["garage_ids"])).all())
        if own["garage_ids"] is not None else None,
        stats=stats, coop=coop, today=dt.date.today(),
        collection_years=collection_years, year=year, progress=progress, rate_at_due=rate_at_due,
        shown=shown, flt=flt, debt_accounts=debt_accounts if shown["debt"] else [],
        over_accounts=over_accounts if shown["over"] else [], year_debtors=year_debtors,
        chairman=database.db_session.query(Person).filter(Person.is_chairman.is_(True)).first(),
    )


@bp.route("/member-accounts/collection-progress")
@roles_required(RoleEnum.BOARD)
def collection_progress_data():
    """
    JSON для переключателя года у графика собираемости
    (finance/member_accounts.html) — переключение года не должно
    перезагружать всю страницу (список счетов, статистику и т.п.) ради
    одного графика, только сам график перерисовывается через fetch().
    """
    year = request.args.get("year", type=int)
    fees = _fee_filter()["fees"]
    if year is None or year not in _collection_years(fees):
        abort(404)
    coop = database.db_session.query(Cooperative).first()
    return jsonify(_collection_progress(coop, year, data_scope()["garage_ids"], fees))


def _dues_years(fees: set | None = None) -> list[int]:
    """Годы, за которые есть начисления по гаражным счетам членов (без
    пени, вместе с архивными счетами) — для выбора года в сводке
    «Оплата взносов по гаражам», по возрастанию."""
    years = {
        y for (y,) in database.db_session.query(Charge.year)
        .join(MemberAccount, Charge.account_id == MemberAccount.id)
        .join(FeeType, MemberAccount.fee_type_id == FeeType.id)
        .filter(MemberAccount.garage_id.is_not(None), FeeType.is_penalty.is_(False), *_of_fees(fees))
        .distinct()
    }
    return sorted(years | set(_electricity_years() if _has_power(fees) else []))


def _dues_by_garage(year: int, garage_ids: set[int] | None = None, fees: set | None = None) -> dict:
    """
    Сводка «Оплата взносов по гаражам» за один год: для каждой пары (гараж,
    вид взноса) — начислено за этот год и сколько из этого уже погашено
    (через ChargeAllocation — платежом любой даты, в т.ч. уже в следующем
    году). Колонки — виды взноса (кроме пени), по которым за этот год были
    начисления. Счета считаются ВМЕСТЕ С архивными: за прошлые годы
    начисления лежат на счёте прежнего собственника, а вопрос здесь —
    «оплачен ли гараж за этот год», не «кем». Счета без гаража
    (FeeType.per_garage=False) сюда не попадают. fees — только эти
    виды взноса (_fee_filter), в том числе электроэнергия (счёт гаража).
    """
    allocated = (
        database.db_session.query(
            ChargeAllocation.charge_id, func.sum(ChargeAllocation.amount).label("paid"),
        )
        .group_by(ChargeAllocation.charge_id)
        .subquery()
    )
    query = (
        database.db_session.query(
            MemberAccount.garage_id, FeeType.id,
            func.sum(Charge.amount), func.sum(func.coalesce(allocated.c.paid, 0)),
        )
        .join(MemberAccount, Charge.account_id == MemberAccount.id)
        .join(FeeType, MemberAccount.fee_type_id == FeeType.id)
        .outerjoin(allocated, allocated.c.charge_id == Charge.id)
        .filter(MemberAccount.garage_id.is_not(None), FeeType.is_penalty.is_(False), Charge.year == year,
                *_own_accounts(garage_ids), *_of_fees(fees))
        .group_by(MemberAccount.garage_id, FeeType.id)
    )

    def _cell(charged: Decimal, paid: Decimal) -> dict:
        debt = charged - paid
        status = "paid" if debt <= 0 else ("partial" if paid > 0 else "unpaid")
        return {"charged": charged, "paid": paid, "debt": max(debt, Decimal("0")), "status": status}

    raw: dict[int, dict[int, tuple[Decimal, Decimal]]] = {}
    for garage_id, fee_type_id, charged, paid in query.all():
        raw.setdefault(garage_id, {})[fee_type_id] = (Decimal(charged), Decimal(paid))
    fee_type_ids = {ft_id for by_type in raw.values() for ft_id in by_type}
    fee_types = (
        database.db_session.query(FeeType).filter(FeeType.id.in_(fee_type_ids)).order_by(FeeType.name).all()
        if fee_type_ids else []
    )
    if _has_power(fees):
        power = (
            database.db_session.query(Charge.garage_id, func.sum(Charge.amount), func.sum(func.coalesce(allocated.c.paid, 0)))
            .outerjoin(allocated, allocated.c.charge_id == Charge.id)
            .filter(Charge.garage_id.isnot(None), Charge.year == year,
                    *([] if garage_ids is None else [Charge.garage_id.in_(garage_ids)]))
            .group_by(Charge.garage_id).all()
        )
        for garage_id, charged, paid in power:
            raw.setdefault(garage_id, {})["electricity"] = (Decimal(charged), Decimal(paid))
        if power:
            fee_types = [*fee_types, SimpleNamespace(id="electricity", name=_electricity_name())]

    garages = (
        database.db_session.query(Garage)
        .options(selectinload(Garage.ownerships).selectinload(GarageOwnership.person).selectinload(Person.phones))
        .filter(*([] if garage_ids is None else [Garage.id.in_(garage_ids)]))
        .all()
    )
    garages.sort(key=garage_sort_key)
    rows = []
    for garage in garages:
        by_type = raw.get(garage.id, {})
        if garage.abandoned and not by_type:
            continue
        owners = [o.person for o in sorted(garage.ownerships, key=lambda o: -o.share)]
        search_parts = [f"№{garage.number}"]
        for person in owners:
            search_parts.append(person.full_name)
            search_parts.extend(phone.number for phone in person.phones)
        rows.append({
            "garage": garage,
            "owners": owners,
            "search_text": " ".join(search_parts).lower(),
            "cells": {ft_id: _cell(charged, paid) for ft_id, (charged, paid) in by_type.items()},
            "total": _cell(
                sum((c for c, _p in by_type.values()), Decimal("0")),
                sum((p for _c, p in by_type.values()), Decimal("0")),
            ) if by_type else None,
        })
    return {"year": year, "fee_types": fee_types, "rows": rows}


def _unmatched_statement_credits() -> list[BankStatementLine]:
    """Зачисления из выписок, так и не разнесённые ни на один счёт (номер
    счёта не распознан, плательщик не найден — напр. заплатили с чужой
    карты). Не в счёт:
    - агрегированные проводки по реестру платежей — они и не должны
      разноситься целиком на один счёт (см. bank_sync.is_aggregate_registry_payment);
    - отмеченные «прочитано» и привязанные как возврат от контрагента
      (bank_sync.mark_credit_read, link_refund);
    - поступления от организаций (ИНН из 10 цифр — у юрлица; у физлица и ИП
      12) и от контрагентов из справочника — возвраты, проценты банка и
      т.п., это не взносы членов."""
    counterparty_inns = {
        inn for (inn,) in database.db_session.query(Counterparty.inn).filter(Counterparty.inn.is_not(None))
    }
    lines = (
        database.db_session.query(BankStatementLine)
        .filter(BankStatementLine.direction == "credit", BankStatementLine.matched_payment_id.is_(None),
                BankStatementLine.not_expense.is_(False), ~refund_exists())
        .order_by(BankStatementLine.operation_date.desc())
        .all()
    )
    return [
        line for line in lines
        if not is_aggregate_registry_payment(line.payment_purpose)
        and not (line.counterparty_inn and (len(line.counterparty_inn) == 10 or line.counterparty_inn in counterparty_inns))
    ]


@bp.route("/dues-by-garage")
@roles_required(RoleEnum.BOARD)
def dues_by_garage():
    """
    Наглядная сводка «кто за какой гараж заплатил» за выбранный год —
    таблица гаражи × виды взноса с собственниками и их телефонами, чтобы
    обзвонить неплательщиков вручную. Рядом — неразнесённые зачисления из
    выписок: по кнопке у такого зачисления подсвечиваются гаражи, у
    которых долг по какому-то виду взноса (или итого за год) ровно равен
    его сумме — первые кандидаты, кому звонить и спрашивать, не они ли
    платили.
    """
    # Год — из query-параметра (селект на странице, обычный GET), иначе
    # последний год с начислениями — как у графика собираемости.
    flt = _fee_filter(by_garage=True)
    years = _dues_years(flt["fees"])
    year = request.args.get("year", type=int)
    if year not in years:
        year = years[-1] if years else dt.date.today().year

    own = data_scope()
    return render_template(
        "finance/dues_by_garage.html", scopes=own["scopes"], scope=own["scope"],
        years=years, summary=_dues_by_garage(year, own["garage_ids"], flt["fees"]), flt=flt,
        unmatched_lines=_unmatched_statement_credits(),
    )


@bp.route("/member-accounts/<int:account_id>")
@login_required
def member_account_detail(account_id):
    account = database.db_session.get(MemberAccount, account_id)
    if account is None:
        flash(_("Лицевой счёт не найден."), "danger")
        return redirect(url_for("persons.list_persons"))
    if not can_view_member_account(account):
        abort(403)

    # предыдущий/следующий счёт (по ID, как на странице гаража) —
    # рядовому члену показываем только его собственные счета (иначе
    # «Вперёд» почти наверняка выведет на чужой счёт и упрётся в 403 —
    # у member'а обычно 1-2 счёта на весь список, ID глобальный по всей
    # таблице); правлению/бухгалтеру/председателю — по всем счетам сразу,
    # как и на самой странице списка счетов, которую они видят целиком.
    nav_query = database.db_session.query(MemberAccount)
    if not is_board():
        nav_query = nav_query.filter(MemberAccount.person_id == g.user.person_id)
    prev_account = nav_query.filter(MemberAccount.id < account.id).order_by(MemberAccount.id.desc()).first()
    next_account = nav_query.filter(MemberAccount.id > account.id).order_by(MemberAccount.id).first()

    # Счета, на которые можно зачесть средства с этого (см.
    # transfer_member_account_funds) — того же человека или того же
    # гаража, не произвольные чужие счета.
    # garage_id может быть NULL (см. FeeType.per_garage=False) — "IS NULL"
    # в SQL совпал бы с ЛЮБЫМ другим счётом без гаража, в т.ч. чужим, а не
    # только с совладельцами ЭТОГО гаража, поэтому такое сравнение включаем
    # в условие, только когда есть реальный гараж для сравнения.
    same_target = [MemberAccount.person_id == account.person_id]
    if account.garage_id is not None:
        same_target.append(MemberAccount.garage_id == account.garage_id)
    transferable_accounts = (
        database.db_session.query(MemberAccount)
        .join(Person, MemberAccount.person_id == Person.id)
        .join(FeeType, MemberAccount.fee_type_id == FeeType.id)
        .filter(
            MemberAccount.id != account.id,
            or_(*same_target),
        )
        .order_by(MemberAccount.account_number)
        .all()
    )
    # Баланс каждого счёта-получателя — чтобы видеть в модалке зачёта, куда
    # реально уходят деньги, не открывая отдельно каждый счёт.
    transferable_balances = {t.id: _balance(t) for t in transferable_accounts}

    today = dt.date.today()
    can_gift = is_chairman() and gifts.can_gift_dues(account)
    return render_template(
        "finance/member_account_detail.html", account=account, balance=_balance(account),
        prev_account=prev_account, next_account=next_account, today=today,
        transferable_accounts=transferable_accounts, transferable_balances=transferable_balances,
        can_gift=can_gift,
        gift_left=gifts.gift_limit_left(account.person, today.year) if can_gift else None,
        gift_limit=gifts.GIFT_LIMIT,
        gift_budget_items=(database.db_session.query(BudgetItem).filter(BudgetItem.year == today.year)
                           .order_by(BudgetItem.position, BudgetItem.id).all() if can_gift else []),
    )


@bp.route("/member-accounts/<int:account_id>/number", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def update_member_account_number(account_id):
    account = database.db_session.get(MemberAccount, account_id)
    if account is None:
        abort(404)
    account.account_number = request.form["account_number"].strip()
    try:
        database.db_session.commit()
    except Exception:
        database.db_session.rollback()
        flash(_("Такой номер счёта уже используется."), "danger")
        return redirect(url_for("finance.member_account_detail", account_id=account.id))
    flash(_("Номер счёта обновлён."), "success")
    return redirect(url_for("finance.member_account_detail", account_id=account.id))


@bp.route("/member-accounts/<int:account_id>/number/default")
@roles_required(RoleEnum.BOARD)
def suggest_member_account_number(account_id):
    """
    Считает номер счёта «по умолчанию» — по той же формуле и с теми же
    настройками (AccountNumberSettings), что при автосоздании счёта и при
    массовом пересчёте (см. accounting.member_account_number/owner_index_for,
    finance._regenerate_account_numbers) — не выдумывает отдельное правило.
    Только СЧИТАЕТ и отдаёт JSON, ничего не сохраняет — кнопка «По
    умолчанию» на странице счёта просто подставляет результат в поле
    ввода, реальное сохранение по-прежнему идёт через обычную форму/роут
    update_member_account_number (там же и проверка на занятый номер) —
    председатель успевает посмотреть и поправить перед сохранением, а не
    сохраняет вслепую одним кликом.
    """
    account = database.db_session.get(MemberAccount, account_id)
    if account is None:
        abort(404)
    if not account.fee_type.type_code:
        return {
            "error": _("У вида взноса «{name}» нет кода для формулы номера — задайте номер вручную.")
            .format(name=account.fee_type.name),
        }
    if account.garage_id is None:
        # per_garage=False — счёт не привязан к гаражу (см. FeeType.per_garage),
        # своя формула номера без гаража и порядкового номера собственника.
        account_number = person_member_account_number(account.fee_type.type_code, account.person_id)
    else:
        owner_index = owner_index_for(account.garage_id, account.person_id)
        account_number = member_account_number(
            account.fee_type.type_code, account.garage_id, owner_index, account.fee_type.is_penalty,
        )
    return {"account_number": account_number}


@bp.route("/member-accounts/<int:account_id>/charges/add", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def add_member_charge(account_id):
    """
    Тоже вызывается через AJAX — с кнопки прямо в сводной таблице «Лицевые
    счета» на странице гаража/человека (см. garages/detail.html,
    persons/detail.html), не только с полноценной страницы счёта: заходить
    на отдельную страницу счёта ради одного начисления неудобно. Роут
    отдаёт JSON при заголовке X-Requested-With — тот же приём, что и в
    bank_sync.py (allocate_statement_line и т.п.); обычная форма (JS
    отключён, либо форма на самой странице счёта, см. её собственный
    JS-обработчик в member_account_detail.html — он намеренно шлёт fetch
    БЕЗ этого заголовка, чтобы получить не JSON, а обычный redirect+flash
    и подменить им #mainContent целиком) по-прежнему работает через
    redirect+flash.
    """
    is_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest"

    def respond(success: bool, message: str, **extra):
        if is_ajax:
            return {"success": success, "message": message, **extra}
        flash(message, "success" if success else "danger")
        return redirect(url_for("finance.member_account_detail", account_id=account_id))

    account = database.db_session.get(MemberAccount, account_id)
    if account is None:
        abort(404)
    f = request.form
    try:
        year = int(f["year"])
        amount = parse_decimal(f["amount"])
    except (KeyError, ValueError, InvalidOperation):
        return respond(False, _("Проверьте год и сумму начисления."))
    if amount <= 0:
        return respond(False, _("Сумма начисления должна быть больше нуля."))

    database.db_session.add(Charge(
        account_id=account.id, year=year, amount=amount, comment=f.get("comment") or None,
        created_on=dt.date.today(),
    ))
    database.db_session.flush()
    reallocate_member_charges(account)
    audit.record(
        "charge.create", entity_type="member_account", entity_id=account.id,
        summary=f"Начисление {audit.format_amount(amount)} на счёт {account.account_number} "
                f"({account.person.short_name}), {year} год",
    )
    database.db_session.commit()
    notifications.notify(
        notifications.user_for_person(account.person_id), "charge",
        "Начисление на ваш счёт",
        f"На счёт {account.account_number} начислено {fmt2(amount)} ₽ ({year} год).",
        url=notifications.path_for("finance.member_account_detail", account_id=account.id),
    )
    new_balance = _balance(account)
    return respond(
        True, _("Начисление добавлено."),
        balance=fmt2(new_balance), balance_negative=new_balance < 0,
    )


@bp.route("/member-accounts/<int:account_id>/charges/<int:charge_id>/edit", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def edit_member_charge(account_id, charge_id):
    """
    Правка уже проведённого начисления — например, когда массовое
    начисление (mass_charge) посчитало сумму по формуле, которая для
    части счетов (в частности, земельный налог по приватизированным
    гаражам за отдельные годы) не совпадает с правильным расчётом, и
    ошибку нужно исправить точечно, не откатывая всё начисление целиком.
    Разрешена правка любого начисления счёта, а не только последнего
    (в отличие от counterparties.edit_payment) — типичный случай здесь
    как раз в том, что ошибка вскрывается для начислений прошлых лет.
    """
    account = database.db_session.get(MemberAccount, account_id)
    if account is None:
        abort(404)
    charge = database.db_session.get(Charge, charge_id)
    if charge is None or charge.account_id != account.id:
        abort(404)

    f = request.form
    try:
        year = int(f["year"])
        amount = parse_decimal(f["amount"])
    except (KeyError, ValueError, InvalidOperation):
        flash(_("Проверьте год и сумму начисления."), "danger")
        return redirect(url_for("finance.member_account_detail", account_id=account.id))
    if amount <= 0:
        flash(_("Сумма начисления должна быть больше нуля."), "danger")
        return redirect(url_for("finance.member_account_detail", account_id=account.id))

    old_amount = charge.amount
    charge.year = year
    charge.amount = amount
    charge.comment = f.get("comment") or None
    database.db_session.flush()
    reallocate_member_charges(account)
    audit.record(
        "charge.edit", entity_type="member_account", entity_id=account.id,
        summary=f"Начисление на счёте {account.account_number} ({account.person.short_name}) изменено: "
                f"{audit.format_amount(old_amount)} → {audit.format_amount(amount)}, {year} год",
    )
    database.db_session.commit()
    flash(_("Начисление изменено."), "success")
    return redirect(url_for("finance.member_account_detail", account_id=account.id))


@bp.route("/member-accounts/<int:account_id>/charges/<int:charge_id>/delete", methods=["POST"])
@roles_required(RoleEnum.CHAIRMAN)
def delete_member_charge(account_id, charge_id):
    """
    Удаление ошибочно проведённого начисления. Уровень доступа — CHAIRMAN,
    как и у delete_member_payment (не is_board(), как у создания/правки) —
    удаление финансовой записи чувствительнее, чем правка суммы.

    Если это начисление — «источник» зачёта между счетами (см.
    transfer_member_account_funds/cancel_transfer, Payment.offset_charge_id
    ссылается именно на такое начисление) — прямое удаление здесь
    заблокировано: SET NULL на offset_charge_id молча оборвал бы связь, и
    платёж на другом счёте остался бы висеть, как будто он не имеет
    отношения к зачёту, а долг на этом счёте пропал бы без следа. Нужно
    использовать «Отменить зачёт» на платеже — она удаляет обе половины
    разом.
    """
    account = database.db_session.get(MemberAccount, account_id)
    if account is None:
        abort(404)
    charge = database.db_session.get(Charge, charge_id)
    if charge is None or charge.account_id != account.id:
        abort(404)
    linked_payment = database.db_session.query(Payment).filter_by(offset_charge_id=charge.id).first()
    if linked_payment is not None:
        flash(
            _("Это начисление — часть зачёта между счетами. Используйте «Отменить зачёт» на платеже "
              "(счёт {number}).").format(number=linked_payment.account.account_number if linked_payment.account else "?"),
            "danger",
        )
        return redirect(url_for("finance.member_account_detail", account_id=account.id))

    audit.record(
        "charge.delete", entity_type="member_account", entity_id=account.id,
        summary=f"Удалено начисление {audit.format_amount(charge.amount)} за {charge.year} год на счёте "
                f"{account.account_number} ({account.person.short_name})",
    )
    database.db_session.delete(charge)
    database.db_session.flush()
    reallocate_member_charges(account)
    database.db_session.commit()
    flash(_("Начисление удалено."), "success")
    return redirect(url_for("finance.member_account_detail", account_id=account.id))


@bp.route("/member-accounts/<int:account_id>/payments/add", methods=["POST"])
@login_required
def add_member_payment(account_id):
    """Та же AJAX-поддержка, что и у add_member_charge выше — см. её докстринг."""
    is_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest"

    def respond(success: bool, message: str, **extra):
        if is_ajax:
            return {"success": success, "message": message, **extra}
        flash(message, "success" if success else "danger")
        return redirect(url_for("finance.member_account_detail", account_id=account_id))

    account = database.db_session.get(MemberAccount, account_id)
    if account is None:
        abort(404)
    if not is_board():
        abort(403)
    f = request.form
    try:
        date = dt.date.fromisoformat(f["date"])
    except (KeyError, ValueError):
        return respond(False, _("Проверьте дату платежа."))

    amount_raw = (f.get("amount") or "").strip()
    if amount_raw:
        try:
            amount = parse_decimal(amount_raw)
        except InvalidOperation:
            return respond(False, _("Проверьте сумму платежа."))
    else:
        # Пустое поле — закрыть текущий долг полностью (см. placeholder в
        # форме, показывающий именно эту сумму); если долга нет, пустое
        # поле ничего не означает — сумму нужно указать явно.
        current_balance = _balance(account)
        if current_balance >= 0:
            return respond(False, _("Укажите сумму платежа — на счёте нет долга, чтобы закрыть его пустым полем."))
        amount = -current_balance
    if amount <= 0:
        return respond(False, _("Сумма платежа должна быть больше нуля."))

    # Номер Л/С — всегда первым в комментарии (не только когда правление
    # что-то дописало вручную): удобно искать/сверять платежи по счёту
    # позже — в журнале аудита, в выгрузках, в поиске по комментарию.
    raw_comment = (f.get("comment") or "").strip()
    comment = f"Л/С {account.account_number}" + (f": {raw_comment}" if raw_comment else "")
    database.db_session.add(Payment(
        account_id=account.id, date=date, amount=amount, comment=comment,
    ))
    database.db_session.flush()
    reallocate_member_charges(account)
    audit.record(
        "payment.create", entity_type="member_account", entity_id=account.id,
        summary=f"Платёж {audit.format_amount(amount)} на счёт {account.account_number} "
                f"({account.person.short_name}) от {audit.format_date(date)}",
    )
    database.db_session.commit()
    notifications.notify(
        notifications.user_for_person(account.person_id), "payment",
        "Платёж зачтён на ваш счёт",
        f"На счёт {account.account_number} зачтён платёж {fmt2(amount)} ₽ от {format_date(date)}.",
        url=notifications.path_for("finance.member_account_detail", account_id=account.id),
    )
    new_balance = _balance(account)
    return respond(
        True, _("Платёж зарегистрирован."),
        balance=fmt2(new_balance), balance_negative=new_balance < 0,
    )


@bp.route("/persons/<int:person_id>/pay-debt", methods=["POST"])
@login_required
def pay_person_debt(person_id):
    """Оплата долга человека одной суммой — по счетам её раскладывает
    app/debt_payment.py. Доступ — как у платежа за электроэнергию."""
    if not is_privileged():
        abort(403)
    person = database.db_session.get(Person, person_id)
    if person is None:
        abort(404)
    from . import debt_payment
    back = redirect(url_for("persons.detail", person_id=person.id))
    try:
        date = dt.date.fromisoformat(request.form.get("date") or "")
    except ValueError:
        flash(_("Проверьте дату платежа."), "danger")
        return back
    try:
        amount = parse_decimal(request.form.get("amount") or "")
    except InvalidOperation:
        flash(_("Проверьте сумму платежа."), "danger")
        return back
    try:
        rows = debt_payment.pay(person, amount, date, request.form.get("comment") or "")
    except debt_payment.DebtPaymentError as e:
        database.db_session.rollback()
        flash(str(e), "danger")
        return back
    database.db_session.commit()
    listed = "; ".join(f"{r['label']} — {fmt2(r['amount'])} ₽" for r in rows)
    notifications.notify(
        notifications.user_for_person(person.id), "payment", "Платёж зачтён на ваши счета",
        f"Зачтён платёж {fmt2(amount)} ₽ от {format_date(date)}: {listed}.",
        url=notifications.path_for("persons.detail", person_id=person.id),
    )
    flash(_("Платёж зарегистрирован.") + " " + listed, "success")
    return back


@bp.route("/member-accounts/<int:account_id>/payments/<int:payment_id>/edit", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def edit_member_payment(account_id, payment_id):
    """Правка внесённого платежа (app/payment_edit.py) — доступ как у правки начисления."""
    account = database.db_session.get(MemberAccount, account_id)
    payment = database.db_session.get(Payment, payment_id)
    if account is None or payment is None or payment.account_id != account.id:
        abort(404)
    error, change = payment_edit.apply(payment, request.form)
    if error:
        flash(error, "danger")
        return redirect(url_for("finance.member_account_detail", account_id=account.id))
    database.db_session.flush()
    reallocate_member_charges(account)
    audit.record(
        "payment.edit", entity_type="member_account", entity_id=account.id,
        summary=f"Платёж на счёте {account.account_number} ({account.person.short_name}) изменён: {change}",
    )
    database.db_session.commit()
    flash(_("Платёж изменён."), "success")
    return redirect(url_for("finance.member_account_detail", account_id=account.id))


@bp.route("/member-accounts/<int:account_id>/payments/<int:payment_id>/delete", methods=["POST"])
@roles_required(RoleEnum.CHAIRMAN)
def delete_member_payment(account_id, payment_id):
    """
    Удаление ошибочно/задвоенно внесённого платежа. Если платёж был
    сопоставлен со строкой банковской выписки или записью реестра платежей
    (BankStatementLine.matched_payment_id / PaymentRegistryEntry.
    matched_payment_id, оба ondelete="SET NULL") — при удалении эта ссылка
    сама обнулится (внешние ключи в проекте включены на каждое соединение,
    см. app/database.py), сама строка выписки/реестра останется, но
    вернётся в статус «не разнесён» и будет доступна для повторного
    разнесения.
    """
    account = database.db_session.get(MemberAccount, account_id)
    if account is None:
        abort(404)
    payment = database.db_session.get(Payment, payment_id)
    if payment is None or payment.account_id != account.id:
        abort(404)
    if payment.offset_charge_id is not None:
        # Платёж — одна из двух половин зачёта между счетами (см.
        # transfer_member_account_funds); обычное удаление стёрло бы только
        # эту половину, оставив начисление на счёте-источнике висеть без
        # соответствующего платежа — деньги "терялись" бы для владельца
        # того счёта. Нужна cancel_transfer, которая отменяет обе половины.
        flash(_("Этот платёж — часть зачёта между счетами. Используйте «Отменить зачёт»."), "danger")
        return redirect(url_for("finance.member_account_detail", account_id=account.id))
    if payment.gift_expense_id is not None:
        flash(_("Этот платёж — подарок в счёт взносов. Используйте «Отменить подарок»."), "danger")
        return redirect(url_for("finance.member_account_detail", account_id=account.id))
    if payment.offset_settlement_id is not None:
        flash(_("Этот платёж — часть зачёта встречных требований. Используйте «Отменить зачёт»."), "danger")
        return redirect(url_for("finance.member_account_detail", account_id=account.id))

    audit.record(
        "payment.delete", entity_type="member_account", entity_id=account.id,
        summary=f"Удалён платёж {audit.format_amount(payment.amount)} от {audit.format_date(payment.date)} "
                f"на счёте {account.account_number} ({account.person.short_name})",
    )
    database.db_session.delete(payment)
    database.db_session.flush()
    reallocate_member_charges(account)
    database.db_session.commit()
    flash(_("Платёж удалён."), "success")
    return redirect(url_for("finance.member_account_detail", account_id=account.id))


@bp.route("/member-accounts/<int:account_id>/payments/<int:payment_id>/cancel-transfer", methods=["POST"])
@roles_required(RoleEnum.CHAIRMAN)
def cancel_transfer(account_id, payment_id):
    """
    Отменяет зачёт между счетами целиком — удаляет и платёж (эта функция
    вызывается со счёта-получателя), и парное начисление на счёте-
    источнике (Payment.offset_charge_id, см. transfer_member_account_funds
    и её докстринг), пересчитывая FIFO-разнесение на обоих счетах. Именно
    поэтому это отдельное действие, а не обычное «Удалить платёж» —
    удаление только одной половины оставило бы деньги фактически
    списанными у владельца счёта-источника без следа.
    """
    target = database.db_session.get(MemberAccount, account_id)
    if target is None:
        abort(404)
    payment = database.db_session.get(Payment, payment_id)
    if payment is None or payment.account_id != target.id:
        abort(404)
    if payment.offset_charge_id is None:
        flash(_("Этот платёж не является частью зачёта между счетами."), "danger")
        return redirect(url_for("finance.member_account_detail", account_id=target.id))

    charge = database.db_session.get(Charge, payment.offset_charge_id)
    source = database.db_session.get(MemberAccount, charge.account_id) if charge else None

    audit.record(
        "member_account.transfer_cancel", entity_type="member_account", entity_id=target.id,
        summary=(
            f"Отменён зачёт {audit.format_amount(payment.amount)} на счёт {target.account_number} "
            f"({target.person.short_name})"
            + (f" со счёта {source.account_number} ({source.person.short_name})" if source else "")
        ),
    )
    database.db_session.delete(payment)
    if charge is not None:
        database.db_session.delete(charge)
    database.db_session.flush()
    reallocate_member_charges(target)
    if source is not None:
        reallocate_member_charges(source)
    database.db_session.commit()
    flash(_("Зачёт отменён — обе стороны возвращены к исходному состоянию."), "success")
    return redirect(url_for("finance.member_account_detail", account_id=target.id))


# ---------------------------------------------------------------------------
# Подарок освобождением от уплаты взносов (см. app/gifts.py) — поощрение
# активного члена по решению правления, до 4000 ₽ на человека за год.
# Только председатель: заводит расход кооператива.
# ---------------------------------------------------------------------------

@bp.route("/member-accounts/<int:account_id>/gift", methods=["POST"])
@roles_required(RoleEnum.CHAIRMAN)
def add_dues_gift(account_id):
    account = database.db_session.get(MemberAccount, account_id)
    if account is None:
        abort(404)
    f = request.form
    try:
        date = dt.date.fromisoformat(f.get("date") or "")
    except ValueError:
        date = dt.date.today()
    try:
        amount = parse_decimal(f.get("amount") or "")
    except (ValueError, InvalidOperation):
        amount = None
    budget_item = database.db_session.get(BudgetItem, f.get("budget_item_id", type=int)) if f.get("budget_item_id") else None
    try:
        payment = gifts.create_dues_gift(account, date, amount, f.get("decision"), budget_item)
    except gifts.GiftError as exc:
        database.db_session.rollback()
        flash(str(exc), "danger")
        return redirect(url_for("finance.member_account_detail", account_id=account.id))
    audit.record(
        "member_account.gift", entity_type="member_account", entity_id=account.id,
        summary=f"Подарок {audit.format_amount(payment.amount)} в счёт взносов на счёте {account.account_number} "
                f"({account.person.short_name}): {f.get('decision', '').strip()}",
    )
    database.db_session.commit()
    flash(_("Подарок оформлен: взнос погашен, расход «Поощрения» записан."), "success")
    return redirect(url_for("finance.member_account_detail", account_id=account.id))


@bp.route("/member-accounts/<int:account_id>/payments/<int:payment_id>/cancel-gift", methods=["POST"])
@roles_required(RoleEnum.CHAIRMAN)
def cancel_dues_gift(account_id, payment_id):
    account = database.db_session.get(MemberAccount, account_id)
    payment = database.db_session.get(Payment, payment_id)
    if account is None or payment is None or payment.account_id != account.id:
        abort(404)
    if payment.gift_expense_id is None:
        flash(_("Этот платёж не является подарком в счёт взносов."), "danger")
        return redirect(url_for("finance.member_account_detail", account_id=account.id))
    audit.record(
        "member_account.gift_cancel", entity_type="member_account", entity_id=account.id,
        summary=f"Отменён подарок {audit.format_amount(payment.amount)} в счёт взносов на счёте "
                f"{account.account_number} ({account.person.short_name})",
    )
    gifts.cancel_dues_gift(payment)
    database.db_session.commit()
    flash(_("Подарок отменён: взнос снова к оплате, расход удалён."), "success")
    return redirect(url_for("finance.member_account_detail", account_id=account.id))


# ---------------------------------------------------------------------------
# Зачёт встречных требований (см. app/offsets.py): кооператив должен
# человеку, человек — кооперативу; долги гасятся друг другом, без денег.
# Председатель или бухгалтер.
# ---------------------------------------------------------------------------

@bp.route("/persons/<int:person_id>/offset", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def create_offset(person_id):
    if not is_privileged():
        abort(403)
    person = database.db_session.get(Person, person_id)
    if person is None:
        abort(404)
    f = request.form
    back = redirect(url_for("persons.detail", person_id=person.id))
    counterparty = database.db_session.get(Counterparty, f.get("counterparty_id", type=int) or 0)
    try:
        date = dt.date.fromisoformat(f.get("date") or "")
    except ValueError:
        date = dt.date.today()
    items = []
    for row in offsets.debts(person):
        raw = (f.get(f"amount-{row['key']}") or "").strip()
        if not raw:
            continue
        try:
            items.append((row["target"], parse_decimal(raw)))
        except (ValueError, InvalidOperation):
            flash(_("Проверьте сумму по счёту {number}.").format(number=row["number"]), "danger")
            return back
    if counterparty is None:
        flash(_("Кооператив сейчас ничего не должен {name}.").format(name=person.short_name), "danger")
        return back
    try:
        settlement = offsets.create_offset(person, counterparty, date, items, f.get("basis"))
    except offsets.OffsetError as exc:
        database.db_session.rollback()
        flash(str(exc), "danger")
        return back
    parts = ", ".join(
        f"{p.account.account_number if p.account else p.garage.account.account_number} — {audit.format_amount(p.amount)}"
        for p in settlement.offset_payments)
    basis = (f.get("basis") or "").strip()
    audit.record(
        "person.offset", entity_type="person", entity_id=person.id,
        summary=f"Зачёт встречных требований с {person.short_name} на {audit.format_amount(settlement.amount)} "
                f"от {audit.format_date(settlement.date)}: {parts}" + (f" ({basis})" if basis else ""),
    )
    database.db_session.commit()
    flash(_("Зачёт проведён: долги {name} погашены на {amount} ₽, долг кооператива перед ним уменьшен на столько же.").format(
        name=person.short_name, amount=fmt2(settlement.amount)), "success")
    return back


@bp.route("/offsets/<int:settlement_id>/cancel", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def cancel_offset(settlement_id):
    if not is_privileged():
        abort(403)
    settlement = database.db_session.get(CounterpartyPayment, settlement_id)
    if settlement is None or not offsets.is_offset_settlement(settlement):
        abort(404)
    payer = next((p.payer for p in settlement.offset_payments if p.payer is not None), None)
    audit.record(
        "person.offset_cancel", entity_type="person", entity_id=payer.id if payer else None,
        summary=f"Отменён зачёт встречных требований на {audit.format_amount(settlement.amount)} "
                f"от {audit.format_date(settlement.date)} ({settlement.counterparty.name})",
    )
    offsets.cancel_offset(settlement)
    database.db_session.commit()
    flash(_("Зачёт отменён: долги снова к оплате, долг кооператива восстановлен."), "success")
    next_url = request.form.get("next") or ""
    if next_url.startswith("/") and not next_url.startswith("//"):
        return redirect(next_url)
    return redirect(url_for("persons.detail", person_id=payer.id) if payer else url_for("year_report.view"))


# ---------------------------------------------------------------------------
# Зачёт средств между лицевыми счетами — для исправления ошибочного
# разнесения платежа (зачислили не на тот вид взноса) или когда один
# человек по факту заплатил за другого. Разрешено только между счетами
# ОДНОГО И ТОГО ЖЕ человека или ОДНОГО И ТОГО ЖЕ гаража — не между
# произвольными людьми, чтобы кнопкой нельзя было случайно перевести
# деньги постороннему. Уровень доступа — is_board(), как у «Начислить»/
# «Зарегистрировать платёж» (не is_privileged(), как у списания пени: тут
# кооператив ничего не теряет, просто исправляется бухгалтерская запись).
# ---------------------------------------------------------------------------

@bp.route("/member-accounts/<int:account_id>/transfer", methods=["POST"])
@login_required
def transfer_member_account_funds(account_id):
    source = database.db_session.get(MemberAccount, account_id)
    if source is None:
        abort(404)
    if not is_board():
        abort(403)

    f = request.form
    try:
        target_id = int(f["target_account_id"])
        amount = parse_decimal(f["amount"])
    except (KeyError, ValueError, InvalidOperation):
        flash(_("Проверьте выбранный счёт и сумму."), "danger")
        return redirect(url_for("finance.member_account_detail", account_id=source.id))
    if amount <= 0:
        flash(_("Сумма зачёта должна быть больше нуля."), "danger")
        return redirect(url_for("finance.member_account_detail", account_id=source.id))

    target = database.db_session.get(MemberAccount, target_id)
    if target is None or target.id == source.id:
        flash(_("Выберите другой счёт для зачёта."), "danger")
        return redirect(url_for("finance.member_account_detail", account_id=source.id))
    if target.person_id != source.person_id and target.garage_id != source.garage_id:
        flash(_("Зачёт возможен только между счетами одного человека или одного гаража."), "danger")
        return redirect(url_for("finance.member_account_detail", account_id=source.id))

    reason = (f.get("reason") or "").strip()
    today = dt.date.today()
    if reason:
        source_comment = _("Зачёт на счёт {number} ({name}): {reason}").format(
            number=target.account_number, name=target.person.short_name, reason=reason)
        target_comment = _("Зачёт со счёта {number} ({name}): {reason}").format(
            number=source.account_number, name=source.person.short_name, reason=reason)
    else:
        source_comment = _("Зачёт на счёт {number} ({name})").format(
            number=target.account_number, name=target.person.short_name)
        target_comment = _("Зачёт со счёта {number} ({name})").format(
            number=source.account_number, name=source.person.short_name)

    source_charge = Charge(
        account_id=source.id, year=today.year, amount=amount,
        related_person_id=target.person_id, comment=source_comment,
    )
    database.db_session.add(source_charge)
    database.db_session.flush()  # нужен source_charge.id для offset_charge_id ниже
    database.db_session.add(Payment(
        account_id=target.id, date=today, amount=amount,
        related_person_id=source.person_id, comment=target_comment,
        offset_charge_id=source_charge.id,
    ))
    database.db_session.flush()
    reallocate_member_charges(source)
    reallocate_member_charges(target)
    audit.record(
        "member_account.transfer", entity_type="member_account", entity_id=source.id,
        summary=(
            f"Зачёт {audit.format_amount(amount)} со счёта {source.account_number} ({source.person.short_name}) "
            f"на счёт {target.account_number} ({target.person.short_name})"
        ) + (f": {reason}" if reason else ""),
    )
    database.db_session.commit()
    notifications.notify(
        notifications.user_for_person(target.person_id), "payment",
        "Платёж зачтён на ваш счёт",
        f"На счёт {target.account_number} зачтено {fmt2(amount)} ₽ (зачёт со счёта {source.account_number}).",
        url=notifications.path_for("finance.member_account_detail", account_id=target.id),
    )
    flash(_("Зачёт выполнен."), "success")
    return redirect(url_for("finance.member_account_detail", account_id=source.id))


# ---------------------------------------------------------------------------
# Списание пени — для случаев, когда кооператив отказывается от взыскания
# (мировое соглашение, добровольный отказ от претензий и т.п.). Только
# председатель и бухгалтер (is_privileged() — не is_board(): рядовому члену
# правления прощать долги не положено); только для счетов вида взноса
# «пеня» — списание обычных взносов/налога этой кнопкой не делается,
# отдельный сценарий, не то, о чём просили.
# ---------------------------------------------------------------------------

def _write_off_penalty_account(account: MemberAccount, reason: str) -> Decimal | None:
    """Погашающий платёж на всю непогашенную пеню счёта — общая часть между
    write_off_penalty (один счёт, со страницы счёта) и
    write_off_person_penalties (сразу все пенные счета человека, со страницы
    персоны). Не коммитит — вызывающий делает это сам, обычно после цикла по
    нескольким счетам. Возвращает списанную сумму или None, если счёт не
    «пеня» либо непогашенной пени на нём нет (вызывающий сам решает, что
    в этом случае показать пользователю)."""
    if not account.fee_type.is_penalty:
        return None
    current_balance = _balance(account)
    if current_balance >= 0:
        return None

    amount = -current_balance
    database.db_session.add(Payment(
        account_id=account.id, date=dt.date.today(), amount=amount,
        comment=_("Списание пени: {reason}").format(reason=reason),
    ))
    database.db_session.flush()
    reallocate_member_charges(account)
    audit.record(
        "penalty.write_off", entity_type="member_account", entity_id=account.id,
        summary=f"Списана пеня {audit.format_amount(amount)} на счёте {account.account_number} "
                f"({account.person.short_name}): {reason}",
    )
    return amount


@bp.route("/member-accounts/<int:account_id>/write-off-penalty", methods=["POST"])
@login_required
def write_off_penalty(account_id):
    account = database.db_session.get(MemberAccount, account_id)
    if account is None:
        abort(404)
    if not is_privileged():
        abort(403)
    if not account.fee_type.is_penalty:
        flash(_("Списание доступно только для счетов пени."), "danger")
        return redirect(url_for("finance.member_account_detail", account_id=account.id))

    reason = (request.form.get("reason") or "").strip()
    if not reason:
        flash(_("Укажите причину списания (мировое соглашение, отказ от взыскания и т.п.)."), "danger")
        return redirect(url_for("finance.member_account_detail", account_id=account.id))

    amount = _write_off_penalty_account(account, reason)
    if amount is None:
        flash(_("По этому счёту нет непогашенной пени — списывать нечего."), "warning")
        return redirect(url_for("finance.member_account_detail", account_id=account.id))

    database.db_session.commit()
    flash(_("Пеня списана."), "success")
    return redirect(url_for("finance.member_account_detail", account_id=account.id))


# ---------------------------------------------------------------------------
# Те же два действия (списать/удалить пеню), но сразу по НЕСКОЛЬКИМ пенным
# счетам одним нажатием — кнопка «Пеня» рядом с таблицей, а не по одному на
# каждой карточке счёта. Два места, где она есть: карточка персоны
# (persons/detail.html — только счета этого человека) и общий список
# лицевых счетов (finance/member_accounts.html — вообще все пенные счета
# кооператива, самая широкая версия действия). Логика/уровни доступа
# совпадают с одиночными действиями выше (write_off_penalty) и с
# delete_member_charge — просто применены в цикле; общее ядро цикла
# вынесено в _write_off_penalties_bulk/_delete_penalties_bulk ниже, чтобы
# не дублировать между «по одному человеку» и «по всем счетам».
# ---------------------------------------------------------------------------

def _penalty_accounts_query():
    return (
        database.db_session.query(MemberAccount)
        .join(FeeType, MemberAccount.fee_type_id == FeeType.id)
        .filter(FeeType.is_penalty.is_(True))
    )


def _write_off_penalties_bulk(accounts: list[MemberAccount], reason: str) -> tuple[int, Decimal]:
    """Гасит непогашенную пеню по каждому счёту из accounts (см.
    _write_off_penalty_account), не коммитит — вызывающий коммитит сам.
    Возвращает (число счетов, на которые реально что-то списали, суммарно
    списанное)."""
    total = Decimal("0")
    written_off = 0
    for account in accounts:
        amount = _write_off_penalty_account(account, reason)
        if amount is not None:
            total += amount
            written_off += 1
    return written_off, total


def _delete_penalties_bulk(accounts: list[MemberAccount]) -> tuple[int, int]:
    """Удаляет все начисления пени по каждому счёту из accounts, не коммитит.
    Возвращает (удалено начислений, пропущено — начисление оказалось
    источником зачёта между счетами, см. delete_member_charge)."""
    deleted = 0
    skipped = 0
    for account in accounts:
        charges = list(account.charges)
        if not charges:
            continue
        touched = False
        for charge in charges:
            # Как и в delete_member_charge — начисление-источник зачёта между
            # счетами трогать нельзя, связь рвётся только через
            # «Отменить зачёт» на платеже. Для пенных счетов это в
            # действительности не встречается (зачёт заводится между
            # обычными счетами), но проверка на всякий случай — дешёвая и
            # предотвращает молчаливую порчу данных, если это когда-то
            # изменится.
            if database.db_session.query(Payment).filter_by(offset_charge_id=charge.id).first() is not None:
                skipped += 1
                continue
            database.db_session.delete(charge)
            deleted += 1
            touched = True
        if touched:
            database.db_session.flush()
            # account.charges уже был загружен в память строкой выше
            # (charges = list(account.charges)) — сам по себе flush() не
            # обновляет эту закешированную коллекцию, она по-прежнему
            # содержит только что удалённые объекты. reallocate_member_charges
            # читает именно account.charges — без expire() он попытался бы
            # разнести платежи по уже удалённым начислениям и упал бы на
            # внешнем ключе (IntegrityError на INSERT INTO charge_allocation).
            database.db_session.expire(account, ["charges"])
            reallocate_member_charges(account)
    return deleted, skipped


@bp.route("/persons/<int:person_id>/write-off-penalties", methods=["POST"])
@login_required
def write_off_person_penalties(person_id):
    person = database.db_session.get(Person, person_id)
    if person is None:
        abort(404)
    if not is_privileged():
        abort(403)

    reason = (request.form.get("reason") or "").strip()
    if not reason:
        flash(_("Укажите причину списания (мировое соглашение, отказ от взыскания и т.п.)."), "danger")
        return redirect(url_for("persons.detail", person_id=person.id))

    accounts = _penalty_accounts_query().filter(MemberAccount.person_id == person.id).all()
    written_off, total = _write_off_penalties_bulk(accounts, reason)
    if written_off == 0:
        flash(_("Непогашенной пени не найдено — списывать нечего."), "warning")
        return redirect(url_for("persons.detail", person_id=person.id))

    database.db_session.commit()
    flash(_("Списана пеня по {n} счетам на сумму {total} ₽.", n=written_off, total=total), "success")
    return redirect(url_for("persons.detail", person_id=person.id))


@bp.route("/persons/<int:person_id>/delete-penalties", methods=["POST"])
@admin_required
def delete_person_penalties(person_id):
    person = database.db_session.get(Person, person_id)
    if person is None:
        abort(404)

    accounts = _penalty_accounts_query().filter(MemberAccount.person_id == person.id).all()
    deleted, skipped = _delete_penalties_bulk(accounts)
    if deleted == 0:
        flash(_("Начисленной пени не найдено — удалять нечего."), "warning")
        return redirect(url_for("persons.detail", person_id=person.id))

    audit.record(
        "penalty.delete_all", entity_type="person", entity_id=person.id,
        summary=f"Удалено начислений пени: {deleted} — {person.short_name}",
    )
    database.db_session.commit()
    msg = _("Удалено начислений пени: {n}.", n=deleted)
    if skipped:
        msg += " " + _("Пропущено (часть зачёта между счетами): {n}.", n=skipped)
    flash(msg, "success")
    return redirect(url_for("persons.detail", person_id=person.id))


@bp.route("/member-accounts/write-off-penalties", methods=["POST"])
@login_required
def write_off_all_penalties():
    """Как write_off_person_penalties, но без фильтра по человеку — сразу по
    ВСЕМ пенным счетам кооператива. Кнопка на странице «Пеня»
    (finance/penalty.html)."""
    if not is_privileged():
        abort(403)

    reason = (request.form.get("reason") or "").strip()
    if not reason:
        flash(_("Укажите причину списания (мировое соглашение, отказ от взыскания и т.п.)."), "danger")
        return redirect(url_for("penalty.view"))

    accounts = _penalty_accounts_query().all()
    written_off, total = _write_off_penalties_bulk(accounts, reason)
    if written_off == 0:
        flash(_("Непогашенной пени не найдено — списывать нечего."), "warning")
        return redirect(url_for("penalty.view"))

    database.db_session.commit()
    flash(_("Списана пеня по {n} счетам на сумму {total} ₽.", n=written_off, total=total), "success")
    return redirect(url_for("penalty.view"))


@bp.route("/member-accounts/delete-penalties", methods=["POST"])
@admin_required
def delete_all_penalties():
    """Как delete_person_penalties, но без фильтра по человеку — сразу по ВСЕМ
    пенным счетам кооператива."""
    accounts = _penalty_accounts_query().all()
    deleted, skipped = _delete_penalties_bulk(accounts)
    if deleted == 0:
        flash(_("Начисленной пени не найдено — удалять нечего."), "warning")
        return redirect(url_for("penalty.view"))

    audit.record(
        "penalty.delete_all", entity_type="cooperative",
        summary=f"Удалено начислений пени (по всем счетам кооператива): {deleted}",
    )
    database.db_session.commit()
    msg = _("Удалено начислений пени: {n}.", n=deleted)
    if skipped:
        msg += " " + _("Пропущено (часть зачёта между счетами): {n}.", n=skipped)
    flash(msg, "success")
    return redirect(url_for("penalty.view"))


@bp.route("/member-accounts/new", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def create_member_account():
    f = request.form
    person_id = int(f["person_id"])
    garage_id = int(f["garage_id"])
    fee_type_id = int(f["fee_type_id"])

    fee_type_check = database.db_session.get(FeeType, fee_type_id)
    if fee_type_check is None or not fee_type_check.per_garage:
        # per_garage=False — счёт этого вида один на человека, без привязки
        # к гаражу (см. FeeType.per_garage), заводится автоматически
        # (accounting.ensure_personal_member_accounts) — эта форма всегда
        # с конкретным гаражом, для таких видов взноса не годится (и не
        # должна предлагаться в выпадающем списке, см. persons.detail).
        flash(_("Этот вид взноса не привязан к гаражу — отдельный счёт заводится автоматически."), "danger")
        return redirect(url_for("persons.detail", person_id=person_id))

    existing = database.db_session.query(MemberAccount).filter_by(
        person_id=person_id, garage_id=garage_id, fee_type_id=fee_type_id, is_archived=False,
    ).first()
    if existing:
        flash(_("Такой счёт уже существует."), "warning")
        return redirect(url_for("finance.member_account_detail", account_id=existing.id))

    account_number = (f.get("account_number") or "").strip()
    if not account_number:
        garage = database.db_session.get(Garage, garage_id)
        fee_type = database.db_session.get(FeeType, fee_type_id)
        if not fee_type.type_code:
            flash(_("У этого вида взноса нет кода счёта — укажите номер счёта вручную."), "danger")
            return redirect(url_for("persons.detail", person_id=person_id))
        owner_index = owner_index_for(garage_id, person_id)
        account_number = member_account_number(fee_type.type_code, garage.id, owner_index, fee_type.is_penalty)

    account = MemberAccount(
        person_id=person_id, garage_id=garage_id, fee_type_id=fee_type_id, account_number=account_number,
    )
    database.db_session.add(account)
    database.db_session.flush()
    audit.record(
        "member_account.create", entity_type="member_account", entity_id=account.id,
        summary=f"Создан счёт {account.account_number} ({account.person.short_name}, "
                f"гараж {account.garage.number}, {account.fee_type.name})",
    )
    try:
        database.db_session.commit()
    except Exception:
        database.db_session.rollback()
        flash(_("Такой номер счёта уже используется."), "danger")
        return redirect(url_for("persons.detail", person_id=person_id))
    flash(_("Счёт создан."), "success")
    return redirect(url_for("finance.member_account_detail", account_id=account.id))


@bp.route("/member-accounts/<int:account_id>/delete", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def delete_member_account(account_id):
    account = database.db_session.get(MemberAccount, account_id)
    if account is None:
        abort(404)
    garage_label = f"гараж {account.garage.number}, " if account.garage else ""
    audit.record(
        "member_account.delete", entity_type="member_account", entity_id=account.id,
        summary=f"Удалён счёт {account.account_number} ({account.person.short_name}, "
                f"{garage_label}{account.fee_type.name})",
    )
    # Подарки в счёт взносов — вместе с их расходом «Поощрения» (иначе
    # расход остался бы без погашенного им взноса и занимал бы лимит).
    for payment in [p for p in account.payments if p.gift_expense_id is not None]:
        gifts.cancel_dues_gift(payment)
    # Зачёт встречных требований — доля этого счёта убирается из зачёта
    # (иначе долг кооператива перед человеком остался бы погашенным впустую).
    for payment in [p for p in account.payments if p.offset_settlement_id is not None]:
        offsets.drop_offset_payment(payment)
    database.db_session.expire(account)  # коллекции платежей/разнесений устарели после удаления
    person_id = account.person_id
    database.db_session.delete(account)
    database.db_session.commit()
    flash(_("Счёт удалён."), "success")
    return redirect(url_for("persons.detail", person_id=person_id))


# ---------------------------------------------------------------------------
# Формат номеров лицевых счетов
# ---------------------------------------------------------------------------

def _regenerate_account_numbers(settings, scope: str | int | None = None) -> tuple[int, int]:
    """
    Пересчитывает номера существующих счетов под текущие настройки формата.
    Меняет только те, что реально отличаются, и только если новый номер
    не конфликтует с уже занятым. Возвращает (изменено, не удалось из-за конфликта).

    scope — какие счета трогать:
      None          — вообще все (вызывается с чекбоксом "Пересчитать
                      существующие" на форме настроек формата, сразу все
                      виды разом);
      "electricity" — только счета на электричество (PersonalAccount);
      int           — только счета одного вида взноса (MemberAccount.fee_type_id).
    Оба последних — отдельные кнопки "Переименовать по формату" на каждый
    вид счёта (см. account_format_regenerate) — полезно, когда конкретный
    вид был когда-то заведён не по формуле (ручной ввод, импорт), а
    остальные виды уже в порядке и трогать их незачем.
    """
    changed = 0
    failed = 0

    if scope is None or scope == "electricity":
        for account in database.db_session.query(PersonalAccount).join(Garage).all():
            new_number = electricity_account_number(account.garage.id, settings)
            if new_number == account.account_number:
                continue
            conflict = database.db_session.query(PersonalAccount).filter(
                PersonalAccount.account_number == new_number, PersonalAccount.id != account.id
            ).first()
            if conflict:
                failed += 1
                continue
            account.account_number = new_number
            changed += 1

    if scope == "electricity":
        return changed, failed

    # индекс собственника по каждому гаражу (порядок по id владения) — нужен для номера счёта члена
    owner_index_by_garage_person = {}
    for garage in database.db_session.query(Garage).all():
        ownerships = (
            database.db_session.query(GarageOwnership)
            .filter_by(garage_id=garage.id)
            .order_by(GarageOwnership.id)
            .all()
        )
        for idx, o in enumerate(ownerships):
            owner_index_by_garage_person[(garage.id, o.person_id)] = idx

    member_query = database.db_session.query(MemberAccount)
    if isinstance(scope, int):
        member_query = member_query.filter(MemberAccount.fee_type_id == scope)
    for account in member_query.all():
        if not account.fee_type.type_code:
            continue  # у ручных счетов без кода вида — номер не трогаем
        if account.garage_id is None:
            # per_garage=False — без гаража и без порядкового номера собственника.
            new_number = person_member_account_number(account.fee_type.type_code, account.person_id, settings)
        else:
            owner_index = owner_index_by_garage_person.get((account.garage_id, account.person_id), 0)
            new_number = member_account_number(
                account.fee_type.type_code, account.garage_id, owner_index, account.fee_type.is_penalty, settings,
            )
        if new_number == account.account_number:
            continue
        conflict = database.db_session.query(MemberAccount).filter(
            MemberAccount.account_number == new_number, MemberAccount.id != account.id
        ).first()
        if conflict:
            failed += 1
            continue
        account.account_number = new_number
        changed += 1

    return changed, failed


def _backfill_member_accounts(fee_type: FeeType) -> tuple[int, int]:
    """
    Заводит недостающие счета вида взноса fee_type ВСЕМ текущим
    собственникам гаражей — тем же способом, каким это происходит
    автоматически при добавлении НОВОГО собственника (см.
    garages._ensure_member_accounts/accounting.ensure_personal_member_accounts),
    но задним числом. Нужно, когда вид взноса завели (или ему только что
    задали код счёта, см. account_format_update_fee_types) ПОЗЖЕ, чем
    появилась основная масса владений — уже действующим собственникам
    счёт сам не появится, только тем, кого добавят впредь. Пример из
    жизни — «Целевой взнос»: завели не при первом запуске, а по ходу
    работы кооператива, когда владельцев уже много.

    per_garage=True — по одному счёту на каждую пару (гараж, собственник);
    per_garage=False — по одному счёту на человека, без разбивки по
    гаражам (как и в формуле номера, см. person_member_account_number).
    Возвращает (заведено, не удалось из-за конфликта номера — на
    практике не должно происходить, формула та же, что и у остальных
    счетов этого вида, но проверяем той же логикой, что и
    _regenerate_account_numbers, а не полагаемся на IntegrityError).
    """
    created = 0
    failed = 0

    if fee_type.per_garage:
        owner_index_by_garage_person = {}
        for garage in database.db_session.query(Garage).all():
            ownerships = (
                database.db_session.query(GarageOwnership)
                .filter_by(garage_id=garage.id)
                .order_by(GarageOwnership.id)
                .all()
            )
            for idx, o in enumerate(ownerships):
                owner_index_by_garage_person[(garage.id, o.person_id)] = idx

        for (garage_id, person_id), owner_index in owner_index_by_garage_person.items():
            exists = database.db_session.query(MemberAccount).filter_by(
                person_id=person_id, garage_id=garage_id, fee_type_id=fee_type.id, is_archived=False,
            ).first()
            if exists:
                continue
            number = member_account_number(fee_type.type_code, garage_id, owner_index, fee_type.is_penalty)
            conflict = database.db_session.query(MemberAccount).filter_by(account_number=number).first()
            if conflict:
                failed += 1
                continue
            database.db_session.add(MemberAccount(
                person_id=person_id, garage_id=garage_id, fee_type_id=fee_type.id, account_number=number,
            ))
            created += 1
    else:
        person_ids = {
            row[0] for row in database.db_session.query(GarageOwnership.person_id).distinct().all()
        }
        for person_id in person_ids:
            exists = database.db_session.query(MemberAccount).filter_by(
                person_id=person_id, garage_id=None, fee_type_id=fee_type.id, is_archived=False,
            ).first()
            if exists:
                continue
            number = person_member_account_number(fee_type.type_code, person_id)
            conflict = database.db_session.query(MemberAccount).filter_by(account_number=number).first()
            if conflict:
                failed += 1
                continue
            database.db_session.add(MemberAccount(
                person_id=person_id, garage_id=None, fee_type_id=fee_type.id, account_number=number,
            ))
            created += 1

    return created, failed


def _delete_member_accounts_bulk(fee_type: FeeType) -> tuple[int, int]:
    """
    Массово удаляет счета вида взноса fee_type у ВСЕХ, у кого он сейчас
    заведён — симметрично _backfill_member_accounts, только в обратную
    сторону (кнопка «Удалить у всех» рядом с «Завести всем», см.
    account_format_bulk_delete). Нужно, когда вид взноса завели/массово
    завели по ошибке не тем, или он больше не нужен всем поголовно
    (например, «Пеня» — в норме заводится не всем, а по ситуации).

    Удаляет ТОЛЬКО счета без единого начисления/платежа (по прямой
    просьбе — по счетам с историей нельзя терять данные массовой
    операцией; одиночное ручное удаление такого счёта через
    delete_member_account намеренно им не мешает, там своё, явное
    подтверждение председателем). Возвращает (удалено, пропущено
    из-за истории).
    """
    accounts = database.db_session.query(MemberAccount).filter_by(fee_type_id=fee_type.id, is_archived=False).all()
    deleted = 0
    skipped = 0
    for account in accounts:
        has_history = (
            database.db_session.query(Charge).filter_by(account_id=account.id).first() is not None
            or database.db_session.query(Payment).filter_by(account_id=account.id).first() is not None
        )
        if has_history:
            skipped += 1
            continue
        database.db_session.delete(account)
        deleted += 1
    return deleted, skipped


@bp.route("/account-format", methods=["GET", "POST"])
@admin_required
def account_format():
    settings = get_settings()

    if request.method == "POST":
        f = request.form
        settings.garage_digits = max(1, min(9, int(f.get("garage_digits") or 3)))
        settings.owner_digits = max(1, min(3, int(f.get("owner_digits") or 1)))
        settings.penalty_prefix = f.get("penalty_prefix", "П")
        database.db_session.flush()

        if f.get("regenerate_existing"):
            changed, failed = _regenerate_account_numbers(settings)
            audit.record(
                "account_format.change",
                f"Изменён формат номеров счетов, существующие номера пересозданы: изменено — {changed}, "
                f"не удалось из-за конфликта — {failed}",
            )
            database.db_session.commit()
            if failed:
                flash(_(
                    "Формат обновлён. Приведено к новому формату: {changed}. Не удалось из-за конфликта номеров: {failed} — поправьте их вручную на страницах счетов.",
                    changed=changed, failed=failed,
                ), "warning")
            else:
                flash(_("Формат обновлён, все существующие номера приведены к нему. Изменено: {changed}.", changed=changed), "success")
        else:
            # Уже выданные номера намеренно не трогаем — например, при
            # расширении ширины номера собственника (owner_digits), чтобы
            # не упереться в лимит по гаражу с частой сменой собственников
            # (см. accounting.next_owner_index), но без переоформления уже
            # розданных людям счетов. Новый формат применяется только к
            # счетам, которые будут созданы впредь.
            audit.record("account_format.change", "Изменён формат номеров счетов, существующие номера оставлены как есть")
            database.db_session.commit()
            flash(_("Формат обновлён. Уже существующие номера оставлены как есть — новый формат применяется только к новым счетам."), "success")
        return redirect(url_for("finance.account_format"))

    # Все виды взноса — таблица ниже совмещает две независимые вещи:
    # массовое редактирование названия/комментария (для ЛЮБОГО вида, см.
    # account_format_update_fee_types) и кнопку "Переименовать по формату"
    # (только для видов с type_code, см. account_format_regenerate — у
    # ручных видов без него, напр. "целевой взнос", номер по формуле не
    # считается вовсе, кнопка ничего бы не изменила).
    #
    # FeeType с code="electricity" — необязательная запись (заводится
    # вручную на /finance/fee-types, см. seed.py) только ради названия
    # платежа в квитанциях/QR (см. accounting.pd4_qr_payload_electricity и
    # её соседей по коду — если записи нет, используется заглушка
    # "Электроэнергия"); её type_code НЕ участвует в формуле номера счёта
    # на электричество (та не через FeeType/MemberAccount вовсе, а через
    # PersonalAccount + AccountNumberSettings.type_code, см.
    # electricity_account_number) — поэтому показываем её ОТДЕЛЬНОЙ
    # строкой с полем electricity_type_code вместо обычного type_code_<id>,
    # а не в общем цикле ниже (иначе была бы вторая, всегда бесполезная,
    # "Электричество"). Строка нужна всегда, даже если такой FeeType ещё
    # не заведён — иначе редактировать код счёта электричества будет
    # негде.
    fee_types = database.db_session.query(FeeType).order_by(FeeType.is_penalty, FeeType.name).all()
    electricity_fee_type = next((ft for ft in fee_types if ft.code == "electricity"), None)
    regular_fee_types = [ft for ft in fee_types if ft is not electricity_fee_type]
    fee_type_examples = {}
    for ft in regular_fee_types:
        if not ft.type_code:
            continue
        if ft.per_garage:
            fee_type_examples[ft.id] = member_account_number(ft.type_code, 95, 0, ft.is_penalty, settings)
        else:
            fee_type_examples[ft.id] = person_member_account_number(ft.type_code, 95, settings)

    return render_template(
        "finance/account_format.html",
        settings=settings,
        example_electricity=electricity_account_number(95, settings),
        electricity_fee_type=electricity_fee_type,
        fee_types=regular_fee_types,
        fee_type_examples=fee_type_examples,
    )


@bp.route("/account-format/regenerate", methods=["POST"])
@admin_required
def account_format_regenerate():
    """
    Переименовать по ТЕКУЩЕМУ (уже сохранённому) формату счета ОДНОГО вида
    — отдельная кнопка на каждый вид (см. finance/account_format.html), в
    отличие от чекбокса "Пересчитать существующие" на форме настроек
    (тот применяет формат сразу ко всем видам разом, и заодно требует
    пересохранить саму форму). Нужно, когда сам формат уже верный, но
    конкретный вид счетов был когда-то заведён не по формуле (ручной ввод,
    импорт) — остальные виды при этом трогать не нужно.
    """
    settings = get_settings()
    scope_raw = request.form.get("scope", "")
    if scope_raw == "electricity":
        scope = "electricity"
        label = _("Электричество")
    else:
        try:
            fee_type_id = int(scope_raw)
        except ValueError:
            abort(404)
        fee_type = database.db_session.get(FeeType, fee_type_id)
        if fee_type is None:
            abort(404)
        scope = fee_type_id
        label = fee_type.name

    changed, failed = _regenerate_account_numbers(settings, scope=scope)
    audit.record(
        "account_format.regenerate_type",
        f"Переименованы по формату счета вида «{label}»: изменено — {changed}, "
        f"не удалось из-за конфликта — {failed}",
    )
    database.db_session.commit()
    if failed:
        flash(_(
            "«{label}»: приведено к формату — {changed}. Не удалось из-за конфликта номеров: {failed} — поправьте вручную на страницах счетов.",
            label=label, changed=changed, failed=failed,
        ), "warning")
    else:
        flash(_("«{label}»: приведено к формату — {changed}.", label=label, changed=changed), "success")
    return redirect(url_for("finance.account_format"))


@bp.route("/account-format/backfill", methods=["POST"])
@admin_required
def account_format_backfill():
    """
    Завести недостающие счета этого вида взноса всем ТЕКУЩИМ собственникам
    гаражей — кнопка «Завести всем» рядом с «Переименовать» на каждой
    строке таблицы (см. finance/account_format.html). Нужно для вида
    взноса, заведённого (или получившего код счёта) уже ПОСЛЕ того, как
    появилась основная масса собственников — тем счёт сам не заведётся,
    в отличие от новых собственников впредь (см. _backfill_member_accounts).
    Только для видов с заданным кодом счёта — без него номер посчитать
    нечем (кнопка и не показывается в таблице для остальных).
    """
    try:
        fee_type_id = int(request.form.get("fee_type_id", ""))
    except ValueError:
        abort(404)
    fee_type = database.db_session.get(FeeType, fee_type_id)
    if fee_type is None:
        abort(404)
    if not fee_type.type_code:
        flash(_("У вида взноса «{name}» нет кода счёта — задать номер нечем.", name=fee_type.name), "danger")
        return redirect(url_for("finance.account_format"))

    created, failed = _backfill_member_accounts(fee_type)
    audit.record(
        "member_account.backfill",
        f"Заведены недостающие счета вида «{fee_type.name}»: заведено — {created}, "
        f"не удалось из-за конфликта — {failed}",
    )
    database.db_session.commit()
    if failed:
        flash(_(
            "«{name}»: заведено счетов — {created}. Не удалось из-за конфликта номеров: {failed}.",
            name=fee_type.name, created=created, failed=failed,
        ), "warning")
    elif created:
        flash(_("«{name}»: заведено счетов — {created}.", name=fee_type.name, created=created), "success")
    else:
        flash(_("«{name}»: у всех текущих собственников счёт этого вида уже есть.", name=fee_type.name), "info")
    return redirect(url_for("finance.account_format"))


@bp.route("/account-format/bulk-delete", methods=["POST"])
@admin_required
def account_format_bulk_delete():
    """
    Массово удалить счета этого вида взноса у ВСЕХ, у кого он сейчас
    заведён — кнопка «Удалить у всех» рядом с «Завести всем» на каждой
    строке таблицы (см. finance/account_format.html). Симметрично
    account_format_backfill, но в обратную сторону; счета с историей
    начислений/платежей не трогает — см. _delete_member_accounts_bulk.
    """
    try:
        fee_type_id = int(request.form.get("fee_type_id", ""))
    except ValueError:
        abort(404)
    fee_type = database.db_session.get(FeeType, fee_type_id)
    if fee_type is None:
        abort(404)

    deleted, skipped = _delete_member_accounts_bulk(fee_type)
    audit.record(
        "member_account.bulk_delete",
        f"Массово удалены счета вида «{fee_type.name}»: удалено — {deleted}, "
        f"пропущено из-за истории начислений/платежей — {skipped}",
    )
    database.db_session.commit()
    if skipped:
        flash(_(
            "«{name}»: удалено счетов — {deleted}. Пропущено (есть начисления/платежи) — {skipped}: их можно удалить только по одному, со страницы счёта.",
            name=fee_type.name, deleted=deleted, skipped=skipped,
        ), "warning")
    elif deleted:
        flash(_("«{name}»: удалено счетов — {deleted}.", name=fee_type.name, deleted=deleted), "success")
    else:
        flash(_("«{name}»: счетов этого вида нет.", name=fee_type.name), "info")
    return redirect(url_for("finance.account_format"))


@bp.route("/account-format/fee-types", methods=["POST"])
@admin_required
def account_format_update_fee_types():
    """
    Массовое редактирование видов взноса — прямо в таблице на
    /finance/account-format (см. её же кнопки "Переименовать по формату"
    рядом), одной кнопкой сразу для всех видов, а не по одному через
    /finance/fee-types (та страница — только для СОЗДАНИЯ новых видов).
    Поля называются name_<id>/comment_<id>/type_code_<id> — по одному
    набору на каждый существующий FeeType, независимо от того, был ли у
    него уже задан type_code изначально (в отличие от кнопок
    переименования номеров, само редактирование осмысленно для любого
    вида, включая "целевой взнос" без формулы номера — так ему её можно
    задать задним числом). Заодно, той же кнопкой — код типа для
    электричества (AccountNumberSettings.type_code, поле
    electricity_type_code), т.к. он показан в той же таблице строкой
    "Электричество" и по смыслу — то же самое, просто не привязан к
    конкретному FeeType (см. её докстринг в models.py).

    Смена type_code (в т.ч. электричества) НЕ переименовывает уже
    выданные счета сама по себе — как и с name/comment, это только меняет
    формулу для НОВЫХ счетов; чтобы применить к уже существующим, нужна
    отдельная кнопка "Переименовать по формату" у нужного вида (см.
    account_format_regenerate).

    Код счёта электричества и коды видов взноса — из одного пространства
    (см. account_format_regenerate/_regenerate_account_numbers, номер
    счёта начинается именно с этого кода) — занять код, уже занятый ДРУГИМ
    видом/электричеством, нельзя: такую попытку пропускаем (остальные поля
    той же строки, если менялись, всё равно сохраняются) и перечисляем
    конфликты одним flash-сообщением вместо тихого исправления задним
    числом.
    """
    f = request.form
    settings = get_settings()
    fee_types = database.db_session.query(FeeType).all()
    changed = 0
    conflicts = []

    new_elec_code = (f.get("electricity_type_code") or "").strip()
    if new_elec_code and new_elec_code != settings.type_code:
        if any(ft.type_code == new_elec_code for ft in fee_types):
            conflicts.append(_("Электричество — код «{code}» уже занят видом взноса", code=new_elec_code))
        else:
            settings.type_code = new_elec_code
            changed += 1

    for ft in fee_types:
        if f"name_{ft.id}" not in f:
            continue
        new_name = f.get(f"name_{ft.id}", "").strip()
        new_comment = (f.get(f"comment_{ft.id}") or "").strip() or None
        new_type_code = (f.get(f"type_code_{ft.id}") or "").strip() or None
        if not new_name:
            continue  # пустое название — не стираем, пропускаем этот вид
        if new_type_code and new_type_code == settings.type_code:
            conflicts.append(_("«{name}» — код «{code}» зарезервирован за электричеством", name=ft.name, code=new_type_code))
            new_type_code = ft.type_code  # не меняем, остальные поля строки — ниже, как обычно
        if new_name == ft.name and new_comment == ft.comment and new_type_code == ft.type_code:
            continue
        ft.name = new_name
        ft.comment = new_comment
        ft.type_code = new_type_code
        changed += 1

    if changed:
        audit.record("fee_type.bulk_update", f"Массово обновлены виды взноса (название/комментарий/код счёта): {changed}")
        database.db_session.commit()
        flash(_("Обновлено видов взноса: {n}.", n=changed), "success")
    else:
        database.db_session.rollback()
    if conflicts:
        flash(_("Не удалось из-за занятых кодов счёта: {list}.", list="; ".join(conflicts)), "warning")
    elif not changed:
        flash(_("Изменений не найдено."), "info")
    return redirect(url_for("finance.account_format"))


# ---------------------------------------------------------------------------
# Массовое начисление на лицевые счета членов кооператива
# ---------------------------------------------------------------------------

def _charged_for_year(fee_type: FeeType, year: int) -> dict[int, Decimal]:
    """{account_id: сумма} — счета вида взноса, которым за год уже начислено
    (массово, вручную или из тетради). Перенос долга от другого собственника
    (related_person_id) и начисление-источник зачёта между счетами — не взнос
    за год, не считаются."""
    rows = (
        database.db_session.query(Charge.account_id, func.sum(Charge.amount))
        .join(MemberAccount, Charge.account_id == MemberAccount.id)
        .filter(
            MemberAccount.fee_type_id == fee_type.id, Charge.year == year,
            Charge.related_person_id.is_(None),
            ~database.db_session.query(Payment.id).filter(Payment.offset_charge_id == Charge.id).exists(),
        )
        .group_by(Charge.account_id)
    )
    return {account_id: Decimal(amount) for account_id, amount in rows}


@bp.route("/mass-charge", methods=["GET", "POST"])
@roles_required(RoleEnum.CHAIRMAN)
def mass_charge():
    """
    Массовое начисление на лицевые счета членов кооператива, с расчётом
    суммы по одной из трёх стратегий (по коэффициенту гаража / по площади
    от общей суммы / земельный налог). Раньше выбор конкретных гаражей жил
    отдельной страницей (garages.add_charge_page, «Начисления на гаражи»,
    с ручной фиксированной суммой без стратегий расчёта) — по факту
    дублировала эту страницу, но без вариантов расчёта. Объединили: выбор
    гаражей теперь прямо здесь (необязательный — если ничего не отмечено,
    начисление идёт на все гаражи, как и раньше).

    Старший по гаражам (права председателя по настройке кооператива, см.
    auth.access_role) начисляет только на свои гаражи; общая сумма по
    площади при этом — на весь кооператив, он начисляет своим их долю.
    Счета, которым за этот год взнос уже начислен, пропускаются: начисления
    старших и председателя не складываются. Второй сбор того же вида за год —
    отметкой charge_again. Кому взнос не начисляется, решают «Правила
    начисления» (accounting.fee_exclusion_reason).
    """
    fee_types_list = database.db_session.query(FeeType).filter(
        FeeType.type_code.isnot(None), FeeType.is_penalty.is_(False), FeeType.per_garage.is_(True)
    ).order_by(FeeType.name).all()
    coop = database.db_session.query(Cooperative).first()
    # % банка для предпросмотра земельного налога — как в compute_land_tax:
    # основного счёта, на который выставляются ПД-4.
    primary_bank_account = get_primary_bank_account()
    all_garages = sorted(
        database.db_session.query(Garage).options(
            selectinload(Garage.meters), selectinload(Garage.fee_exceptions),
            selectinload(Garage.ownerships).selectinload(GarageOwnership.person)),
        key=garage_sort_key)
    # {гараж: {вид взноса: почему не начисляется}} — для предпросмотра.
    fee_exclusions = {
        garage.id: {ft.id: reason for ft in fee_types_list if (reason := fee_exclusion_reason(garage, ft)) is not None}
        for garage in all_garages
    }
    # Заброшенных, которым не начисляется ничего, нет и в выборе.
    all_garages = [x for x in all_garages if not x.abandoned or len(fee_exclusions[x.id]) < len(fee_types_list)]
    person_names = {
        garage.id: ", ".join(o.person.full_name for o in garage.ownerships)
        for garage in all_garages
    }
    own_ids = supervised_garage_ids(g.user.person_id) if g.user.role != RoleEnum.CHAIRMAN else None
    own_garages = all_garages if own_ids is None else [x for x in all_garages if x.id in own_ids]

    def render(results=None):
        return render_template(
            "finance/mass_charge.html", fee_types=fee_types_list, results=results, coop=coop,
            garages=own_garages, all_garages=all_garages, fee_exclusions=fee_exclusions, own_only=own_ids is not None,
            person_names=person_names, primary_bank_account=primary_bank_account,
            budget_hints=budget_hints, approved_fees=approved_fees,
        )

    results = None
    # Суммы смет по годам (членские / целевые разделы) — кнопки «сумма из
    # сметы» над полями суммы, см. finance/mass_charge.html.
    from .year_report import budget_totals_by_kind
    budget_hints = budget_totals_by_kind()
    # Взносы, утверждённые собранием в годовом отчёте (отчёт за N — на N+1).
    from .annual_reports import approved_fee_amounts
    approved_fees = approved_fee_amounts()

    if request.method == "POST":
        f = request.form
        year = int(f["year"])
        strategy = f["strategy"]

        selected_ids = [int(x) for x in f.getlist("garage_id")]
        garages = [x for x in own_garages if x.id in set(selected_ids)] if selected_ids else own_garages

        charged_rows = []   # (person_name, garage_number, amount)
        charged_accounts = []  # (account, amount) — для уведомлений после commit (нужен account.person)
        skipped_rows = []   # (person_name, garage_number) — нет лицевого счёта на этот вид взноса
        already_rows = []   # (person_name, garage_number, amount) — за этот год уже начислено

        round_up_raw = f.get("round_up", "0")
        round_up = int(round_up_raw) if round_up_raw else 0

        if strategy == "land_tax":
            fee_type = database.db_session.query(FeeType).filter_by(code="land_tax").first()
            if fee_type is None:
                flash(_("Не найден вид взноса «land_tax» — проверьте справочник видов взносов."), "danger")
                return render()

            garage_amounts = compute_land_tax(year)
            if garage_amounts is None:
                flash(_(
                    "Недостаточно данных для расчёта: заполните текущую площадь и кадастровую стоимость кооператива в его карточке.",
                ), "danger")
                return render()
        elif strategy == "coefficient":
            fee_type_id = int(f["fee_type_id"])
            fee_type = database.db_session.get(FeeType, fee_type_id)
            base_amount = parse_decimal(f["base_amount"])
            if fee_type is not None and fee_type.code == "land_tax":
                # Земельный налог начисляется по-разному в зависимости от
                # того, приватизирован ли участок под конкретным гаражом
                # (см. compute_land_tax — та же логика для автоматической
                # стратегии «land_tax» ниже) — поэтому для этого вида взноса
                # форма даёт вторую сумму, для гаражей с приватизированной
                # землёй, а не одну общую на всех.
                base_amount_privatized = parse_decimal(f.get("base_amount_privatized") or "0")
                garage_amounts = {
                    garage.id: (base_amount_privatized if garage.land_privatized else base_amount) * garage.coefficient
                    for garage in garages
                }
            else:
                garage_amounts = {garage.id: base_amount * garage.coefficient for garage in garages}
        else:  # "total_area"
            fee_type_id = int(f["fee_type_id"])
            fee_type = database.db_session.get(FeeType, fee_type_id)
            total_amount = parse_decimal(f["total_amount"])
            # Гаражи, которым этот взнос не начисляется (правила начисления),
            # не участвуют и в делении общей суммы.
            total_area = sum(
                (garage.area_sqm for garage in (garages if own_ids is None else all_garages) if not garage_fee_excluded(garage, fee_type)), Decimal("0"),
            )
            if total_area > 0:
                garage_amounts = {garage.id: total_amount * (garage.area_sqm / total_area) for garage in garages}
            else:
                garage_amounts = {garage.id: Decimal("0") for garage in garages}

        def _round_up(value, step):
            if step <= 0:
                return value.quantize(Decimal("0.01"))
            int_value = int(value)
            remainder = int_value % step
            if remainder == 0:
                return Decimal(int_value).quantize(Decimal("0.01"))
            return Decimal(int_value + step - remainder).quantize(Decimal("0.01"))

        excluded: dict[str, list[str]] = {}
        for garage in garages:
            reason = fee_exclusion_reason(garage, fee_type)
            if reason is not None:
                excluded.setdefault(reason, []).append(garage.number)
        garages = [g for g in garages if not garage_fee_excluded(g, fee_type)]
        already = {} if f.get("charge_again") else _charged_for_year(fee_type, year)
        for garage in garages:
            garage_amount = garage_amounts.get(garage.id)
            if garage_amount is None:
                continue
            for ownership in garage.ownerships:
                account = database.db_session.query(MemberAccount).filter_by(
                    person_id=ownership.person_id, garage_id=garage.id, fee_type_id=fee_type.id,
                ).first()
                owner_amount = (garage_amount * ownership.share).quantize(Decimal("0.01"))
                if account is None:
                    skipped_rows.append((ownership.person.full_name, garage.number))
                    continue
                if account.id in already:
                    already_rows.append((ownership.person.full_name, garage.number, already[account.id]))
                    continue
                owner_amount = _round_up(owner_amount, round_up)
                database.db_session.add(Charge(
                    account_id=account.id,
                    fee_type_id=fee_type.id,
                    year=year,
                    amount=owner_amount,
                    comment=f"Массовое начисление за {year} год",
                    created_on=dt.date.today(),
                ))
                charged_rows.append((ownership.person.full_name, garage.number, owner_amount))
                charged_accounts.append((account, owner_amount))

        database.db_session.flush()
        touched_accounts = {
            (ownership.person_id, garage.id, fee_type.id)
            for garage in garages for ownership in garage.ownerships
        }
        if touched_accounts:
            accounts = (
                database.db_session.query(MemberAccount)
                .filter(MemberAccount.fee_type_id == fee_type.id)
                .all()
            )
            for acc in accounts:
                if (acc.person_id, acc.garage_id, acc.fee_type_id) in touched_accounts:
                    reallocate_member_charges(acc)
        if charged_rows:
            audit.record(
                "charge.mass_create", entity_type="fee_type", entity_id=fee_type.id,
                summary=f"Массовое начисление «{fee_type.name}» за {year} год: {len(charged_rows)} счетов "
                        f"на сумму {audit.format_amount(sum((a for _n, _g, a in charged_rows), Decimal('0')))}",
            )
        database.db_session.commit()
        by_person: dict[int, list[tuple[int, str, Decimal]]] = {}
        for acc, acc_amount in charged_accounts:
            by_person.setdefault(acc.person_id, []).append((acc.id, acc.account_number, acc_amount))
        for person_id, lines in by_person.items():
            total_amount = sum((a for _id, _n, a in lines), Decimal("0"))
            details = ", ".join(f"{number} — {fmt2(a)} ₽" for _id, number, a in lines)
            account_ids = {acc_id for acc_id, _n, _a in lines}
            notifications.notify(
                notifications.user_for_person(person_id), "charge",
                "Начисление на ваш счёт",
                f"По итогам массового начисления «{fee_type.name}» за {year} год на ваши счета "
                f"начислено {fmt2(total_amount)} ₽: {details}.",
                url=notifications.path_for("finance.member_account_detail", account_id=next(iter(account_ids)))
                if len(account_ids) == 1 else notifications.path_for("persons.detail", person_id=person_id),
            )
        results = {
            "fee_type_name": fee_type.name,
            "year": year,
            "charged_rows": charged_rows,
            "skipped_rows": skipped_rows,
            "already_rows": already_rows,
            "excluded": list(excluded.items()),
            "total": sum((amount for _n, _g, amount in charged_rows), Decimal("0")),
        }

    return render(results)
