import datetime as dt
import os
from decimal import Decimal, InvalidOperation

from flask import (
    Blueprint, render_template, request, redirect, url_for, flash, g, abort,
    current_app, send_from_directory, send_file,
)
from werkzeug.security import safe_join

from . import database
from . import audit
from . import payment_edit
from .i18n import translate as _, parse_decimal
from .auth import login_required, roles_required
from .permissions import is_board, is_owner_or_board, is_chairman, is_privileged, can_view_member_account
from .uploads import save_upload
from .images import remove_thumbnails, thumbnail
from .models import garage_number_key, garage_sort_key
from .models import (
    Garage, Person, GarageOwnership, GarageOwnershipEvent, GarageOwnershipEventType, GarageContact, GaragePhoto,
    GarageDocumentPhoto, GarageDocumentType,
    PersonalAccount, MemberAccount, FeeType, RoleEnum, ElectricityMeter, ElectricityReading, ElectricityTariffKind,
    Charge, Payment, User,
)
from sqlalchemy.orm import joinedload
from .accounting import (
    electricity_account_number, member_account_number, balance, current_tariff, garage_electricity_rate, reallocate_garage_charges,
    meter_self_consumption_kwh, fee_exclusion_reason,
    charge_paid_amount, split_amount_by_shares, redistribute_member_account_balance, next_owner_index,
    transfer_member_account_balance, ensure_personal_member_accounts,
)

bp = Blueprint("garages", __name__, url_prefix="/garages")


def _current_meter(garage: Garage):
    """Актуальный счётчик — последняя по дате установки запись."""
    if not garage.meters:
        return None
    return sorted(garage.meters, key=lambda m: (m.installed_date or dt.date.min, m.id))[-1]


def _meter_history(garage: Garage):
    """Все счётчики, отсортированные от новых к старым."""
    return sorted(garage.meters, key=lambda m: (m.installed_date or dt.date.min, m.id), reverse=True)


def _ensure_member_accounts(garage: Garage, person_id: int, owner_index: int):
    """
    Заводит члену кооператива лицевые счета на все ГАРАЖНЫЕ виды взносов/
    налогов (per_garage=True — по умолчанию, см. FeeType), для которых
    задан type_code, по этому гаражу — если их ещё нет. Электричество сюда
    не входит — у него отдельный счёт на гараж. Виды взноса per_garage=False
    (не привязаны к гаражу вовсе) заводятся отдельно, см.
    accounting.ensure_personal_member_accounts — эта функция вызывается
    рядом с этой, не отсюда, т.к. у неё нет параметра "гараж".
    """
    fee_types = (
        database.db_session.query(FeeType)
        .filter(FeeType.type_code.isnot(None), FeeType.per_garage.is_(True))
        .all()
    )
    for fee_type in fee_types:
        exists = (
            database.db_session.query(MemberAccount)
            .filter_by(person_id=person_id, garage_id=garage.id, fee_type_id=fee_type.id, is_archived=False)
            .first()
        )
        if exists:
            continue
        number = member_account_number(fee_type.type_code, garage.id, owner_index, fee_type.is_penalty)
        database.db_session.add(MemberAccount(
            person_id=person_id, garage_id=garage.id, fee_type_id=fee_type.id, account_number=number,
        ))


def chargeable_fee_types() -> list[FeeType]:
    """Виды взносов, для которых задаются правила начисления: гаражные, с лицевым счётом, кроме пени — она идёт за
    своим основным взносом сама, а электричество считается по показаниям."""
    return (
        database.db_session.query(FeeType)
        .filter(FeeType.type_code.isnot(None), FeeType.per_garage.is_(True), FeeType.is_penalty.is_(False))
        .order_by(FeeType.name)
        .all()
    )


def fee_statuses(garage: Garage) -> list[tuple[str, str | None]]:
    """[(вид взноса, почему не начисляется или None)] — строка на карточке гаража."""
    return [(fee_type.name, fee_exclusion_reason(garage, fee_type)) for fee_type in chargeable_fee_types()]


bp.add_app_template_global(fee_statuses, "garage_fee_statuses")


def _archive_owner_accounts_and_reuse(garage: Garage, new_person_id: int) -> None:
    """
    Гараж перед этим остался вовсе без собственников (последний выбыл —
    см. _remove_owner_and_redistribute, где для этого случая лицевые счета
    сознательно не трогаются), а теперь у него появился новый собственник.

    Вместо того чтобы завести ему счета с новыми номерами
    (next_owner_index — так было бы для «просто нового» совладельца),
    переиспользуем номера прежних счетов: старые счета помечаются
    is_archived=True (остаются привязаны к прежнему person_id — история
    начислений/платежей никуда не девается), новому собственнику заводятся
    свежие счета С ТЕМИ ЖЕ номерами (см. частичный уникальный индекс на
    MemberAccount.account_number — совпадение номера у активного и
    архивного счёта не конфликт, у двух активных — конфликт), а остаток
    (долг/переплата) переносится на новый счёт (accounting.
    transfer_member_account_balance) — не откладывается до отдельного
    решения правления, как было при выбытии без замены.

    Виды взносов, на которые у гаража почему-то ещё не было счёта (не
    должно случаться в норме — у единственного собственника счета
    заводятся на все fee_types сразу, см. _ensure_member_accounts), на
    всякий случай заводятся как обычно, новым номером.

    Отдельный случай — ТОТ ЖЕ человек, что и выбыл, возвращается в
    собственники (например, ошибочно удалили и тут же добавили обратно):
    его счета всё это время оставались активными (см.
    _remove_owner_and_redistribute — единственному собственнику при
    выбытии ничего не трогаем), архивировать и дублировать их нечем —
    пропускаем, оставляем как есть. Раньше (баг) код всё равно пытался
    завести ему «новый» счёт с тем же номером — UNIQUE constraint failed
    по (person_id, garage_id, fee_type_id), т.к. это буквально его же
    активная запись.
    """
    old_accounts = (
        database.db_session.query(MemberAccount)
        .filter_by(garage_id=garage.id, is_archived=False)
        .all()
    )
    handled_fee_type_ids = set()
    for old_account in old_accounts:
        handled_fee_type_ids.add(old_account.fee_type_id)
        if old_account.person_id == new_person_id:
            continue
        old_account.is_archived = True
        new_account = MemberAccount(
            person_id=new_person_id, garage_id=garage.id, fee_type_id=old_account.fee_type_id,
            account_number=old_account.account_number,
        )
        database.db_session.add(new_account)
        database.db_session.flush()
        transfer_member_account_balance(old_account, new_account)

    fee_types = (
        database.db_session.query(FeeType)
        .filter(FeeType.type_code.isnot(None), FeeType.per_garage.is_(True))
        .all()
    )
    missing_fee_types = [ft for ft in fee_types if ft.id not in handled_fee_type_ids]
    if missing_fee_types:
        owner_index = next_owner_index(garage.id)
        for fee_type in missing_fee_types:
            number = member_account_number(fee_type.type_code, garage.id, owner_index, fee_type.is_penalty)
            database.db_session.add(MemberAccount(
                person_id=new_person_id, garage_id=garage.id, fee_type_id=fee_type.id, account_number=number,
            ))


def _list_balances(garages):
    """
    Итоговый баланс гаража для списка: начисления на сам гараж (электроэнергия)
    плюс действующие лицевые счета членов, привязанные к гаражу (взносы, налог,
    пеня). Возвращает (итог, расшифровка {гараж: [(вид, сумма), …]}) —
    в расшифровке только ненулевые суммы, для подсказки при наведении.
    """
    from .accounting import account_balances, garage_balances
    ids = [garage.id for garage in garages]
    totals = garage_balances(ids)
    parts = {i: ([(_("Электроэнергия"), totals[i])] if totals[i] else []) for i in ids}
    accounts = (
        database.db_session.query(MemberAccount.id, MemberAccount.garage_id, FeeType.name)
        .join(FeeType, MemberAccount.fee_type_id == FeeType.id)
        .filter(MemberAccount.is_archived.is_(False), MemberAccount.garage_id.in_(ids))
        .order_by(FeeType.id)
        .all()
    ) if ids else []
    sums = account_balances(row.id for row in accounts)
    by_kind = {}
    for row in accounts:
        totals[row.garage_id] += sums[row.id]
        by_kind[(row.garage_id, row.name)] = by_kind.get((row.garage_id, row.name), Decimal("0")) + sums[row.id]
    for (garage_id, name), amount in by_kind.items():
        if amount:
            parts[garage_id].append((name, amount))
    return totals, parts


@bp.route("/")
@roles_required(RoleEnum.BOARD)
def list_garages():
    garages = sorted(
        database.db_session.query(Garage).options(joinedload(Garage.meters)).all(),
        key=garage_sort_key,
    )
    # Старшему по гаражам — по умолчанию только его гаражи (app/supervisors.py).
    from .supervisors import SCOPES, resolve_scope, supervised_garage_ids
    mine = supervised_garage_ids(g.user.person_id)
    live = [x for x in garages if not x.abandoned]
    scopes = ([("mine", SCOPES["mine"], sum(1 for x in live if x.id in mine))] if mine else []) \
        + [("all", SCOPES["all"], len(live))]
    scope = resolve_scope("garages", [code for code, _l, _c in scopes])
    if scope == "mine":
        garages = [x for x in garages if x.id in mine]
    all_persons = database.db_session.query(Person).order_by(Person.full_name).all()
    preselect_person_id = request.args.get("new_person_id", type=int)
    balances, balance_parts = _list_balances(garages)
    # Подсветка строки в списке (см. garages/list.html) — не отдельная
    # колонка, чтобы не занимать место под то, что нужно только иногда.
    has_meter = {garage.id: (_current_meter(garage) is not None and not garage.power_off) for garage in garages}
    # Сводка над списком — по всем показанным гаражам (с учётом «Мои гаражи»),
    # независимо от фильтра плашками на странице.
    # «С электричеством» — есть действующий счётчик и гараж не отключён (как и подсветка строк).
    # Заброшенные — отдельной плашкой, в остальные числа не входят.
    live = [x for x in garages if not x.abandoned]
    stats = {
        "total": len(live), "abandoned": len(garages) - len(live),
        "with_power": sum(has_meter[garage.id] for garage in live),
        "land_privatized": sum(1 for garage in live if garage.land_privatized),
        "outside": sum(1 for garage in live if garage.outside_territory),
    }
    stats["inside"] = stats["total"] - stats["outside"]
    stats["without_power"] = stats["total"] - stats["with_power"]
    stats["land_not_privatized"] = stats["total"] - stats["land_privatized"]
    return render_template(
        "garages/list.html", garages=garages, all_persons=all_persons,
        preselect_person_id=preselect_person_id, balances=balances, balance_parts=balance_parts,
        has_meter=has_meter, any_no_meter=(False in has_meter.values()), stats=stats,
        group=request.args.get("group", ""), scopes=scopes, scope=scope,
    )


def _garage_number_taken(number: str, exclude_id: int | None = None) -> bool:
    """Номер гаража уникален (UNIQUE на garage.number) — проверяем заранее,
    чтобы вместо 500 на commit показать понятное сообщение."""
    query = database.db_session.query(Garage.id).filter(Garage.number == number)
    if exclude_id is not None:
        query = query.filter(Garage.id != exclude_id)
    return query.first() is not None


def open_garage(garage: Garage) -> None:
    """Новый гараж в базу — вместе с лицевым счётом на электричество (форма
    сайта и запись без сети, app/offline_sync.py). Не коммитит."""
    database.db_session.add(garage)
    database.db_session.flush()  # чтобы получить garage.id
    database.db_session.add(PersonalAccount(garage_id=garage.id, account_number=electricity_account_number(garage.id)))
    database.db_session.flush()


@bp.route("/new", methods=["GET", "POST"])
@roles_required(RoleEnum.BOARD)
def create():
    if request.method == "POST":
        f = request.form
        number = f["number"].strip()
        if _garage_number_taken(number):
            flash(_("Гараж №{number} уже есть.", number=number), "danger")
            return redirect(url_for("garages.list_garages"))
        garage = Garage(
            number=number,
            area_sqm=parse_decimal(f["area_sqm"]),
            coefficient=parse_decimal(f["coefficient"]) if f.get("coefficient") else Decimal("1"),
            land_privatized=bool(f.get("land_privatized")),
            cadastral_number=f.get("cadastral_number") or None,
            land_cadastral_number=f.get("land_cadastral_number") or None,
            privatized_land_area=parse_decimal(f["privatized_land_area"]) if f.get("privatized_land_area") else None,
            land_privatization_date=dt.date.fromisoformat(f["land_privatization_date"]) if f.get("land_privatization_date") else None,
            comment=f.get("comment") or None,
        )
        garage.outside_territory = bool(f.get("outside_territory"))
        open_garage(garage)

        # собственники, указанные прямо в форме создания
        person_ids = request.form.getlist("owner_person_id")
        shares = request.form.getlist("owner_share")
        owner_index = 0
        for person_id, share_raw in zip(person_ids, shares):
            if not person_id:
                continue
            try:
                share = parse_decimal(share_raw) if share_raw else Decimal("1")  # пусто -> вся доля (100%)
            except InvalidOperation:
                continue
            if not (0 < share <= 1):
                continue
            database.db_session.add(GarageOwnership(garage_id=garage.id, person_id=int(person_id), share=share))
            database.db_session.flush()
            _ensure_member_accounts(garage, int(person_id), owner_index)
            ensure_personal_member_accounts(int(person_id))
            owner_index += 1

        # фото гаража (необязательно)
        upload = request.files.get("photo")
        if upload and upload.filename:
            ext = os.path.splitext(upload.filename)[1].lower()
            if ext in ALLOWED_PHOTO_EXT:
                stored_name = save_upload(upload, current_app.config["UPLOAD_FOLDER"], allowed_ext=ALLOWED_PHOTO_EXT)
                database.db_session.add(GaragePhoto(garage_id=garage.id, file_path=stored_name))
            else:
                flash(_("Фото не сохранено: поддерживаются только изображения (jpg, png, webp, gif)."), "warning")

        audit.record("garage.create", f"Создан гараж №{garage.number}, лицевой счёт открыт", entity_type="garage", entity_id=garage.id)
        database.db_session.commit()
        flash(_("Гараж №{number} создан, лицевой счёт открыт.", number=garage.number), "success")
        return redirect(url_for("garages.detail", garage_id=garage.id))

    all_persons = database.db_session.query(Person).order_by(Person.full_name).all()
    preselect_person_id = request.args.get("new_person_id", type=int)
    return render_template(
        "garages/form.html", garage=None, all_persons=all_persons, preselect_person_id=preselect_person_id
    )


def _truncate(text: str, max_len: int = 70) -> str:
    """Обрезаем текст, добавляя «…», если не помещается."""
    text = str(text)
    if len(text) <= max_len:
        return text
    return text[:max_len - 1] + "\u2026"


@bp.route("/<int:garage_id>")
@login_required
def detail(garage_id):
    garage = database.db_session.get(Garage, garage_id)
    if garage is None:
        flash(_("Гараж не найден."), "danger")
        return redirect(url_for("garages.list_garages") if is_board() else url_for("cabinet.garages"))
    if not is_owner_or_board(garage):
        abort(403)

    # предыдущий / следующий гараж — по номеру, как в списке гаражей
    ordered = sorted(database.db_session.query(Garage.id, Garage.number).all(),
                     key=lambda row: garage_number_key(row.number))
    index = next(i for i, row in enumerate(ordered) if row.id == garage.id)
    prev_garage = database.db_session.get(Garage, ordered[index - 1].id) if index > 0 else None
    next_garage = database.db_session.get(Garage, ordered[index + 1].id) if index + 1 < len(ordered) else None

    all_persons = database.db_session.query(Person).order_by(Person.full_name).all()
    total_share = sum((o.share for o in garage.ownerships), Decimal("0"))
    preselect_contact_person_id = request.args.get("new_person_id", type=int)

    # электричество
    current_meter = _current_meter(garage)
    meter_history = _meter_history(garage)
    readings = sorted(current_meter.readings, key=lambda r: r.reading_date, reverse=True) if current_meter else []

    # показания всех счётчиков гаража — для журнала показаний и начислений
    # (при смене счётчика старые показания из истории тоже должны быть видны)
    all_readings = (
        database.db_session.query(ElectricityReading)
        .join(ElectricityMeter)
        .filter(ElectricityMeter.garage_id == garage.id)
        .order_by(ElectricityReading.reading_date.desc(), ElectricityReading.id.desc())
        .all()
    )

    # электросчёт
    account = garage.account
    acc_balance = balance(account.garage) if account else None
    charges = sorted(account.garage.charges, key=lambda c: c.display_order, reverse=True) if account else []
    payments = sorted(account.garage.payments, key=lambda p: (p.date, p.id), reverse=True) if account else []
    fee_types_list = database.db_session.query(FeeType).order_by(FeeType.name).all()

    # Лицевые счета гаража — сводка балансов для вкладки «Информация»: и
    # электричество (одно на гараж), и все MemberAccount (по одному на
    # каждого собственника и вид взноса — взносы/налог зависят от доли
    # владения, поэтому у каждого собственника свой счёт даже на один и
    # тот же гараж). Рядовой собственник видит в этом списке только СВОИ
    # счета (can_view_member_account), не счета содольщиков — их баланс
    # не его дело; правление видит все. Счета с нулевым балансом (пеня без
    # начислений, "telecom_disputes" и т.п., как и у полностью погашенных)
    # НЕ отфильтровываются здесь — это дело чекбокса «Актуальные» на
    # клиенте (data-zero-noncore, см. garages/detail.html и
    # models.CORE_FEE_TYPE_CODES), иначе для таких счетов чекбокс не
    # работал бы: строка просто не долетала бы до шаблона ни в каком
    # состоянии галки.
    member_accounts = (
        database.db_session.query(MemberAccount)
        .filter_by(garage_id=garage.id)
        .options(joinedload(MemberAccount.charges))
        .all()
    )
    member_accounts.sort(key=lambda ma: (ma.person.full_name, ma.fee_type.name))
    account_summary_rows = [
        {
            "id": ma.id, "person": ma.person, "fee_type": ma.fee_type, "account_number": ma.account_number,
            "balance": balance(ma), "is_archived": ma.is_archived,
        }
        for ma in member_accounts
        if can_view_member_account(ma)
    ]

    # объединённая таблица: показание берёт своё начисление напрямую через связь
    # Charge.reading (FK reading_id, а не текстовым сопоставлением); начисления без
    # привязки к показанию (ручные, любого вида взноса) идут отдельными строками той
    # же таблицы. Платежи, закрывающие начисление (через ChargeAllocation), показаны
    # в столбцах «От кого/Дата оплаты/Сумма» ЭТОЙ ЖЕ строки начисления одной записью
    # (_charge_payment: последняя оплата, итог, «N ₽ с баланса»), а не отдельной
    # строкой — так по одному начислению не возникает лишней строки на каждый платёж.
    # Отдельной строкой платёж идёт только на ту часть суммы, которая не пошла ни на
    # одно начисление (аванс/переплата).
    ledger_rows = []

    def _charge_payment(charge_obj, charge_date):
        """
        Оплата начисления — одной записью: плательщик и дата последней оплаты,
        которая его закрыла, сумма — всё, что на него разнесено. Часть,
        закрытая переплатой (платёж раньше даты начисления — «баланс»), не
        выносится отдельной строкой, а указывается пометкой «N ₽ с баланса».
        """
        allocs = sorted(charge_obj.allocations, key=lambda a: (a.payment.date, a.payment.id))
        if not allocs:
            return None
        last = allocs[-1].payment
        return {
            "payer": last.payer.full_name if last.payer else None,
            "date": last.date,
            "amount": sum((a.amount for a in allocs), Decimal("0")),
            "from_balance": sum((a.amount for a in allocs if a.payment.date < charge_date), Decimal("0")),
        }

    for r in all_readings:
        charge_obj = r.charge
        ledger_rows.append({
            "sort_date": r.reading_date,
            "reading_date": r.reading_date,
            "reading": r.reading,
            "tariff": r.tariff,
            "charge_amount": charge_obj.amount if charge_obj else None,
            "charge_paid": charge_paid_amount(charge_obj) if charge_obj else None,
            "payment": _charge_payment(charge_obj, r.reading_date) if charge_obj else None,
            "meter_number": r.meter.meter_number,
            "deduction": r.control_meter_deduction,
            "self_consumption": r.meter_self_consumption,
            "photo_id": r.photo.id if r.photo else None,
        })
    for c in charges:
        if c.reading_id is not None:
            continue  # уже отражено вместе со своим показанием выше
        ledger_rows.append({
            "sort_date": dt.date(c.year, 1, 1),
            "reading_date": None,
            "reading": None,
            "tariff": None,
            "charge_amount": c.amount,
            "charge_paid": charge_paid_amount(c),
            "charge_label": c.fee_type.name if c.fee_type else None,
            "payment": _charge_payment(c, dt.date(c.year, 1, 1)),
        })
    for p in payments:
        allocated = sum((a.amount for a in p.allocations), Decimal("0"))
        unallocated = p.amount - allocated
        if unallocated > 0:
            ledger_rows.append({
                "sort_date": p.date,
                "reading_date": None,
                "reading": None,
                "tariff": None,
                "charge_amount": None,
                "charge_label": _("переплата"),
                "from_payment": p.amount if allocated > 0 else None,
                "payment": {"payer": p.payer.full_name if p.payer else None, "date": p.date, "amount": unallocated,
                            "from_balance": Decimal("0")},
            })
    # Переплата — над показаниями того же дня, а не между ними.
    ledger_rows.sort(key=lambda row: (row["sort_date"], "from_payment" in row), reverse=True)

    # значения по умолчанию для формы «Зарегистрировать платёж»: сегодняшняя дата,
    # плательщик — тот из собственников, кто платил последним (сортировка списка
    # по дате последнего платежа, от нового к старому), сумма — текущая задолженность
    today = dt.date.today()
    last_payment_by_person = {}
    for p in payments:
        if p.payer_person_id:
            last_payment_by_person[p.payer_person_id] = max(
                last_payment_by_person.get(p.payer_person_id, p.date), p.date
            )
    owners_sorted = sorted(
        garage.ownerships,
        key=lambda o: last_payment_by_person.get(o.person_id, dt.date.min),
        reverse=True,
    )
    default_payer_id = owners_sorted[0].person_id if owners_sorted else None

    # заголовок: «Гараж №N (Фамилия И.О.)» — не более 70 символов
    owner_names = ", ".join(
        o.person.short_name for o in garage.ownerships
    )
    title = _("Гараж №{n}", n=garage.number)
    if owner_names:
        title = f"{title} ({owner_names})"
    title = _truncate(title, 70)

    # история собственников — только board видит (та же видимость, что у
    # самой таблицы текущих собственников/её редактирования), см.
    # models.GarageOwnershipEvent: append-only журнал, не источник истины
    # о ТЕКУЩИХ собственниках (для этого по-прежнему garage.ownerships).
    ownership_events = (
        database.db_session.query(GarageOwnershipEvent)
        .filter_by(garage_id=garage.id)
        .options(joinedload(GarageOwnershipEvent.person), joinedload(GarageOwnershipEvent.created_by))
        .order_by(GarageOwnershipEvent.created_at.desc(), GarageOwnershipEvent.id.desc())
        .all()
    ) if is_board() else []

    # Локальный импорт: applications тянет legal_docs → persons, а те — garages.
    from .applications import visible_applications
    from .documents import visible_documents
    from .garage_modules import panel_context

    return render_template(
        "garages/detail.html",
        modules_panel=panel_context(garage),
        garage=garage,
        all_persons=all_persons,
        total_share=total_share,
        preselect_contact_person_id=preselect_contact_person_id,
        current_meter=current_meter,
        meter_history=meter_history,
        readings=readings,
        all_readings=all_readings,
        ledger_rows=ledger_rows,
        account=account,
        account_balance=acc_balance,
        account_summary_rows=account_summary_rows,
        charges=charges,
        payments=payments,
        fee_types=fee_types_list,
        today=today,
        owners_sorted=owners_sorted,
        default_payer_id=default_payer_id,
        prev_garage=prev_garage,
        next_garage=next_garage,
        page_title=title,
        ownership_events=ownership_events,
        is_owner_or_board=is_owner_or_board(garage),
        applications=visible_applications(garage_id=garage.id),
        documents=visible_documents(garage_id=garage.id),
        is_garage_owner=g.user.person_id is not None and g.user.person_id in {o.person_id for o in garage.ownerships},
    )


@bp.route("/<int:garage_id>/edit", methods=["GET", "POST"])
@roles_required(RoleEnum.BOARD)
def edit(garage_id):
    garage = database.db_session.get(Garage, garage_id)
    if garage is None:
        flash(_("Гараж не найден."), "danger")
        return redirect(url_for("garages.list_garages"))

    if request.method == "POST":
        f = request.form
        number = f["number"].strip()
        if _garage_number_taken(number, exclude_id=garage.id):
            flash(_("Гараж №{number} уже есть — номер не изменён, изменения не сохранены.", number=number), "danger")
            return redirect(url_for("garages.edit", garage_id=garage.id))
        garage.number = number
        garage.area_sqm = parse_decimal(f["area_sqm"])
        garage.coefficient = parse_decimal(f["coefficient"]) if f.get("coefficient") else Decimal("1")
        garage.land_privatized = bool(f.get("land_privatized"))
        garage.cadastral_number = f.get("cadastral_number") or None
        garage.land_cadastral_number = f.get("land_cadastral_number") or None
        garage.privatized_land_area = parse_decimal(f["privatized_land_area"]) if f.get("privatized_land_area") else None
        garage.land_privatization_date = dt.date.fromisoformat(f["land_privatization_date"]) if f.get("land_privatization_date") else None
        garage.comment = f.get("comment") or None
        garage.outside_territory = bool(f.get("outside_territory"))
        audit.record("garage.edit", f"Изменены данные гаража №{garage.number}", entity_type="garage", entity_id=garage.id)
        database.db_session.commit()
        flash(_("Изменения сохранены."), "success")
        return redirect(url_for("garages.detail", garage_id=garage.id))

    return render_template("garages/form.html", garage=garage, all_persons=[], preselect_person_id=None)


def add_garage_owner(garage: Garage, person_id: int, share: Decimal, comment: str | None, user_id: int | None) -> None:
    """Добавить собственника гаража (или изменить долю, если он уже
    собственник) — общая часть формы на карточке гаража и записей, внесённых
    без сети (app/offline_sync.py). Не коммитит."""
    existing = (
        database.db_session.query(GarageOwnership)
        .filter_by(garage_id=garage.id, person_id=person_id)
        .first()
    )
    if existing:
        existing.share = share
        database.db_session.add(GarageOwnershipEvent(
            garage_id=garage.id, person_id=person_id, event_type=GarageOwnershipEventType.SHARE_CHANGED,
            share=share, comment=comment, created_by_user_id=user_id,
        ))
        audit.record(
            "garage_owner.share_change", f"Изменена доля собственника гаража №{garage.number}: {existing.person.full_name} — {share}",
            entity_type="person", entity_id=person_id,
        )
    else:
        # До добавления! После — count() уже включает эту новую запись,
        # проверка утратит смысл (см. _archive_owner_accounts_and_reuse).
        had_no_owners = database.db_session.query(GarageOwnership).filter_by(garage_id=garage.id).count() == 0
        database.db_session.add(GarageOwnership(garage_id=garage.id, person_id=person_id, share=share))
        database.db_session.flush()
        if had_no_owners:
            _archive_owner_accounts_and_reuse(garage, person_id)
        else:
            owner_index = next_owner_index(garage.id)
            _ensure_member_accounts(garage, person_id, owner_index)
        ensure_personal_member_accounts(person_id)
        database.db_session.add(GarageOwnershipEvent(
            garage_id=garage.id, person_id=person_id, event_type=GarageOwnershipEventType.ADDED,
            share=share, comment=comment, created_by_user_id=user_id,
        ))
        person = database.db_session.get(Person, person_id)
        audit.record(
            "garage_owner.add", f"{person.full_name} добавлен(а) в собственники гаража №{garage.number}, доля {share}",
            entity_type="person", entity_id=person_id,
        )


def add_garage_contact(garage: Garage, person_id: int, relation: str | None, is_tenant: bool) -> None:
    """Лицо для связи по гаражу — форма на карточке гаража и записи без сети. Не коммитит."""
    database.db_session.add(GarageContact(garage_id=garage.id, person_id=person_id, relation=relation,
                                          is_tenant=is_tenant))
    person = database.db_session.get(Person, person_id)
    audit.record(
        "garage_contact.add", entity_type="garage", entity_id=garage.id,
        summary=f"Гараж №{garage.number}: добавлено лицо для связи {person.full_name if person else person_id}"
                + (" (арендатор)" if is_tenant else ""),
    )


@bp.route("/<int:garage_id>/owners/add", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def add_owner(garage_id):
    garage = database.db_session.get(Garage, garage_id)
    person_id = int(request.form["person_id"])
    comment = (request.form.get("comment") or "").strip() or None
    try:
        share = parse_decimal(request.form["share"] or "1")
    except InvalidOperation:
        flash(_("Доля должна быть числом (например 0.5)."), "danger")
        return redirect(url_for("garages.detail", garage_id=garage_id))

    if not (0 < share <= 1):
        flash(_("Доля должна быть в диапазоне от 0 (не включая) до 1."), "danger")
        return redirect(url_for("garages.detail", garage_id=garage_id))

    add_garage_owner(garage, person_id, share, comment, g.user.id)
    database.db_session.commit()
    flash(_("Собственник добавлен/обновлён."), "success")
    return _redirect_after_link(garage_id, person_id)


@bp.route("/<int:garage_id>/owners/<int:ownership_id>/edit-share", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def update_owner_share(garage_id, ownership_id):
    ownership = database.db_session.get(GarageOwnership, ownership_id)
    if not ownership or ownership.garage_id != garage_id:
        abort(404)

    try:
        share = parse_decimal(request.form["share"])
    except (InvalidOperation, KeyError):
        flash(_("Доля должна быть числом (например 0.5)."), "danger")
        return redirect(url_for("garages.detail", garage_id=garage_id))

    if not (0 < share <= 1):
        flash(_("Доля должна быть в диапазоне от 0 (не включая) до 1."), "danger")
        return redirect(url_for("garages.detail", garage_id=garage_id))

    comment = (request.form.get("comment") or "").strip() or None
    ownership.share = share
    database.db_session.add(GarageOwnershipEvent(
        garage_id=garage_id, person_id=ownership.person_id, event_type=GarageOwnershipEventType.SHARE_CHANGED,
        share=share, comment=comment, created_by_user_id=g.user.id,
    ))
    audit.record(
        "garage_owner.share_change", f"Изменена доля собственника гаража №{ownership.garage.number}: {ownership.person.full_name} — {share}",
        entity_type="person", entity_id=ownership.person_id,
    )
    database.db_session.commit()
    flash(_("Доля обновлена."), "success")
    return redirect(url_for("garages.detail", garage_id=garage_id))


def _drop_contacts_of_ownerless(garage: Garage) -> int:
    """
    Лица для связи (родственники, доверенные, съёмщики) — это контакты
    тех, кто владел гаражом. Когда выбывают ВСЕ прежние собственники
    (выбыл единственный или последний из совладельцев, гараж целиком
    перешёл новому), они удаляются с карточки гаража — иначе новому
    собственнику достаются чужие телефоны. Сами люди не трогаются.
    Возвращает число удалённых. Не коммитит.
    """
    contacts = database.db_session.query(GarageContact).filter_by(garage_id=garage.id).all()
    for contact in contacts:
        database.db_session.delete(contact)
    if contacts:
        database.db_session.expire(garage, ["contacts"])
    return len(contacts)


def _remove_owner_and_redistribute(garage: Garage, ownership: GarageOwnership, reason: str | None, user_id: int,
                                   carry_balance: bool = False) -> None:
    """
    Общее ядро удаления собственника — используется и при ручном удалении
    с карточки гаража (remove_owner), и при архивации человека
    (persons.archive_person), чтобы поведение не расходилось в двух
    местах (см. явный запрос — синхронизация архивации с выбытием из
    собственников).

    Раньше (до этой правки) удаление собственника сразу же УДАЛЯЛО его
    лицевые счета по этому гаражу — вместе с историей начислений/платежей.
    Теперь счета не удаляются никогда — только обнуляются переносом
    остатка (если были другие собственники, см. ниже) — история остаётся
    доступной для справки («мало ли какие вопросы»), а при повторном
    появлении этого же человека как собственника _ensure_member_accounts
    сам найдёт и переиспользует существующий счёт, не заведёт дубль.

    Если были ДРУГИЕ собственники: их доли пересчитываются пропорционально
    друг другу (чтобы снова суммировались в 1 — «доля оставшихся»).
    Остаток лицевых счетов выбывшего по этому гаражу:
    - carry_balance=False (по умолчанию) — остаётся за выбывшим: взносы —
      личная обязанность того, кто был собственником в тот период, а
      переплата — его деньги; оставшийся совладелец за них не отвечает;
    - carry_balance=True — распределяется между оставшимися пропорционально
      новым долям (accounting.redistribute_member_account_balance) —
      наследство, согласие сторон.
    Счета выбывшего с нулевым (в т. ч. после переноса) остатком уходят в
    архив; с долгом/переплатой остаются активными, пока их не закроют.
    Если собственник был ЕДИНСТВЕННЫМ: ничего, кроме самой записи
    GarageOwnership и лиц для связи (_drop_contacts_of_ownerless), не трогаем — лицевые счета остаются на нём (активными)
    со всем, что на них есть — например, пока решается вопрос с
    наследством. Как только у гаража появится новый собственник, add_owner
    сам заархивирует эти счета и перенесёт остаток на новые — см.
    _archive_owner_accounts_and_reuse. До этого момента — гараж без
    собственника, это нормальное переходное состояние, автоматика ничего
    не решает за председателя.
    """
    database.db_session.add(GarageOwnershipEvent(
        garage_id=garage.id, person_id=ownership.person_id, event_type=GarageOwnershipEventType.REMOVED,
        share=None, comment=reason, created_by_user_id=user_id,
    ))
    co_owners = len(garage.ownerships) > 1
    dropped_contacts = 0 if co_owners else _drop_contacts_of_ownerless(garage)
    audit.record(
        "garage_owner.remove",
        f"{ownership.person.full_name} выбыл(а) из собственников гаража №{garage.number}"
        + (f" (причина: {reason})" if reason else "")
        + ((", остаток счетов перенесён на оставшихся" if carry_balance else ", остаток счетов остался за ним")
           if co_owners else "")
        + (f", удалены лица для связи: {dropped_contacts}" if dropped_contacts else ""),
        entity_type="person", entity_id=ownership.person_id,
    )

    remaining = [o for o in garage.ownerships if o.id != ownership.id]
    if remaining:
        total_remaining_share = sum((o.share for o in remaining), Decimal("0"))
        if total_remaining_share > 0:
            new_shares = split_amount_by_shares(
                Decimal("1"), {o.person_id: (o.share / total_remaining_share) for o in remaining},
                precision=Decimal("0.00001"),
            )
            for o in remaining:
                new_share = new_shares[o.person_id]
                if new_share != o.share:
                    database.db_session.add(GarageOwnershipEvent(
                        garage_id=garage.id, person_id=o.person_id, event_type=GarageOwnershipEventType.SHARE_CHANGED,
                        share=new_share, created_by_user_id=user_id,
                        comment=_("Автоматический пересчёт доли при выбытии {name}").format(name=ownership.person.full_name),
                    ))
                    o.share = new_share

            departing_accounts = (
                database.db_session.query(MemberAccount)
                .filter_by(garage_id=garage.id, person_id=ownership.person_id, is_archived=False)
                .all()
            )
            for acc in departing_accounts:
                if carry_balance:
                    redistribute_member_account_balance(acc, new_shares)
                    database.db_session.flush()
                    database.db_session.expire(acc, ["charges", "payments"])
                if balance(acc) == 0:
                    acc.is_archived = True
    # else: единственный собственник — лицевые счета не трогаем вовсе.

    database.db_session.delete(ownership)


def transfer_owner(garage: Garage, ownership: GarageOwnership, new_person_id: int, carry_balance: bool,
                   comment: str | None, user_id: int) -> None:
    """
    Смена собственника: доля ownership целиком переходит new_person_id
    (продажа, дарение, наследство — см. applications.transfer, смена по
    заявлению). В отличие от «удалить + добавить» руками, доля не делится
    между оставшимися содольщиками (_remove_owner_and_redistribute), а
    уходит именно новому собственнику.

    Лицевые счета прежнего собственника по гаражу:
    - carry_balance=True — остаток (долг/переплата) переходит на счета
      нового собственника, старые счета архивируются. Если прежний был
      единственным — новый получает те же номера счетов (как при обычном
      добавлении собственника в гараж без собственников,
      _archive_owner_accounts_and_reuse); если были содольщики — новые
      номера (next_owner_index).
    - carry_balance=False — счета прежнего остаются за ним как есть
      (активными, с долгом/историей — как при выбытии единственного
      собственника), новому заводятся свои, с новыми номерами.
    Если новый собственник уже совладелец этого гаража — доли
    складываются, остаток переносится на его существующие счета.
    Не коммитит.
    """
    old_person = ownership.person
    share = ownership.share
    sole = len(garage.ownerships) == 1
    old_accounts = (
        database.db_session.query(MemberAccount)
        .filter_by(garage_id=garage.id, person_id=old_person.id, is_archived=False)
        .all()
    )
    existing_new = next((o for o in garage.ownerships if o.person_id == new_person_id), None)
    new_person = database.db_session.get(Person, new_person_id)

    database.db_session.add(GarageOwnershipEvent(
        garage_id=garage.id, person_id=old_person.id, event_type=GarageOwnershipEventType.REMOVED,
        share=None, comment=comment, created_by_user_id=user_id,
    ))
    garage.ownerships.remove(ownership)
    database.db_session.delete(ownership)
    database.db_session.flush()
    # единственный собственник передал гараж целиком — его контакты не нужны новому
    dropped_contacts = _drop_contacts_of_ownerless(garage) if sole else 0

    if existing_new is not None:
        existing_new.share = existing_new.share + share
        database.db_session.add(GarageOwnershipEvent(
            garage_id=garage.id, person_id=new_person_id, event_type=GarageOwnershipEventType.SHARE_CHANGED,
            share=existing_new.share, comment=comment, created_by_user_id=user_id,
        ))
    else:
        database.db_session.add(GarageOwnership(garage_id=garage.id, person_id=new_person_id, share=share))
        database.db_session.add(GarageOwnershipEvent(
            garage_id=garage.id, person_id=new_person_id, event_type=GarageOwnershipEventType.ADDED,
            share=share, comment=comment, created_by_user_id=user_id,
        ))
    database.db_session.flush()

    if carry_balance and sole:
        # Гараж формально остался без собственников — тот же путь, что и
        # add_owner в этом случае: архив старых счетов, те же номера новому,
        # перенос остатка.
        _archive_owner_accounts_and_reuse(garage, new_person_id)
    else:
        if existing_new is None:
            _ensure_member_accounts(garage, new_person_id, next_owner_index(garage.id))
            database.db_session.flush()
        if carry_balance:
            for old_account in old_accounts:
                new_account = (
                    database.db_session.query(MemberAccount)
                    .filter_by(garage_id=garage.id, person_id=new_person_id,
                               fee_type_id=old_account.fee_type_id, is_archived=False)
                    .first()
                )
                if new_account is None:
                    continue
                transfer_member_account_balance(old_account, new_account)
                old_account.is_archived = True
    ensure_personal_member_accounts(new_person_id)

    audit.record(
        "garage_owner.transfer",
        f"Гараж №{garage.number}: доля {share} перешла от {old_person.full_name} к {new_person.full_name}"
        + (", остаток счетов перенесён" if carry_balance else ", остаток счетов остался за прежним собственником")
        + (f" ({comment})" if comment else "")
        + (f", удалены лица для связи: {dropped_contacts}" if dropped_contacts else ""),
        entity_type="garage", entity_id=garage.id,
    )


@bp.route("/<int:garage_id>/owners/<int:ownership_id>/remove", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def remove_owner(garage_id, ownership_id):
    ownership = database.db_session.get(GarageOwnership, ownership_id)
    if ownership and ownership.garage_id == garage_id:
        comment = (request.form.get("comment") or "").strip() or None
        _remove_owner_and_redistribute(ownership.garage, ownership, comment, g.user.id,
                                       carry_balance=bool(request.form.get("carry_balance")))
        database.db_session.commit()
        flash(_("Собственник удалён."), "success")
    return redirect(url_for("garages.detail", garage_id=garage_id))


@bp.route("/<int:garage_id>/ownership-history")
@roles_required(RoleEnum.BOARD)
def ownership_history(garage_id):
    """Полная история изменений собственников гаража — append-only журнал
    (см. models.GarageOwnershipEvent), отдельная страница, а не вкладка на
    самой карточке гаража, чтобы не перегружать и без того длинную
    страницу; печатная (кнопка «Печать», как на pd4/persons.statement)."""
    garage = database.db_session.get(Garage, garage_id)
    if garage is None:
        flash(_("Гараж не найден."), "danger")
        return redirect(url_for("garages.list_garages"))
    events = (
        database.db_session.query(GarageOwnershipEvent)
        .filter_by(garage_id=garage.id)
        .options(joinedload(GarageOwnershipEvent.person), joinedload(GarageOwnershipEvent.created_by))
        .order_by(GarageOwnershipEvent.created_at.desc(), GarageOwnershipEvent.id.desc())
        .all()
    )
    return render_template("garages/ownership_history.html", garage=garage, events=events, today=dt.date.today())


@bp.route("/<int:garage_id>/contacts/add", methods=["POST"])
@login_required
def add_contact(garage_id):
    garage = database.db_session.get(Garage, garage_id)
    if garage is None:
        abort(404)
    if not is_board():
        abort(403)
    person_id = int(request.form["person_id"])
    relation = request.form.get("relation") or None
    is_tenant = request.form.get("is_tenant") == "1"
    add_garage_contact(garage, person_id, relation, is_tenant)
    database.db_session.commit()
    flash(_("Контактное лицо добавлено."), "success")
    return _redirect_after_link(garage_id, person_id)


def _redirect_after_link(garage_id: int, person_id: int):
    """Добавили человека в гараж с его карточки (подсказка «в имени указан
    гараж», persons.garage_link_suggestions) — туда и возвращаемся."""
    if request.form.get("return_to") == "person":
        return redirect(url_for("persons.detail", person_id=person_id))
    return redirect(url_for("garages.detail", garage_id=garage_id))


@bp.route("/<int:garage_id>/contacts/<int:contact_id>/edit", methods=["POST"])
@login_required
def edit_contact(garage_id, contact_id):
    """Изменить лицо для связи (человека и/или отношение) без удаления и
    повторного добавления — та же пара полей, что и при добавлении."""
    garage = database.db_session.get(Garage, garage_id)
    if garage is None:
        abort(404)
    if not is_board():
        abort(403)
    contact = database.db_session.get(GarageContact, contact_id)
    if contact is None or contact.garage_id != garage_id:
        abort(404)
    contact.person_id = int(request.form["person_id"])
    contact.relation = request.form.get("relation") or None
    contact.is_tenant = request.form.get("is_tenant") == "1"
    audit.record(
        "garage_contact.edit", entity_type="garage", entity_id=garage.id,
        summary=f"Гараж №{garage.number}: изменено лицо для связи"
                + (" (арендатор)" if contact.is_tenant else ""),
    )
    database.db_session.commit()
    flash(_("Контактное лицо изменено."), "success")
    return redirect(url_for("garages.detail", garage_id=garage_id))


@bp.route("/<int:garage_id>/contacts/<int:contact_id>/remove", methods=["POST"])
@login_required
def remove_contact(garage_id, contact_id):
    garage = database.db_session.get(Garage, garage_id)
    if garage is None:
        abort(404)
    if not is_board():
        abort(403)
    contact = database.db_session.get(GarageContact, contact_id)
    if contact and contact.garage_id == garage_id:
        database.db_session.delete(contact)
        audit.record(
            "garage_contact.remove", entity_type="garage", entity_id=garage.id,
            summary=f"Гараж №{garage.number}: удалено лицо для связи",
        )
        database.db_session.commit()
        flash(_("Контактное лицо удалено."), "success")
    return redirect(url_for("garages.detail", garage_id=garage_id))


@bp.route("/<int:garage_id>/abandoned", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def set_abandoned(garage_id):
    """Отметить гараж заброшенным (abandoned=1) или снять отметку. Отдельно
    от формы гаража: старые начисления и коэффициент не меняются."""
    garage = database.db_session.get(Garage, garage_id)
    if garage is None:
        abort(404)
    wanted = request.form.get("abandoned") == "1"
    if garage.abandoned != wanted:
        garage.abandoned = wanted
        audit.record("garage.abandoned", f"Гараж №{garage.number} " + (
            "отмечен заброшенным" if wanted else "больше не заброшенный"),
            entity_type="garage", entity_id=garage.id)
        database.db_session.commit()
    flash(_("Изменения сохранены."), "success")
    return redirect(url_for("garages.detail", garage_id=garage_id))


@bp.route("/<int:garage_id>/power-off", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def set_power_off(garage_id):
    """Отметить гараж отключённым от сети (power_off=1) или снова
    подключённым. Счётчик, показания и прежние начисления не меняются."""
    garage = database.db_session.get(Garage, garage_id)
    if garage is None:
        abort(404)
    wanted = request.form.get("power_off") == "1"
    if garage.power_off != wanted:
        garage.power_off = wanted
        audit.record("garage.power_off", f"Гараж №{garage.number} " + (
            "отключён от сети" if wanted else "снова подключён к сети"),
            entity_type="garage", entity_id=garage.id)
        database.db_session.commit()
    flash(_("Изменения сохранены."), "success")
    # Кнопка в шапке страницы — остаёмся на той же вкладке.
    return redirect(url_for("garages.detail", garage_id=garage_id, tab=request.form.get("tab") or None))


@bp.route("/<int:garage_id>/comment", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def update_comment(garage_id):
    """Комментарий к гаражу видит и меняет только правление — это внутренние заметки, не для собственников."""
    garage = database.db_session.get(Garage, garage_id)
    if garage is None:
        abort(404)
    garage.comment = request.form.get("comment") or None
    database.db_session.commit()
    flash(_("Комментарий обновлён."), "success")
    return redirect(request.referrer or url_for("garages.detail", garage_id=garage_id))


# ---------------------------------------------------------------------------
# Фото гаража
# ---------------------------------------------------------------------------

ALLOWED_PHOTO_EXT = {".jpg", ".jpeg", ".png", ".webp", ".gif"}


@bp.route("/<int:garage_id>/photos/add", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def add_photo(garage_id):
    garage = database.db_session.get(Garage, garage_id)
    if garage is None:
        abort(404)

    upload = request.files.get("file")
    if not upload or not upload.filename:
        flash(_("Выберите файл фотографии."), "danger")
        return redirect(url_for("garages.detail", garage_id=garage_id))

    ext = os.path.splitext(upload.filename)[1].lower()
    if ext not in ALLOWED_PHOTO_EXT:
        flash(_("Поддерживаются только изображения (jpg, png, webp, gif)."), "danger")
        return redirect(url_for("garages.detail", garage_id=garage_id))

    stored_name = save_upload(upload, current_app.config["UPLOAD_FOLDER"], allowed_ext=ALLOWED_PHOTO_EXT)

    photo = GaragePhoto(garage_id=garage.id, file_path=stored_name, caption=request.form.get("caption") or None)
    database.db_session.add(photo)
    audit.record("garage_photo.add", f"Гараж №{garage.number}: добавлено фото", entity_type="garage", entity_id=garage.id)
    database.db_session.commit()
    flash(_("Фото добавлено."), "success")
    return redirect(url_for("garages.detail", garage_id=garage_id))


@bp.route("/<int:garage_id>/photos/<int:photo_id>/edit", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def edit_photo(garage_id, photo_id):
    photo = database.db_session.get(GaragePhoto, photo_id)
    if photo is None or photo.garage_id != garage_id:
        abort(404)

    photo.caption = request.form.get("caption") or None

    upload = request.files.get("file")
    if upload and upload.filename:
        ext = os.path.splitext(upload.filename)[1].lower()
        if ext not in ALLOWED_PHOTO_EXT:
            flash(_("Поддерживаются только изображения (jpg, png, webp, gif)."), "danger")
            return redirect(url_for("garages.detail", garage_id=garage_id))
        old_path = os.path.join(current_app.config["UPLOAD_FOLDER"], photo.file_path)
        if os.path.exists(old_path):
            os.remove(old_path)
        remove_thumbnails(photo.file_path, current_app.config["THUMB_FOLDER"])
        photo.file_path = save_upload(upload, current_app.config["UPLOAD_FOLDER"], allowed_ext=ALLOWED_PHOTO_EXT)

    audit.record(
        "garage_photo.edit", f"Гараж №{photo.garage.number}: изменено фото", entity_type="garage", entity_id=garage_id,
    )
    database.db_session.commit()
    flash(_("Фото обновлено."), "success")
    return redirect(url_for("garages.detail", garage_id=garage_id))


@bp.route("/<int:garage_id>/photos/<int:photo_id>/remove", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def remove_photo(garage_id, photo_id):
    photo = database.db_session.get(GaragePhoto, photo_id)
    if photo is None or photo.garage_id != garage_id:
        abort(404)

    file_path = os.path.join(current_app.config["UPLOAD_FOLDER"], photo.file_path)
    if os.path.exists(file_path):
        os.remove(file_path)
    remove_thumbnails(photo.file_path, current_app.config["THUMB_FOLDER"])
    audit.record(
        "garage_photo.remove", f"Гараж №{photo.garage.number}: удалено фото", entity_type="garage", entity_id=garage_id,
    )
    database.db_session.delete(photo)
    database.db_session.commit()
    flash(_("Фото удалено."), "success")
    return redirect(url_for("garages.detail", garage_id=garage_id))


@bp.route("/photos/<int:photo_id>/file")
@login_required
def photo_file(photo_id):
    photo = database.db_session.get(GaragePhoto, photo_id)
    if photo is None:
        abort(404)
    if not is_owner_or_board(photo.garage):
        abort(403)
    return send_from_directory(current_app.config["UPLOAD_FOLDER"], photo.file_path)


@bp.route("/photos/<int:photo_id>/thumb")
@login_required
def photo_thumb(photo_id):
    """Уменьшенное фото гаража — для оффлайн-режима (app/offline.py кладёт
    его в слепок, store.js — на телефон). Адрес с ?v= от имени файла:
    заменили фото — адрес новый, телефон докачает."""
    photo = database.db_session.get(GaragePhoto, photo_id)
    if photo is None:
        abort(404)
    if not is_owner_or_board(photo.garage):
        abort(403)
    src = safe_join(current_app.config["UPLOAD_FOLDER"], photo.file_path)
    if src is None or not os.path.isfile(src):
        abort(404)
    path = thumbnail(src, current_app.config["THUMB_FOLDER"]) or src
    return send_file(path, max_age=0)


# ---------------------------------------------------------------------------
# Документы гаража (технический план, выписка из ЕГРН, межевание и т.п.)
# ---------------------------------------------------------------------------

@bp.route("/<int:garage_id>/documents/add", methods=["POST"])
@login_required
def add_document_photo(garage_id):
    """Загрузка документа по гаражу — доступна собственнику ИЛИ правлению
    (is_owner_or_board, как у контактов): такие документы обычно на руках
    именно у собственника, не у правления. В отличие от фото гаража,
    разрешён и PDF/DOC/XLS (save_upload с DEFAULT_ALLOWED_EXT)."""
    garage = database.db_session.get(Garage, garage_id)
    if garage is None:
        abort(404)
    if not is_owner_or_board(garage):
        abort(403)

    upload = request.files.get("file")
    if not upload or not upload.filename:
        flash(_("Выберите файл документа."), "danger")
        return redirect(url_for("garages.detail", garage_id=garage_id))

    stored_name = save_upload(upload, current_app.config["UPLOAD_FOLDER"])
    if not stored_name:
        flash(_("Недопустимый тип файла."), "danger")
        return redirect(url_for("garages.detail", garage_id=garage_id))

    try:
        doc_type = GarageDocumentType(request.form.get("doc_type"))
    except ValueError:
        doc_type = GarageDocumentType.OTHER

    doc = GarageDocumentPhoto(
        garage_id=garage.id, doc_type=doc_type, original_filename=upload.filename,
        file_path=stored_name, comment=request.form.get("comment") or None, author_id=g.user.id,
    )
    database.db_session.add(doc)
    audit.record(
        "garage_document.add", entity_type="garage", entity_id=garage.id,
        summary=f"Гараж №{garage.number}: загружен документ «{upload.filename}»",
    )
    database.db_session.commit()
    flash(_("Документ добавлен."), "success")
    return redirect(url_for("garages.detail", garage_id=garage_id))


@bp.route("/<int:garage_id>/documents/<int:document_id>/remove", methods=["POST"])
@login_required
def remove_document_photo(garage_id, document_id):
    garage = database.db_session.get(Garage, garage_id)
    if garage is None:
        abort(404)
    if not is_owner_or_board(garage):
        abort(403)
    doc = database.db_session.get(GarageDocumentPhoto, document_id)
    if doc is None or doc.garage_id != garage_id:
        abort(404)

    file_path = os.path.join(current_app.config["UPLOAD_FOLDER"], doc.file_path)
    if os.path.exists(file_path):
        os.remove(file_path)
    audit.record(
        "garage_document.remove", entity_type="garage", entity_id=garage.id,
        summary=f"Гараж №{garage.number}: удалён документ «{doc.original_filename}»",
    )
    database.db_session.delete(doc)
    database.db_session.commit()
    flash(_("Документ удалён."), "success")
    return redirect(url_for("garages.detail", garage_id=garage_id))


@bp.route("/documents/<int:document_id>/<original_filename>")
@login_required
def document_photo_file(document_id, original_filename):
    """?inline=1 — показать в браузере (миниатюра/просмотр картинки или PDF
    на карточке гаража), иначе — скачать."""
    doc = database.db_session.get(GarageDocumentPhoto, document_id)
    if doc is None:
        abort(404)
    if not is_owner_or_board(doc.garage):
        abort(403)
    inline = bool(request.args.get("inline")) and (doc.is_image or doc.is_pdf)
    return send_file(
        os.path.join(current_app.config["UPLOAD_FOLDER"], doc.file_path),
        as_attachment=not inline,
        download_name=doc.original_filename,
    )


# ---------------------------------------------------------------------------
# Электричество: счётчики и показания
# ---------------------------------------------------------------------------

@bp.route("/<int:garage_id>/electricity/meter/add", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def add_electricity_meter(garage_id):
    garage = database.db_session.get(Garage, garage_id)
    if garage is None:
        abort(404)

    f = request.form
    installed = f.get("installed_date")
    sealed = f.get("sealed_date")
    initial_reading = f.get("initial_reading")

    meter = ElectricityMeter(
        garage_id=garage.id,
        meter_number=f["meter_number"],
        installed_date=dt.date.fromisoformat(installed) if installed else None,
        sealed_date=dt.date.fromisoformat(sealed) if sealed else None,
        initial_reading=parse_decimal(initial_reading) if initial_reading else None,
        meter_seal_number=f.get("meter_seal_number") or None,
        breaker_seal_number=f.get("breaker_seal_number") or None,
        serial_handwritten=bool(f.get("serial_handwritten")),
        comment=f.get("comment") or None,
    )
    database.db_session.add(meter)
    audit.record("electricity_meter.add", f"Добавлен счётчик гаража №{garage.number}: {meter.meter_number}", entity_type="garage", entity_id=garage.id)
    database.db_session.commit()
    flash(_("Счётчик добавлен."), "success")
    return redirect(url_for("garages.detail", garage_id=garage_id, tab="account"))


@bp.route("/<int:garage_id>/electricity/meter/<int:meter_id>/edit", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def edit_electricity_meter(garage_id, meter_id):
    garage = database.db_session.get(Garage, garage_id)
    if garage is None:
        abort(404)

    meter = database.db_session.get(ElectricityMeter, meter_id)
    if meter is None or meter.garage_id != garage_id:
        abort(404)

    f = request.form
    installed = f.get("installed_date")
    sealed = f.get("sealed_date")
    initial_reading = f.get("initial_reading")

    meter.meter_number = f["meter_number"]
    meter.installed_date = dt.date.fromisoformat(installed) if installed else None
    meter.sealed_date = dt.date.fromisoformat(sealed) if sealed else None
    meter.initial_reading = parse_decimal(initial_reading) if initial_reading else None
    meter.meter_seal_number = f.get("meter_seal_number") or None
    meter.breaker_seal_number = f.get("breaker_seal_number") or None
    meter.serial_handwritten = bool(f.get("serial_handwritten"))
    meter.comment = f.get("comment") or None

    audit.record("electricity_meter.edit", f"Изменён счётчик гаража №{garage.number}: {meter.meter_number}", entity_type="garage", entity_id=garage.id)
    database.db_session.commit()
    flash(_("Счётчик обновлён."), "success")
    return redirect(url_for("garages.detail", garage_id=garage_id, tab="account"))


@bp.route("/<int:garage_id>/electricity/meter/<int:meter_id>/delete", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def delete_electricity_meter(garage_id, meter_id):
    garage = database.db_session.get(Garage, garage_id)
    if garage is None:
        abort(404)

    meter = database.db_session.get(ElectricityMeter, meter_id)
    if meter is None or meter.garage_id != garage_id:
        abort(404)

    if meter.readings:
        flash(_("Нельзя удалить счётчик, по которому уже есть показания."), "danger")
        return redirect(url_for("garages.detail", garage_id=garage_id, tab="account"))

    audit.record("electricity_meter.delete", f"Удалён счётчик гаража №{garage.number}: {meter.meter_number}", entity_type="garage", entity_id=garage.id)
    database.db_session.delete(meter)
    database.db_session.commit()
    flash(_("Счётчик удалён."), "success")
    return redirect(url_for("garages.detail", garage_id=garage_id, tab="account"))


@bp.route("/<int:garage_id>/electricity/reading/add", methods=["POST"])
@login_required
def add_electricity_reading(garage_id):
    garage = database.db_session.get(Garage, garage_id)
    if garage is None:
        abort(404)
    if not is_owner_or_board(garage):
        abort(403)

    current = _current_meter(garage)
    if current is None:
        flash(_("Сначала добавьте счётчик."), "danger")
        return redirect(url_for("garages.detail", garage_id=garage_id))

    f = request.form
    reading_value = parse_decimal(f["reading"])
    reading_date = dt.date.today()
    # Правление может внести показания задним числом (сняли вовремя, а
    # внесли позже) — тариф, вычет по узлам и год начисления ниже и так
    # считаются от reading_date. Собственник — только на сегодня.
    if is_board() and f.get("reading_date"):
        try:
            reading_date = dt.date.fromisoformat(f["reading_date"])
        except ValueError:
            flash(_("Некорректная дата снятия показаний."), "danger")
            return redirect(url_for("garages.detail", garage_id=garage_id, tab="account"))

    if find_same_reading(current, reading_value, reading_date):
        flash(_("Эти показания на эту дату уже внесены."), "success")
        return redirect(url_for("garages.detail", garage_id=garage_id, tab="account"))
    try:
        _reading, amount = record_electricity_reading(
            garage, current, reading_value, reading_date, f.get("comment") or None,
        )
    except ReadingError as e:
        flash(str(e), "danger")
        return redirect(url_for("garages.detail", garage_id=garage_id, tab="account"))
    database.db_session.commit()

    flash(reading_message(amount), "warning" if amount is None else "success")
    return redirect(url_for("garages.detail", garage_id=garage_id, tab="account"))


class ReadingError(ValueError):
    """Показания не прошли проверку — текст уже переведён, для flash/JSON."""


def latest_reading(meter: ElectricityMeter):
    """Последнее (по дате) показание счётчика или None."""
    return (
        database.db_session.query(ElectricityReading)
        .filter_by(meter_id=meter.id)
        .order_by(ElectricityReading.reading_date.desc(), ElectricityReading.id.desc())
        .first()
    )


SAME_READING_DAYS = 31


def find_same_reading(meter, reading_value, reading_date, with_photo=False):
    """Последнее показание, если вносят его же ещё раз: на ту же дату либо
    (with_photo) фото к показанию, внесённому цифрами, — не дальше
    SAME_READING_DAYS дней. Тогда новое показание не нужно: фото
    прикладывают к найденному. Иначе None."""
    last = latest_reading(meter)
    if last is None or last.reading != reading_value or reading_date > dt.date.today():
        return None
    if with_photo:
        return last if last.photo is None and abs((reading_date - last.reading_date).days) <= SAME_READING_DAYS else None
    return last if last.reading_date == reading_date else None


def reading_message(amount) -> str:
    """Что ответить после record_electricity_reading."""
    if amount is None:
        return _("Показания внесены. Сумма не рассчитана — задайте тариф на странице «Электроэнергия».")
    if not amount:
        return _("Показания внесены, расхода нет.")
    return _("Показания внесены, начислено {amount} ₽.", amount=amount)


def record_electricity_reading(garage, current, reading_value, reading_date, comment=None):
    """Проверяет и вносит показания текущего счётчика гаража с начислением
    (общая часть формы «Внести показания» и показаний по фото,
    app/meter_photos.py). Возвращает (reading, amount); amount 0 — расхода с
    прошлого раза нет (те же показания), начисления тогда тоже нет. При
    ошибке проверки — ReadingError. Не коммитит: коммит — за вызывающим (вместе со своими
    изменениями, например привязкой фото)."""
    if garage.power_off:
        raise ReadingError(_("Гараж №{number} отключён от сети — сначала отметьте, что он снова подключён.", number=garage.number))
    # предыдущее показание этого счётчика (по дате) — или начальные показания счётчика, если это первая запись
    previous = latest_reading(current)
    baseline = previous.reading if previous else current.initial_reading

    # Только ПОСЛЕ последнего показания: вставка в середину истории
    # потребовала бы пересчитать следующее показание и его (возможно, уже
    # оплаченное) начисление — такого пересчёта здесь нет.
    earliest = previous.reading_date if previous else current.installed_date
    if reading_date > dt.date.today():
        raise ReadingError(_("Дата снятия показаний не может быть в будущем."))
    if earliest is not None and reading_date < earliest:
        raise ReadingError(_(
            "Дата снятия показаний не может быть раньше {date} — даты предыдущего показания (или установки счётчика).",
            date=audit.format_date(earliest),
        ))
    if baseline is not None and reading_value < baseline:
        raise ReadingError(_(
            "Показания не могут быть меньше предыдущих ({baseline}). Если счётчик был заменён, сначала внесите новый прибор учёта.",
            baseline=str(baseline.quantize(Decimal("0.01"))),
        ))

    # Локальный импорт — избегаем цикла garages<->control_meters (control_meters
    # сам импортирует _current_meter из garages, см. app/control_meters.py).
    from . import control_meters

    amount = None
    deduction = None
    self_kwh = Decimal("0")
    tariff = current_tariff(ElectricityTariffKind.MEMBER, reading_date)
    tariff_rate = garage_electricity_rate(garage, tariff)
    if baseline is not None:
        delta = reading_value - baseline
        date_from = previous.reading_date if previous else current.installed_date
        deduction, is_partial = (
            control_meters.garage_supplied_nodes_delta(garage, date_from, reading_date)
            if date_from is not None else (Decimal("0"), False)
        )
        net_delta = delta - deduction
        self_kwh = meter_self_consumption_kwh(garage, date_from, reading_date)
        if tariff_rate is not None and (net_delta > 0 or delta == 0):
            amount = ((max(net_delta, Decimal("0")) + self_kwh) * tariff_rate).quantize(Decimal("0.01"))
        if deduction or is_partial:
            deduction_note = _(
                "За вычетом {deduction} кВт·ч по узлу(ам), запитанным через этот гараж.",
                deduction=str(deduction.quantize(Decimal("0.01"))),
            )
            if is_partial:
                deduction_note += " " + _(
                    "Не все такие узлы имеют свежие показания — вычет может быть занижен."
                )
            comment = f"{comment}\n{deduction_note}" if comment else deduction_note

    reading = ElectricityReading(
        meter_id=current.id,
        reading=reading_value,
        reading_date=reading_date,
        amount=amount,
        tariff=tariff_rate,
        control_meter_deduction=deduction if deduction else None,
        meter_self_consumption=self_kwh if self_kwh else None,
        comment=comment,
    )
    database.db_session.add(reading)
    database.db_session.flush()  # получить reading.id для связи с начислением

    if amount:
        electricity_fee_type = database.db_session.query(FeeType).filter_by(code="electricity").first()
        if electricity_fee_type is not None:
            database.db_session.add(Charge(
                garage_id=garage.id,
                fee_type_id=electricity_fee_type.id,
                year=reading_date.year,
                amount=amount,
                reading_id=reading.id,
                comment=_("Начислено по показаниям от {date}", date=reading_date.isoformat()),
            ))
            database.db_session.flush()
            reallocate_garage_charges(garage)

    audit.record(
        "electricity_reading.add",
        f"Внесены показания счётчика гаража №{garage.number}: {reading_value}"
        + (f" (задним числом, на {audit.format_date(reading_date)})" if reading_date != dt.date.today() else "")
        + (f", начислено {audit.format_amount(amount)}" if amount else ""),
        entity_type="garage", entity_id=garage.id,
    )
    return reading, amount


@bp.route("/<int:garage_id>/electricity/readings/last/edit", methods=["POST"])
@login_required
def edit_last_reading(garage_id):
    garage = database.db_session.get(Garage, garage_id)
    if garage is None:
        abort(404)
    if not is_chairman():
        abort(403)

    current = _current_meter(garage)
    if current is None:
        abort(404)

    last_reading = (
        database.db_session.query(ElectricityReading)
        .filter_by(meter_id=current.id)
        .order_by(ElectricityReading.reading_date.desc(), ElectricityReading.id.desc())
        .first()
    )
    if last_reading is None:
        abort(404)

    f = request.form
    try:
        new_value = parse_decimal(f["reading"])
    except InvalidOperation:
        flash(_("Некорректное значение показаний."), "danger")
        return redirect(url_for("garages.detail", garage_id=garage_id, tab="account"))

    previous = (
        database.db_session.query(ElectricityReading)
        .filter_by(meter_id=current.id)
        .filter(ElectricityReading.id != last_reading.id)
        .order_by(ElectricityReading.reading_date.desc(), ElectricityReading.id.desc())
        .first()
    )
    baseline = previous.reading if previous else current.initial_reading

    if baseline is not None and new_value < baseline:
        flash(_(
            "Показания не могут быть меньше предыдущих ({baseline}).",
            baseline=str(baseline.quantize(Decimal("0.01"))),
        ), "danger")
        return redirect(url_for("garages.detail", garage_id=garage_id, tab="account"))

    tariff_rate = last_reading.tariff
    if tariff_rate is None:
        tariff = current_tariff(ElectricityTariffKind.MEMBER, last_reading.reading_date)
        tariff_rate = garage_electricity_rate(garage, tariff)

    # Локальный импорт — избегаем цикла garages<->control_meters (control_meters
    # сам импортирует _current_meter из garages, см. app/control_meters.py).
    from . import control_meters

    date_from = previous.reading_date if previous else current.installed_date
    deduction = Decimal("0")
    if baseline is not None and date_from is not None:
        deduction, _is_partial = control_meters.garage_supplied_nodes_delta(garage, date_from, last_reading.reading_date)

    amount = None
    if baseline is not None and tariff_rate is not None:
        delta = new_value - baseline
        net_delta = delta - deduction
        if net_delta > 0 or delta == 0:
            # Самопотребление счётчика — как при внесении (дата не меняется).
            amount = ((max(net_delta, Decimal("0")) + (last_reading.meter_self_consumption or Decimal("0"))) * tariff_rate
                      ).quantize(Decimal("0.01")) or None

    last_reading.reading = new_value
    last_reading.tariff = tariff_rate
    last_reading.control_meter_deduction = deduction if deduction else None
    if f.get("comment") is not None:
        last_reading.comment = f.get("comment") or None

    charge = last_reading.charge
    if amount is not None:
        if charge is not None:
            charge.amount = amount
        else:
            electricity_fee_type = database.db_session.query(FeeType).filter_by(code="electricity").first()
            if electricity_fee_type is not None:
                database.db_session.add(Charge(
                    garage_id=garage.id,
                    fee_type_id=electricity_fee_type.id,
                    year=last_reading.reading_date.year,
                    amount=amount,
                    reading_id=last_reading.id,
                    comment=_("Начислено по показаниям от {date}", date=last_reading.reading_date.isoformat()),
                ))
    elif charge is not None:
        garage.charges.remove(charge)

    audit.record(
        "electricity_reading.edit_last",
        f"Председатель исправил(а) последнее показание счётчика гаража №{garage.number} на {new_value}"
        + (f", начисление обновлено на {audit.format_amount(amount)}" if amount is not None
           else ", связанное начисление удалено" if charge is not None else ""),
        entity_type="garage", entity_id=garage.id,
    )
    database.db_session.flush()
    reallocate_garage_charges(garage)
    database.db_session.commit()
    flash(_("Последнее показание исправлено."), "success")
    return redirect(url_for("garages.detail", garage_id=garage_id, tab="account"))


# ---------------------------------------------------------------------------
# Номер счёта
# ---------------------------------------------------------------------------

@bp.route("/<int:garage_id>/account/number", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def update_account_number(garage_id):
    garage = database.db_session.get(Garage, garage_id)
    if garage is None:
        abort(404)
    account = garage.account
    if account is None:
        abort(404)
    account.account_number = request.form["account_number"].strip()
    audit.record(
        "member_account.number_change", entity_type="garage", entity_id=garage.id,
        summary=f"Гараж №{garage.number}: номер лицевого счёта изменён на {account.account_number}",
    )
    try:
        database.db_session.commit()
    except Exception:
        database.db_session.rollback()
        flash(_("Такой номер счёта уже используется."), "danger")
        return redirect(url_for("garages.detail", garage_id=garage_id, tab="account"))
    flash(_("Номер счёта обновлён."), "success")
    return redirect(url_for("garages.detail", garage_id=garage_id, tab="account"))


# ---------------------------------------------------------------------------
# Гаражные начисления и платежи
# ---------------------------------------------------------------------------

@bp.route("/<int:garage_id>/charges/add", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def add_charge(garage_id):
    garage = database.db_session.get(Garage, garage_id)
    if garage is None:
        abort(404)

    f = request.form
    charge = Charge(
        garage_id=garage.id,
        fee_type_id=int(f["fee_type_id"]),
        year=int(f["year"]),
        amount=parse_decimal(f["amount"]),
    )
    database.db_session.add(charge)
    database.db_session.flush()
    reallocate_garage_charges(garage)
    audit.record(
        "charge.create", entity_type="garage", entity_id=garage.id,
        summary=f"Начисление {audit.format_amount(charge.amount)} на гараж №{garage.number}, {f['year']} год",
    )
    database.db_session.commit()
    flash(_("Начисление добавлено."), "success")
    return redirect(url_for("garages.detail", garage_id=garage_id, tab="account"))


@bp.route("/<int:garage_id>/payments/add", methods=["POST"])
@login_required
def add_payment(garage_id):
    garage = database.db_session.get(Garage, garage_id)
    if garage is None:
        abort(404)
    if not is_privileged():
        abort(403)

    f = request.form
    payment = Payment(
        garage_id=garage.id,
        date=dt.date.fromisoformat(f["date"]),
        amount=parse_decimal(f["amount"]),
        payer_person_id=int(f["payer_person_id"]) if f.get("payer_person_id") else None,
        comment=f.get("comment") or None,
    )
    database.db_session.add(payment)
    database.db_session.flush()
    reallocate_garage_charges(garage)
    audit.record(
        "payment.create", entity_type="garage", entity_id=garage.id,
        summary=f"Платёж {audit.format_amount(payment.amount)} на гараж №{garage.number} "
                f"от {audit.format_date(payment.date)}",
    )
    database.db_session.commit()
    flash(_("Платёж зарегистрирован."), "success")
    return redirect(url_for("garages.detail", garage_id=garage_id, tab="account"))


@bp.route("/<int:garage_id>/payments/<int:payment_id>/edit", methods=["POST"])
@login_required
def edit_payment(garage_id, payment_id):
    """Правка платежа за электроэнергию (app/payment_edit.py) — доступ как у add_payment."""
    if not is_privileged():
        abort(403)
    garage = database.db_session.get(Garage, garage_id)
    payment = database.db_session.get(Payment, payment_id)
    if garage is None or payment is None or payment.garage_id != garage.id:
        abort(404)
    error, change = payment_edit.apply(payment, request.form)
    if error:
        flash(error, "danger")
        return redirect(url_for("garages.detail", garage_id=garage_id, tab="account"))
    payer_id = request.form.get("payer_person_id", type=int)
    payment.payer_person_id = payer_id if payer_id and database.db_session.get(Person, payer_id) else None
    database.db_session.flush()
    reallocate_garage_charges(garage)
    audit.record(
        "payment.edit", entity_type="garage", entity_id=garage.id,
        summary=f"Платёж на гараж №{garage.number} изменён: {change}",
    )
    database.db_session.commit()
    flash(_("Платёж изменён."), "success")
    return redirect(url_for("garages.detail", garage_id=garage_id, tab="account"))
