"""
Формирование номеров лицевых счетов по настраиваемой схеме кооператива
(см. модель AccountNumberSettings — правление может менять ширину номера
гаража, ширину порядкового номера собственника и префиксы прямо в UI).

Номер гаража в формуле — ID гаража в БД (целое число), а не текстовый
номер гаража (который может быть нечисловым, напр. «21н»). Это гарантирует
уникальность и корректное дополнение нулями.

По умолчанию:
- Электричество (счёт на гараж, один на гараж):
    0{id:03d}0            например, id 95 -> 00950

- Взнос/налог (счёт на члена кооператива, по конкретному гаражу и виду
  взноса — type_code вида взноса, затем номер гаража, затем порядковый
  номер собственника этого гаража, начиная с 0, чтобы у совладельцев были
  разные счета):
    {type_code}{id:03d}{№ собственника}   например, 10950, 20950

- Пеня по такому взносу/налогу — тот же номер с префиксом (по умолчанию "П"):
    П10950, П20950
"""
import calendar
import datetime as dt
import math
import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, ROUND_UP

from sqlalchemy import delete, func, or_, select

from . import database
from .i18n import translate as _
from .models import (
    AccountNumberSettings, ElectricityTariff, ElectricityTariffKind, ElectricitySettings, Cooperative, Garage, LandTaxYear,
    Charge, Payment, MemberAccount, FeeType, ChargeAllocation, KeyRate,
    Counterparty, CounterpartyApiProvider, Expense, ExpenseKind, CounterpartyPayment, ExpenseAllocation, BankAccount, BankStatementLine, GarageOwnership,
    GarageMapObject,
)


def get_settings() -> AccountNumberSettings:
    """Возвращает единственную запись настроек, создавая её со значениями по умолчанию при первом обращении."""
    settings = database.db_session.query(AccountNumberSettings).first()
    if settings is None:
        settings = AccountNumberSettings()
        database.db_session.add(settings)
        database.db_session.flush()
    return settings


def _padded_digits(value: int, width: int) -> str:
    """ID (гаража или человека) в БД — всегда целое число, дополняем нулями до нужной ширины."""
    digits = str(value)
    if len(digits) > width:
        return digits[-width:]
    return digits.zfill(width)


def electricity_account_number(garage_id: int, settings: AccountNumberSettings | None = None) -> str:
    settings = settings or get_settings()
    return f"{settings.type_code}{_padded_digits(garage_id, settings.garage_digits)}{'0' * settings.owner_digits}"


def member_account_number(
    fee_type_code: str, garage_id: int, owner_index: int, is_penalty: bool,
    settings: AccountNumberSettings | None = None,
) -> str:
    settings = settings or get_settings()
    owner_part = str(owner_index % (10 ** settings.owner_digits)).zfill(settings.owner_digits)
    base = f"{fee_type_code}{_padded_digits(garage_id, settings.garage_digits)}{owner_part}"
    return f"{settings.penalty_prefix}{base}" if is_penalty else base


def person_member_account_number(
    fee_type_code: str, person_id: int, settings: AccountNumberSettings | None = None,
) -> str:
    """
    Номер лицевого счёта вида взноса с FeeType.per_garage=False — один на
    человека сразу за все его гаражи (см. её докстринг), поэтому в формуле
    вместо номера гаража берётся id самого человека. Порядкового номера
    собственника по смыслу тоже нет (он существует только чтобы различать
    совладельцев ОДНОГО гаража, а не разных людей — здесь этого деления
    нет вовсе) — но для единообразия с остальными счетами (одинаковая
    ОБЩАЯ длина номера, см. member_account_number) заполнитель в ширину
    owner_digits всё равно дописывается, только нулями, а не индексом, и
    СРАЗУ ПОСЛЕ кода типа (а не в конце, после id человека) — по прямой
    просьбе: "30095" для type_code="3", person_id=95, owner_digits=1
    (по умолчанию), не "30950" — иначе нулевой заполнитель зрительно
    сливается с самим id человека и путается с ним. Так номер по-прежнему
    не выделяется длиной среди счетов, заведённых по гаражу ("20950" у
    земельного налога и т.п.), хотя по сути это не "нулевой собственник",
    а просто заполнитель длины.
    """
    settings = settings or get_settings()
    return f"{fee_type_code}{'0' * settings.owner_digits}{_padded_digits(person_id, settings.garage_digits)}"


def ensure_personal_member_accounts(person_id: int) -> None:
    """
    Заводит человеку лицевые счета на все виды взносов с per_garage=False
    (сейчас только "telecom_disputes" — платные SMS для восстановления
    пароля, взысканная госпошлина по искам, см. FeeType.per_garage), если
    их ещё нет — по одному на человека сразу за все его гаражи, а не по
    одному на каждый (в отличие от garages._ensure_member_accounts). Вызывать
    при появлении человека как собственника (garages.add_owner и т.п.) —
    так же, как garages._ensure_member_accounts для обычных, гаражных видов
    взноса, просто отдельной функцией (там фильтр по гаражу, тут его нет).

    Не проверяет is_board()/права — вызывающий код сам решает, когда
    уместно завести счёт (при появлении собственника, при бэкофилле в
    миграции); сам факт наличия счёта ничего не начисляет.
    """
    fee_types = (
        database.db_session.query(FeeType)
        .filter(FeeType.per_garage.is_(False))
        .all()
    )
    for fee_type in fee_types:
        exists = (
            database.db_session.query(MemberAccount)
            .filter_by(person_id=person_id, garage_id=None, fee_type_id=fee_type.id, is_archived=False)
            .first()
        )
        if exists:
            continue
        number = person_member_account_number(fee_type.type_code or "Т", person_id)
        database.db_session.add(MemberAccount(
            person_id=person_id, garage_id=None, fee_type_id=fee_type.id, account_number=number,
        ))


def next_owner_index(garage_id: int, settings: AccountNumberSettings | None = None) -> int:
    """
    Следующий свободный порядковый номер собственника для формулы номера
    счёта (member_account_number) — считается по максимальному индексу
    среди ВСЕХ лицевых счетов гаража, когда-либо заведённых (в т.ч.
    исторических, уже выбывших собственников), а не по количеству ТЕКУЩИХ
    записей GarageOwnership.

    Иначе после выбытия единственного собственника (его запись
    GarageOwnership удаляется, см. garages._remove_owner_and_redistribute)
    новый собственник получил бы тот же индекс 0, что и выбывший — и
    упёрся бы в UNIQUE constraint на account_number, поскольку старый счёт
    не удаляется (сохраняется ради истории начислений/платежей).
    """
    settings = settings or get_settings()
    numbers = (
        database.db_session.query(MemberAccount.account_number)
        .filter_by(garage_id=garage_id)
        .all()
    )
    used = [
        int(suffix)
        for (number,) in numbers
        for suffix in [number[-settings.owner_digits:]]
        if suffix.isdigit()
    ]
    return (max(used) + 1) if used else 0


def owner_index_for(garage_id: int, person_id: int) -> int:
    """Порядковый номер человека среди собственников гаража (по порядку
    добавления записи о владении — id GarageOwnership, не по алфавиту и
    не по доле) — используется в формуле номера счёта члена
    (member_account_number), чтобы у совладельцев одного гаража были
    разные номера счетов. 0, если человек не входит в собственники этого
    гаража (защитный случай — не должен происходить в норме, но лучше
    вернуть детерминированное значение, чем упасть)."""
    ownerships = (
        database.db_session.query(GarageOwnership)
        .filter_by(garage_id=garage_id)
        .order_by(GarageOwnership.id)
        .all()
    )
    return next((i for i, o in enumerate(ownerships) if o.person_id == person_id), 0)


def balance(account) -> Decimal:
    """Работает для любой сущности с .charges/.payments (Garage — начисления на гараж, и MemberAccount)."""
    charged = sum((c.amount for c in account.charges), Decimal("0"))
    paid = sum((p.amount for p in account.payments), Decimal("0"))
    return paid - charged  # отрицательное = долг, положительное = переплата


def _sums_by(column_charge, column_payment, ids) -> dict:
    from sqlalchemy import func
    ids = list(ids)
    if not ids:
        return {}
    charged = dict(database.db_session.query(column_charge, func.sum(Charge.amount))
                   .filter(column_charge.in_(ids)).group_by(column_charge).all())
    paid = dict(database.db_session.query(column_payment, func.sum(Payment.amount))
                .filter(column_payment.in_(ids)).group_by(column_payment).all())
    return {i: Decimal(paid.get(i) or 0) - Decimal(charged.get(i) or 0) for i in ids}


def account_balances(account_ids) -> dict[int, Decimal]:
    """balance() для многих лицевых счетов членов разом — двумя агрегатными
    запросами, для списков (гаражи, люди)."""
    return _sums_by(Charge.account_id, Payment.account_id, account_ids)


def garage_balances(garage_ids) -> dict[int, Decimal]:
    """balance() для многих гаражей разом (начисления на гараж — электроэнергия)."""
    return _sums_by(Charge.garage_id, Payment.garage_id, garage_ids)


def charge_sort_date(charge: Charge) -> dt.date:
    """Дата начисления для сортировки/закрытия долгов: дата снятия показаний,
    если начисление связано со счётчиком, иначе 1 января года начисления (для
    начислений, добавленных вручную без привязки к конкретному показанию)."""
    if charge.reading is not None:
        return charge.reading.reading_date
    return dt.date(charge.year, 1, 1)


def _clear_allocations(allocation, target, payment, owner_column: str, owner) -> None:
    """
    Убирает всё прежнее разнесение владельца (гаража, счёта члена,
    контрагента) перед пересчётом: allocation — ChargeAllocation или
    ExpenseAllocation, target/payment — что и чем закрывается.

    Удаляет одним запросом по владельцу, а не по прочитанным заранее
    строкам: если параллельный запрос (двойное нажатие, выписка по cron)
    успел пересчитать то же самое, его строк в прочитанном списке нет — они
    пережили бы удаление, и разнесение задвоилось бы. DELETE заодно берёт
    блокировку записи SQLite, поэтому начисления и платежи перечитываются
    уже после него и до конца транзакции не изменятся.
    """
    session = database.db_session
    session.flush()
    target_column = allocation.charge_id if allocation is ChargeAllocation else allocation.expense_id
    session.execute(
        delete(allocation).where(or_(
            target_column.in_(select(target.id).where(getattr(target, owner_column) == owner.id)),
            allocation.payment_id.in_(select(payment.id).where(getattr(payment, owner_column) == owner.id)),
        )),
        execution_options={"synchronize_session": "fetch"},
    )
    targets = "charges" if allocation is ChargeAllocation else "expenses"
    session.expire(owner, [targets, "payments"])
    for item in [*getattr(owner, targets), *owner.payments]:
        # Прочитанные раньше строки уже удалены (нами или параллельным
        # запросом), а их id SQLite выдаст новым — в сессии им не место.
        for row in item.__dict__.get("allocations", ()):
            if row in session:
                session.expunge(row)
        session.expire(item, ["allocations"])


def _reallocate_fifo(charges: list[Charge], payments: list[Payment]) -> None:
    """
    Общая механика FIFO-разнесения: старые начисления закрываются старыми
    платежами. `charges`/`payments` должны быть уже отсортированы по дате,
    прежнее разнесение — убрано (_clear_allocations).
    Используется и для гаражей (электричество), и для лицевых счетов членов
    (взносы/налоги/пеня) — см. reallocate_garage_charges/reallocate_member_charges.
    """
    payments_iter = iter(payments)
    current_payment = next(payments_iter, None)
    payment_left = current_payment.amount if current_payment else Decimal("0")

    for charge in charges:
        charge_left = charge.amount
        while charge_left > 0 and current_payment is not None:
            if payment_left <= 0:
                current_payment = next(payments_iter, None)
                payment_left = current_payment.amount if current_payment else Decimal("0")
                continue
            alloc_amount = min(charge_left, payment_left)
            database.db_session.add(ChargeAllocation(
                charge_id=charge.id,
                payment_id=current_payment.id,
                amount=alloc_amount,
            ))
            charge_left -= alloc_amount
            payment_left -= alloc_amount


def reallocate_garage_charges(garage: Garage) -> None:
    """
    Пересчитывает разнесение всех платежей гаража по всем его начислениям
    заново, от нуля: старые начисления закрываются старыми платежами (FIFO
    по обеим сторонам). Вызывается после добавления любого нового начисления
    или платежа на гараж — идемпотентна, ничего не портит при повторном вызове,
    и на первом же вызове сама «доразносит» всю уже существующую историю.

    expire() внутри _clear_allocations — на случай, если garage.charges/.payments уже были
    прочитаны (и закэшированы в identity map) РАНЬШЕ в этом же запросе,
    например balance() в обработчике «пустая сумма = закрыть весь долг» —
    до того, как сюда добавили новый Charge/Payment через присвоение
    garage_id напрямую (не через relationship-атрибут, значит и не через
    autoflush-бэкреф). Без expire() свежедобавленная запись осталась бы
    невидна в этих коллекциях здесь и не попала бы в разнесение — тот же
    класс бага, что чинили в finance._delete_penalties_bulk (протухшая
    relationship-коллекция), только зеркальный случай: после add()+flush(),
    а не delete()+flush().
    """
    _clear_allocations(ChargeAllocation, Charge, Payment, "garage_id", garage)
    charges = sorted(garage.charges, key=charge_sort_date)
    payments = sorted(garage.payments, key=lambda p: p.date)
    _reallocate_fifo(charges, payments)


def reallocate_member_charges(account: MemberAccount) -> None:
    """
    То же самое, что reallocate_garage_charges(), но для лицевого счёта члена
    кооператива (взносы/налоги/пеня). До появления автоматического начисления
    пени платежи членов не разносились по конкретным начислениям — баланс
    считался просто суммой (см. balance()); теперь разнесение нужно, чтобы
    accounting.penalty мог точно посчитать непогашенный остаток каждого
    конкретного начисления на каждый день просрочки. Вызывается после
    добавления любого нового начисления или платежа на счёт члена.

    expire() — см. docstring reallocate_garage_charges() выше, тот же риск
    (в частности finance.add_member_payment тоже читает balance() раньше в
    том же запросе, если сумма платежа не указана явно).
    """
    _clear_allocations(ChargeAllocation, Charge, Payment, "account_id", account)
    charges = sorted(account.charges, key=charge_sort_date)
    payments = sorted(account.payments, key=lambda p: p.date)
    _reallocate_fifo(charges, payments)


def split_amount_by_shares(
    total: Decimal, shares: dict[int, Decimal], precision: Decimal = Decimal("0.01"),
) -> dict[int, Decimal]:
    """
    Делит total между получателями пропорционально их долям (доли должны
    суммироваться в 1) — с точностью до precision и БЕЗ потери на
    округлении: последнему получателю (по порядку ключей словаря)
    достаётся не отдельно посчитанная доля, а весь остаток (total минус
    то, что уже роздано) — так сумма частей всегда равна total день в
    день, вплоть до последнего знака, даже когда total не делится ровно
    (например, 100.00 на троих поровну).

    precision по умолчанию — копейка (для денежных сумм); для деления
    ДОЛЕЙ владения (Numeric(6,5), не деньги) вызывающий код передаёт
    Decimal("0.00001") — иначе доли ошибочно округлились бы до копеечной
    точности, как деньги (см. garages._remove_owner_and_redistribute).
    """
    ids = list(shares.keys())
    result: dict[int, Decimal] = {}
    distributed = Decimal("0")
    for i, pid in enumerate(ids):
        if i == len(ids) - 1:
            portion = (total - distributed).quantize(precision)
        else:
            portion = (total * shares[pid]).quantize(precision)
            distributed += portion
        result[pid] = portion
    return result


def redistribute_member_account_balance(
    departing_account: MemberAccount, remaining_shares: dict[int, Decimal],
) -> None:
    """
    Переносит остаток (сальдо) ОДНОГО лицевого счёта на счета того же вида
    взноса у оставшихся собственников гаража — при выбытии одного из
    совладельцев (см. garages._remove_owner_and_redistribute,
    persons.archive_person). remaining_shares — {person_id: доля} для
    оставшихся собственников, уже пересчитанные так, чтобы суммироваться
    в 1 (см. split_amount_by_shares выше).

    Баланс — не хранимое поле, а вычисляется от начислений/платежей (см.
    balance()), поэтому «перенос» делается через компенсирующие
    Charge/Payment, а не прямым изменением какого-то числа:
    - если у выбывающего был ДОЛГ — заводим ему Payment на эту сумму
      (условный, не реальные деньги — компенсация для баланса), чтобы
      счёт обнулился, и Charge той же суммарной величины на счетах
      оставшихся (пропорционально remaining_shares) — теперь этот долг
      висит на них;
    - если была ПЕРЕПЛАТА — наоборот: Charge выбывающему (гасит переплату
      до нуля) и Payment оставшимся (у них теперь эта переплата).
    Сумма по кооперативу в целом не меняется, меняется только то, на ком
    именно она числится. Если сиблинг-счёта того же вида взноса у кого-то
    из оставшихся ещё нет (не должно происходить в норме — см.
    _ensure_member_accounts, но на всякий случай) — на него ничего не
    заводится, эта часть остатка просто не переносится (не теряется
    молча — сумма меньше total, что будет видно при сверке).
    """
    remaining_balance = balance(departing_account)
    if remaining_balance == 0 or not remaining_shares:
        return

    today = dt.date.today()
    departing_name = departing_account.person.full_name
    sibling_accounts = {
        acc.person_id: acc
        for acc in database.db_session.query(MemberAccount)
        .filter(
            MemberAccount.garage_id == departing_account.garage_id,
            MemberAccount.fee_type_id == departing_account.fee_type_id,
            MemberAccount.person_id.in_(remaining_shares.keys()),
        )
        .all()
    }
    portions = split_amount_by_shares(abs(remaining_balance), remaining_shares)

    touched_accounts = [departing_account]
    if remaining_balance < 0:
        database.db_session.add(Payment(
            account_id=departing_account.id, date=today, amount=-remaining_balance,
            comment=_("Долг передан остальным собственникам при выбытии из числа собственников"),
        ))
        for person_id, portion in portions.items():
            sibling = sibling_accounts.get(person_id)
            if sibling is None or portion <= 0:
                continue
            database.db_session.add(Charge(
                account_id=sibling.id, year=today.year, amount=portion,
                comment=_("Доля долга выбывшего собственника ({name})").format(name=departing_name),
                related_person_id=departing_account.person_id,
            ))
            touched_accounts.append(sibling)
    else:
        database.db_session.add(Charge(
            account_id=departing_account.id, year=today.year, amount=remaining_balance,
            comment=_("Переплата передана остальным собственникам при выбытии из числа собственников"),
        ))
        for person_id, portion in portions.items():
            sibling = sibling_accounts.get(person_id)
            if sibling is None or portion <= 0:
                continue
            database.db_session.add(Payment(
                account_id=sibling.id, date=today, amount=portion,
                comment=_("Доля переплаты выбывшего собственника ({name})").format(name=departing_name),
                related_person_id=departing_account.person_id,
            ))
            touched_accounts.append(sibling)

    database.db_session.flush()
    for acc in touched_accounts:
        reallocate_member_charges(acc)


def transfer_member_account_balance(old_account: MemberAccount, new_account: MemberAccount) -> None:
    """
    Переносит остаток (сальдо) АРХИВИРУЕМОГО лицевого счёта целиком на
    новый счёт того же вида взноса — при повторном заселении гаража,
    оставшегося вовсе без собственников (см.
    garages._archive_owner_accounts). В отличие от
    redistribute_member_account_balance (делит остаток МЕЖДУ НЕСКОЛЬКИМИ
    оставшимися содольщиками пропорционально долям), здесь ровно один
    получатель и делить нечего — вся сумма уходит ему.

    Механика та же: не прямая правка баланса (он не хранимое поле, а
    вычисляется из начислений/платежей — см. balance()), а компенсирующие
    Charge/Payment, чтобы сумма по кооперативу в целом не менялась.
    """
    remaining_balance = balance(old_account)
    if remaining_balance == 0:
        return

    today = dt.date.today()
    amount = abs(remaining_balance)
    old_name = old_account.person.full_name
    if remaining_balance < 0:
        database.db_session.add(Payment(
            account_id=old_account.id, date=today, amount=amount,
            comment=_("Долг передан новому собственнику при архивации счёта"),
        ))
        database.db_session.add(Charge(
            account_id=new_account.id, year=today.year, amount=amount,
            comment=_("Долг, унаследованный от прежнего собственника ({name})").format(name=old_name),
            related_person_id=old_account.person_id,
        ))
    else:
        database.db_session.add(Charge(
            account_id=old_account.id, year=today.year, amount=amount,
            comment=_("Переплата передана новому собственнику при архивации счёта"),
        ))
        database.db_session.add(Payment(
            account_id=new_account.id, date=today, amount=amount,
            comment=_("Переплата, унаследованная от прежнего собственника ({name})").format(name=old_name),
            related_person_id=old_account.person_id,
        ))

    database.db_session.flush()
    reallocate_member_charges(old_account)
    reallocate_member_charges(new_account)


def charge_paid_amount(charge: Charge) -> Decimal:
    return sum((a.amount for a in charge.allocations), Decimal("0"))


def receivables_balance() -> Decimal:
    """
    Сумма балансов всех лицевых счетов (электричество по гаражам + взносы/
    налоги по членам) — сколько кооперативу должны/переплатили члены.
    Это НЕ баланс на дашборде правления (см. cooperative_balance ниже) —
    это внутренний учётный остаток по расчётам с членами, отдельная вещь.
    """
    total_charged = database.db_session.query(func.coalesce(func.sum(Charge.amount), 0)).scalar()
    total_paid = database.db_session.query(func.coalesce(func.sum(Payment.amount), 0)).scalar()
    return Decimal(total_paid) - Decimal(total_charged)


def cooperative_balance() -> Decimal:
    """
    Баланс кооператива для дашборда правления — фактическая сумма на
    расчётных счетах (BankAccount.balance, вносится вручную, банк
    напрямую не подключён). Это НЕ то же самое, что receivables_balance()
    (ожидаемые поступления от членов по лицевым счетам) — тот отражает,
    сколько кооперативу должны, а этот — сколько денег реально есть.
    """
    total = (
        database.db_session.query(func.coalesce(func.sum(BankAccount.balance), 0))
        .filter(BankAccount.is_archived.is_(False))
        .scalar()
    )
    return Decimal(total)


def bank_accounts_with_history() -> set[int]:
    """id счетов, за которыми есть история — строки выписки, реестры,
    платежи контрагентам, ПД-4. Такой счёт не удаляется (каскад стёр бы
    выписки и реестры, а платежи потеряли бы счёт), только в архив."""
    from .models import ChargeRegistryFile, PaymentRegistryEntry, PD4Document
    ids: set[int] = set()
    for model in (BankStatementLine, ChargeRegistryFile, PaymentRegistryEntry, CounterpartyPayment, PD4Document):
        ids.update(
            row[0] for row in database.db_session.query(model.bank_account_id)
            .filter(model.bank_account_id.isnot(None)).distinct()
        )
    return ids


# ---------------------------------------------------------------------------
# Расчёты с контрагентами (Expense/CounterpartyPayment/ExpenseAllocation) —
# зеркало Charge/Payment/ChargeAllocation выше: там кооперативу платят,
# здесь платит кооператив.
# ---------------------------------------------------------------------------

def reallocate_counterparty_expenses(counterparty: Counterparty) -> None:
    """
    Пересчитывает разнесение всех платежей контрагенту по всем расходам
    перед ним заново, от нуля (FIFO по обеим сторонам, сортировка по дате).
    Вызывается после добавления/изменения любого расхода или платежа —
    идемпотентна, ничего не портит при повторном вызове. Точная копия
    reallocate_garage_charges(), только в обратную сторону.

    Отменяющие проводки (сторно, см. reverse_counterparty_payment) сами по
    себе в разнесении не участвуют — их сумма (отрицательная) присоединяется
    к исходному платежу, который они отменяют, и относительно этой
    эффективной суммы и идёт FIFO. Так исходный платёж и сторно к нему
    остаются двумя отдельными видимыми строками в истории, но на баланс и
    на статус «оплачено/не оплачено» у расходов влияют как единое целое.

    expire() в начале — см. docstring reallocate_garage_charges() выше:
    counterparty.payments/.expenses могли быть прочитаны раньше в этом же
    запросе (например counterparty_balance() в обработчике «пустая сумма =
    закрыть весь долг» в add_payment) ДО того, как pay_counterparty()/
    reverse_counterparty_payment() добавили новый CounterpartyPayment через
    присвоение counterparty_id напрямую — без expire() этот платёж не был
    бы виден здесь и остался бы неразнесённым (баг, из-за которого плашка
    «не оплачено» не исчезала даже после явной оплаты — пока пользователь
    не открывал платёж на правку и не сохранял его ещё раз, что попадало
    уже в новый запрос со свежими коллекциями).

    У контрагента на предоплате (Counterparty.prepaid) платежи разносятся
    по СЧЕТАМ (ExpenseKind.INVOICE) — статус «оплачен» нужен именно им, а
    начисления по актам/УПД гасятся авансом, статуса оплаты у них нет. У
    остальных — по начислениям, как и раньше. Разнесение строк другого
    вида просто очищается.
    """
    _clear_allocations(ExpenseAllocation, Expense, CounterpartyPayment, "counterparty_id", counterparty)
    target_kind = ExpenseKind.INVOICE if counterparty.prepaid else ExpenseKind.CHARGE
    expenses = sorted((e for e in counterparty.expenses if e.kind == target_kind), key=lambda e: e.date)

    reversal_totals: dict[int, Decimal] = {}
    for p in counterparty.payments:
        if p.reverses_payment_id is not None:
            reversal_totals[p.reverses_payment_id] = (
                reversal_totals.get(p.reverses_payment_id, Decimal("0")) + p.amount
            )
    originals = sorted(
        (p for p in counterparty.payments if p.reverses_payment_id is None),
        key=lambda p: p.date,
    )

    def _effective(payment):
        return payment.amount + reversal_totals.get(payment.id, Decimal("0"))

    payment_left = {p.id: _effective(p) for p in originals}
    expense_left = {e.id: e.amount for e in expenses}

    def _allocate(expense, payment, amount):
        database.db_session.add(ExpenseAllocation(expense_id=expense.id, payment_id=payment.id, amount=amount))
        expense_left[expense.id] -= amount
        payment_left[payment.id] -= amount

    # Сначала — платёж, в назначении которого номер счёта/заказа расхода
    # (Озон: «Оплата по заказу 0161382282-0013»), гасит именно этот расход,
    # а не самый старый неоплаченный: иначе оплата нового заказа числилась
    # бы за прошлым, а новый висел бы «не оплачен». Платёж меньше расхода
    # (часть заказа Озон списал со своего баланса) идёт на этот расход
    # целиком, остаток расхода гасит аванс в FIFO ниже.
    for payment in originals:
        text = " ".join(filter(None, [
            payment.comment, payment.bank_statement_line.payment_purpose if payment.bank_statement_line else None,
        ]))
        if not text:
            continue
        for expense in expenses:
            amount = min(expense_left[expense.id], payment_left[payment.id])
            if amount > 0 and any(ref_in_text(ref, text) for ref in expense_refs(expense)):
                _allocate(expense, payment, amount)

    # Остальное — FIFO по датам.
    pending = iter(originals)
    current_payment = next(pending, None)
    for expense in expenses:
        while expense_left[expense.id] > 0 and current_payment is not None:
            if payment_left[current_payment.id] <= 0:
                current_payment = next(pending, None)
                continue
            _allocate(expense, current_payment, min(expense_left[expense.id], payment_left[current_payment.id]))


ORDER_NUMBER_RE = re.compile(r"(?<![\d-])(\d{10}-\d{4})(?![\d-])")


def ref_in_text(ref: str, text: str) -> bool:
    return bool(re.search(r"(?<![\w-])" + re.escape(ref) + r"(?![\w-])", text))


def expense_refs(expense: Expense) -> set[str]:
    """Номера, по которым платёж узнаёт свой расход: номера приложенных
    документов (счёт, УПД) и номер заказа маркетплейса в описании."""
    refs = {d.number.strip() for d in expense.documents if d.number and len(d.number.strip()) >= 3}
    return refs | set(ORDER_NUMBER_RE.findall(expense.description or ""))


def expense_paid_amount(expense: Expense) -> Decimal:
    return sum((a.amount for a in expense.allocations), Decimal("0"))


def counterparty_balance(counterparty: Counterparty, as_of: dt.date | None = None) -> Decimal:
    """Баланс расчётов с контрагентом = начальный баланс + payments - начисления
    (сторно уже входят в payments отрицательной суммой). Тот же знак, что и
    balance() для гаражей/членов: отрицательное — кооператив ещё должен
    контрагенту, положительное — аванс у контрагента (обычное дело при
    предоплате: заплатили по счёту, акты ещё не пришли). Счета на оплату
    (ExpenseKind.INVOICE) не учитываются — это не долг.

    as_of — баланс на конец указанного дня (для актов сверки): только
    расходы/платежи с датой <= as_of; начальный баланс — если его дата не
    указана или не позже as_of."""
    def _in_range(d: dt.date) -> bool:
        return as_of is None or d <= as_of

    charged = sum(
        (e.amount for e in counterparty.expenses if e.kind == ExpenseKind.CHARGE and _in_range(e.date)),
        Decimal("0"),
    )
    paid = sum((p.amount for p in counterparty.payments if _in_range(p.date)), Decimal("0"))
    opening = Decimal("0")
    if counterparty.opening_balance is not None and (
        counterparty.opening_balance_date is None or _in_range(counterparty.opening_balance_date)
    ):
        opening = counterparty.opening_balance
    return opening + paid - charged


def counterparty_ledger(counterparty: Counterparty) -> list[dict]:
    """История баланса расчётов с контрагентом: начальный баланс, начисления
    (ExpenseKind.CHARGE) и платежи (со сторно) по порядку дат с балансом
    после каждой операции — те же слагаемые, что у counterparty_balance(),
    так что последняя строка всегда равна текущему балансу. Счета на оплату
    (INVOICE) не входят: баланс они не меняют. Внутри одного дня —
    начисления раньше платежей, дальше по порядку внесения (id).

    Строка: {"date", "kind" ("opening"/"charge"/"payment"/"reversal"),
    "description", "delta", "balance", "obj"} (obj — Expense/CounterpartyPayment
    или None для начального баланса). Порядок — от старых к новым."""
    rows: list[dict] = []
    balance = Decimal("0")
    if counterparty.opening_balance is not None:
        balance = counterparty.opening_balance
        rows.append({
            "date": counterparty.opening_balance_date, "kind": "opening", "description": None,
            "delta": counterparty.opening_balance, "balance": balance, "obj": None,
        })
    ops = [(e.date, 0, e.id, e) for e in counterparty.expenses if e.kind == ExpenseKind.CHARGE]
    ops += [(p.date, 1, p.id, p) for p in counterparty.payments]
    for _date, order, _id, obj in sorted(ops, key=lambda op: op[:3]):
        if order == 0:
            delta, kind = -obj.amount, "charge"
            description = " — ".join(x for x in (obj.category, obj.description) if x) or None
        else:
            delta = obj.amount
            kind = "reversal" if obj.reverses_payment_id else "payment"
            description = obj.comment or None
        balance += delta
        rows.append({
            "date": obj.date, "kind": kind, "description": description,
            "delta": delta, "balance": balance, "obj": obj,
        })
    return rows


def counterparty_amount_to_pay(counterparty: Counterparty) -> Decimal:
    """Сколько сейчас нужно заплатить контрагенту — подсказка и значение
    «пустой суммы» в форме платежа. На предоплате — неоплаченные остатки
    счетов (по разнесению reallocate_counterparty_expenses), иначе — долг
    по балансу расчётов."""
    if counterparty.prepaid:
        return sum(
            (e.amount - expense_paid_amount(e) for e in counterparty.expenses if e.kind == ExpenseKind.INVOICE),
            Decimal("0"),
        )
    return max(Decimal("0"), -counterparty_balance(counterparty))


def counterparty_unbilled_usage(counterparty: Counterparty) -> Decimal | None:
    """Сверка баланса расчётов с балансом личного кабинета у контрагента на
    предоплате с API (SMS Aero): аванс по нашим данным минус остаток в ЛК
    ≈ сколько уже израсходовано, но ещё не закрыто актами/УПД. None — если
    сверять не с чем (не предоплата, нет API или баланс ЛК не получен)."""
    if (
        not counterparty.prepaid
        or counterparty.api_provider == CounterpartyApiProvider.NONE
        or counterparty.external_balance is None
    ):
        return None
    return counterparty_balance(counterparty) - counterparty.external_balance


def available_statement_lines(exclude_payment_id: int | None = None) -> list[BankStatementLine]:
    """
    Строки выписки банка (списания), ещё не привязанные ни к одному
    действующему CounterpartyPayment — доступны для выбора в форме оплаты
    контрагенту как альтернатива прикреплению скана платёжки (см.
    resolve_statement_line). Список общий для всех контрагентов/форм оплаты
    (счёт поставщика электроэнергии в разделе «Электроэнергия» — такой же
    CounterpartyPayment, как и обычный платёж в разделе «Контрагенты»).

    exclude_payment_id — id платежа, который сейчас правится: его текущая
    привязка не считается «занятой», иначе форма правки не смогла бы
    показать её как уже выбранную. Платёж, который был сторнирован
    (payment.reversed_by), в число занимающих строку не входит — сторно
    означает, что этот платёж не состоялся/оказался ошибочным, и та же
    строка выписки должна снова стать доступна для привязки к новому,
    правильному платежу (сторно не трогает bank_statement_line_id исходного
    платежа, он остаётся у уже недействующей записи).
    """
    already_referenced = {
        p.bank_statement_line_id
        for p in database.db_session.query(CounterpartyPayment)
        .filter(CounterpartyPayment.bank_statement_line_id.isnot(None))
        .all()
        if not p.reversed_by
    }
    if exclude_payment_id is not None:
        excluded_payment = database.db_session.get(CounterpartyPayment, exclude_payment_id)
        if excluded_payment is not None and excluded_payment.bank_statement_line_id is not None:
            already_referenced.discard(excluded_payment.bank_statement_line_id)
    query = database.db_session.query(BankStatementLine).filter(BankStatementLine.direction == "debit")
    if already_referenced:
        query = query.filter(~BankStatementLine.id.in_(already_referenced))
    return query.order_by(BankStatementLine.operation_date.desc()).all()


def resolve_statement_line(f, exclude_payment_id: int | None = None) -> tuple[BankStatementLine | None, str | None]:
    """
    Разбирает bank_statement_line_id из формы платежа контрагенту —
    альтернатива прикреплению скана платёжки (см. pay_counterparty/
    edit_counterparty_payment). Возвращает (строка_или_None,
    текст_ошибки_или_None). exclude_payment_id — см. available_statement_lines.
    """
    raw = f.get("bank_statement_line_id")
    if not raw:
        return None, None
    line = database.db_session.get(BankStatementLine, int(raw))
    if line is None:
        return None, _("Строка выписки не найдена.")
    if line.direction != "debit":
        return None, _("Сослаться можно только на списание (расход) в выписке, не на зачисление.")
    conflict_query = (
        database.db_session.query(CounterpartyPayment)
        .filter(CounterpartyPayment.bank_statement_line_id == line.id)
        .filter(~CounterpartyPayment.reversed_by.any())
    )
    if exclude_payment_id is not None:
        conflict_query = conflict_query.filter(CounterpartyPayment.id != exclude_payment_id)
    conflict = conflict_query.first()
    if conflict is not None:
        return None, _("Эта строка выписки уже привязана к другому платежу.")
    return line, None


def pay_counterparty(
    counterparty: Counterparty,
    date,
    amount: Decimal,
    bank_account: BankAccount | None = None,
    document_id: int | None = None,
    comment: str | None = None,
    adjust_balance: bool = True,
    bank_statement_line_id: int | None = None,
) -> CounterpartyPayment:
    """
    Оплата контрагенту: создаёт CounterpartyPayment, при указанном
    bank_account и adjust_balance=True (по умолчанию) сразу списывает эту
    сумму с его фактического баланса (BankAccount.balance — вносится
    вручную, банк не подключён напрямую), и пересчитывает разнесение
    платежей по расходам этого контрагента. adjust_balance=False — платёж
    вносится задним числом только для истории (деньги реально списались
    раньше, до появления этой записи в системе, баланс их уже не
    содержит) — счёт можно по-прежнему указать (для отчётности, откуда
    платили), просто его баланс не трогаем; см. CounterpartyPayment.
    adjusts_bank_balance. bank_statement_line_id — альтернатива document_id:
    вместо прикреплённого скана платёжки можно сослаться на уже
    загруженную строку выписки банка (уникальность — на уровне роута, не
    здесь). Коммит — на вызывающей стороне (как и у
    reallocate_garage_charges).
    """
    payment = CounterpartyPayment(
        counterparty_id=counterparty.id,
        bank_account_id=bank_account.id if bank_account else None,
        date=date,
        amount=amount,
        document_id=document_id,
        bank_statement_line_id=bank_statement_line_id,
        comment=comment,
        adjusts_bank_balance=adjust_balance if bank_account is not None else False,
    )
    database.db_session.add(payment)
    if bank_account is not None and adjust_balance:
        bank_account.balance = (bank_account.balance or Decimal("0")) - amount
        bank_account.balance_updated_at = date
    database.db_session.flush()
    reallocate_counterparty_expenses(counterparty)
    return payment


def edit_counterparty_payment(
    payment: CounterpartyPayment,
    date,
    amount: Decimal,
    bank_account: BankAccount | None,
    document_id: int | None = None,
    clear_document: bool = False,
    comment: str | None = None,
    adjust_balance: bool = True,
    bank_statement_line_id: int | None = None,
) -> None:
    """
    Правка уже внесённого платежа (например, ошиблись в сумме при вводе).
    Если платёж СВОИМ прошлым сохранением реально изменил баланс счёта
    (payment.adjusts_bank_balance — не сам факт, что счёт был указан:
    задним числом внесённый платёж мог быть привязан к счёту без списания,
    см. pay_counterparty), сначала возвращает старую сумму на старый счёт;
    затем, если у новой версии adjust_balance=True и указан счёт, списывает
    новую сумму с нового (может быть тем же самым) счёта — чтобы баланс
    счёта не «поплыл» при повторных правках. Используется только для
    последнего платежа контрагента — ограничение накладывается на уровне
    роута (app/counterparties.py), не здесь.

    bank_statement_line_id — в отличие от document_id (обновляется только
    если передан, т.к. приходит из необязательной загрузки файла),
    выставляется безусловно, как и bank_account: приходит из <select>,
    который всегда возвращает текущее состояние формы, включая явный
    выбор «не указана».

    clear_document — открепить уже прикреплённый документ вообще (чекбокс
    «Открепить документ» в форме, см. detail.html): без него загруженный
    когда-то файл нельзя было убрать, только заменить другим. Игнорируется,
    если тут же загружен новый файл (document_id) — новый файл побеждает.
    """
    if payment.bank_account is not None and payment.adjusts_bank_balance:
        payment.bank_account.balance = (payment.bank_account.balance or Decimal("0")) + payment.amount

    payment.date = date
    payment.amount = amount
    payment.bank_account_id = bank_account.id if bank_account else None
    payment.adjusts_bank_balance = adjust_balance if bank_account is not None else False
    if document_id is not None:
        payment.document_id = document_id
    elif clear_document:
        payment.document_id = None
    payment.bank_statement_line_id = bank_statement_line_id
    payment.comment = comment

    if bank_account is not None and adjust_balance:
        bank_account.balance = (bank_account.balance or Decimal("0")) - amount
        bank_account.balance_updated_at = date

    database.db_session.flush()
    reallocate_counterparty_expenses(payment.counterparty)


def edit_counterparty_payment_details(payment: CounterpartyPayment, date, comment: str | None) -> None:
    """
    Лёгкая правка НЕ последнего платежа контрагенту — только дата и
    комментарий, без суммы/счёта списания/документа (см.
    edit_counterparty_payment — та трогает баланс BankAccount и разрешена
    только для последнего платежа, ограничение на уровне роута в
    app/counterparties.py). Дата всё же может сдвинуть порядок FIFO
    разнесения (reallocate_counterparty_expenses сортирует расходы/платежи
    по дате), поэтому пересчёт после правки всё равно нужен.
    """
    payment.date = date
    payment.comment = comment
    database.db_session.flush()
    reallocate_counterparty_expenses(payment.counterparty)


def reverse_counterparty_payment(payment: CounterpartyPayment, date, comment: str | None = None) -> CounterpartyPayment:
    """
    Отменяющая проводка (сторно): для платежа, который реально ушёл в банк,
    но потом обнаружилась ошибка в реквизитах/организации, и деньги
    вернулись — банком или самим контрагентом. Исходный платёж НЕ
    трогается (виден в истории как есть — он реально был), рядом
    создаётся новая запись с отрицательной суммой, которая компенсирует
    его эффект на баланс контрагента и возвращает деньги на счёт списания
    (если он был указан и исходный платёж реально его уменьшал — см.
    payment.adjusts_bank_balance; для платежа, внесённого задним числом без
    списания, возврат тоже не трогает баланс — симметрично). Один платёж
    можно сторнировать только один раз — проверка на уровне роута
    (app/counterparties.py).
    """
    reversal = CounterpartyPayment(
        counterparty_id=payment.counterparty_id,
        bank_account_id=payment.bank_account_id,
        date=date,
        amount=-payment.amount,
        reverses_payment_id=payment.id,
        comment=comment,
        adjusts_bank_balance=payment.adjusts_bank_balance,
    )
    database.db_session.add(reversal)
    if payment.bank_account is not None and payment.adjusts_bank_balance:
        payment.bank_account.balance = (payment.bank_account.balance or Decimal("0")) + payment.amount
        payment.bank_account.balance_updated_at = date
    database.db_session.flush()
    reallocate_counterparty_expenses(payment.counterparty)
    return reversal


def delete_counterparty_payment_reversal(reversal: CounterpartyPayment) -> None:
    """
    Удаляет сторно-проводку, внесённую по ошибке (не тот платёж, не та
    дата и т.п.) — возвращает состояние ровно к тому, что было до неё:
    исходный платёж (reversal.reverses_payment_id) снова считается
    действующим в полной сумме, разнесение по расходам пересчитывается
    заново. Исходный платёж при этом не трогается и остаётся в истории.

    reversal.amount отрицательна (см. reverse_counterparty_payment — это
    -payment.amount), и при её создании на баланс счёта был начислен ПОЛОЖИТЕЛЬНЫЙ
    payment.amount (деньги «вернулись»). При удалении нужно отыграть этот
    эффект назад — прибавить к балансу саму reversal.amount (отрицательную),
    что численно и есть вычитание payment.amount, т.е. деньги снова
    считаются списанными, как до сторно.
    """
    if reversal.reverses_payment_id is None:
        raise ValueError("delete_counterparty_payment_reversal() принимает только сторно-запись")
    if reversal.bank_account is not None and reversal.adjusts_bank_balance:
        reversal.bank_account.balance = (reversal.bank_account.balance or Decimal("0")) + reversal.amount
        reversal.bank_account.balance_updated_at = dt.date.today()
    # Возврат по выписке снял списание с учёта («не трата», см.
    # bank_sync.link_refund) — без сторно оно снова обычное.
    if reversal.bank_statement_line_id and reversal.reverses is not None and reversal.reverses.bank_statement_line:
        reversal.reverses.bank_statement_line.not_expense = False
    counterparty = reversal.counterparty
    database.db_session.delete(reversal)
    database.db_session.flush()
    reallocate_counterparty_expenses(counterparty)


def get_electricity_settings() -> ElectricitySettings:
    """Единственная запись настроек раздела «Электроэнергия» (прежде всего — поставщик)."""
    settings = database.db_session.query(ElectricitySettings).first()
    if settings is None:
        settings = ElectricitySettings()
        database.db_session.add(settings)
        database.db_session.flush()
    return settings


def current_tariff(kind: ElectricityTariffKind, as_of: dt.date | None = None) -> ElectricityTariff | None:
    """Действующий тариф заданного вида (SUPPLIER — по нему кооператив
    платит поставщику, MEMBER — по нему платят члены кооперативу, см.
    ElectricityTariffKind) на указанную дату (по умолчанию — сегодня):
    последняя запись этого вида, у которой effective_date не позже этой
    даты. kind обязателен (не имеет значения по умолчанию) — у каждого
    вызывающего места однозначно свой вид, перепутать их означало бы
    списывать с членов кооператива по тарифу поставщика или наоборот."""
    as_of = as_of or dt.date.today()
    return (
        database.db_session.query(ElectricityTariff)
        .filter(ElectricityTariff.kind == kind, ElectricityTariff.effective_date <= as_of)
        .order_by(ElectricityTariff.effective_date.desc(), ElectricityTariff.id.desc())
        .first()
    )


def garage_electricity_rate(garage: Garage, tariff: ElectricityTariff | None) -> Decimal | None:
    """Ставка, по которой гаражу начисляется электроэнергия: тариф для
    членов (tariff — ElectricityTariffKind.MEMBER), а гаражу за территорией
    (Garage.outside_territory) — плюс потери в линии до кооператива
    (ElectricitySettings.outside_line_loss_percent): энергосбыт выставляет
    их кооперативу, а такие гаражи платят за них сами. Округляется до
    4 знаков, как хранится ставка (ElectricityReading.tariff)."""
    if tariff is None:
        return None
    if not garage.outside_territory:
        return tariff.rate
    return outside_territory_rate(tariff.rate)


def outside_territory_rate(member_rate: Decimal) -> Decimal:
    """Тариф для членов + потери в линии до кооператива, % (см. garage_electricity_rate)."""
    percent = get_electricity_settings().outside_line_loss_percent or Decimal("0")
    return (member_rate * (Decimal("100") + percent) / Decimal("100")).quantize(Decimal("0.0001"), ROUND_HALF_UP)


def member_rate_floor(supplier_rate: Decimal) -> Decimal:
    """Минимальный тариф для членов: тариф поставщика + потери в сетях до
    кооператива, которые поставщик выставляет сверх показаний
    (ElectricitySettings.outside_line_loss_percent — тот же настраиваемый
    процент, что у гаражей за территорией). Тариф для членов ниже этого —
    кооператив доплачивает потери из взносов."""
    return outside_territory_rate(supplier_rate)


def member_rate_below_floor(supplier_rate: Decimal | None, member_rate: Decimal | None) -> Decimal | None:
    """Если тариф для членов ниже member_rate_floor — минимальный тариф в
    копейках (округление вверх: 6,30 + 2,33 % = 6,4468 → 6,45), иначе None."""
    if supplier_rate is None or member_rate is None:
        return None
    floor = member_rate_floor(supplier_rate)
    return floor.quantize(Decimal("0.01"), ROUND_UP) if member_rate < floor else None


def meter_self_consumption_kwh(garage: Garage, date_from: dt.date | None, date_to: dt.date) -> Decimal:
    """Собственное потребление счётчика гаража за территорией между
    показаниями, кВт·ч: Вт (ElectricitySettings.meter_self_consumption_w)
    × часы. Счётчик его не учитывает, кооператив за него платит — по
    договору с не членом кооператива возмещает владелец. Гаражам на
    территории — 0 (покрывается взносами)."""
    if not garage.outside_territory or date_from is None or date_to <= date_from:
        return Decimal("0")
    watts = get_electricity_settings().meter_self_consumption_w or Decimal("0")
    hours = Decimal((date_to - date_from).days * 24)
    return (watts * hours / Decimal("1000")).quantize(Decimal("0.001"), ROUND_HALF_UP)


_LIGHTING_PART = re.compile(r"^\s*(?:(\d+)\s*[×xхXХ*]\s*)?(\d+(?:[.,]\d+)?)\s*(?:вт|w)?\s*$", re.IGNORECASE)


def parse_lighting(text: str | None) -> list[tuple[int, Decimal]]:
    """Состав наружного освещения (ElectricitySettings.outdoor_lighting):
    «3×50, 5×8» → [(3, 50), (5, 8)]. Части через запятую, «;» или «+»;
    в части — «кол-во×Вт» (×, x, х, *) или просто Вт (1 светильник).
    Неразборчивая часть — ValueError."""
    parts = []
    for raw in re.split(r"[,;+\n]", text or ""):
        if not raw.strip():
            continue
        m = _LIGHTING_PART.match(raw)
        if m is None:
            raise ValueError(raw.strip())
        parts.append((int(m.group(1) or 1), Decimal(m.group(2).replace(",", "."))))
    return parts


def map_lamps_composition() -> str | None:
    """Состав освещения по фонарям на схеме территории с указанной
    мощностью (GarageMapObject.power_w) — в том же виде, что ручное поле:
    «3×50, 5×8». None — ни у одного фонаря на схеме мощность не указана."""
    powers = [
        w for (w,) in database.db_session.query(GarageMapObject.power_w)
        .filter(GarageMapObject.kind == "lamp", GarageMapObject.power_w.isnot(None), GarageMapObject.power_w > 0)
    ]
    if not powers:
        return None
    counts = {}
    for w in powers:
        counts[w] = counts.get(w, 0) + 1
    return ", ".join(f"{n}×{w}" if n > 1 else str(w) for w, n in sorted(counts.items(), key=lambda kv: -kv[0]))


def map_lamps_by_phase() -> dict[str, Decimal] | None:
    """Мощность фонарей схемы по фазам вводного щита, Вт: {"A": …, "B": …,
    "C": …}. None — ни у одного фонаря на схеме не указаны и фаза, и
    мощность (тогда мощность на фазе задаётся вручную в мониторинге)."""
    rows = (
        database.db_session.query(GarageMapObject.phase, GarageMapObject.power_w)
        .filter(GarageMapObject.kind == "lamp", GarageMapObject.phase.isnot(None),
                GarageMapObject.power_w.isnot(None), GarageMapObject.power_w > 0)
        .all()
    )
    if not rows:
        return None
    result = {"A": Decimal("0"), "B": Decimal("0"), "C": Decimal("0")}
    for phase, watts in rows:
        if phase in result:
            result[phase] += Decimal(watts)
    return result


def outdoor_lighting(settings: ElectricitySettings | None = None) -> tuple[Decimal, str | None, bool]:
    """Наружное освещение: (Вт, состав «3×50, 5×8», взят ли он со схемы).
    Если на схеме у фонарей указана мощность — считается по схеме, иначе
    по ручному полю ElectricitySettings.outdoor_lighting."""
    composition = map_lamps_composition()
    if composition:
        return lighting_watts(composition), composition, True
    settings = settings or get_electricity_settings()
    return lighting_watts(settings.outdoor_lighting), settings.outdoor_lighting, False


def lighting_watts(text: str | None) -> Decimal:
    """Суммарная мощность наружного освещения, Вт (0 — не задано/ошибка)."""
    try:
        return sum((count * watts for count, watts in parse_lighting(text)), Decimal("0"))
    except ValueError:
        return Decimal("0")


_DMS = re.compile(r"^\s*(-)?\s*(\d+(?:[.,]\d+)?)\s*(?:°|º|град\w*|\s)\s*"
                  r"(?:(\d+(?:[.,]\d+)?)\s*(?:'|′|’|мин\w*|\s)\s*"
                  r"(?:(\d+(?:[.,]\d+)?)\s*(?:\"|″|”|''|сек\w*)?)?)?\s*([NSСЮ])?(?:\.?\s*ш\.?)?\s*$", re.IGNORECASE)


def parse_latitude(text: str | None) -> Decimal | None:
    """Широта: десятичные градусы «57,625» или градусы-минуты-секунды
    «57°37'30"», «57 37 30», «57°37,5'», с N/С (север) или S/Ю (юг).
    Результат — градусы, 5 знаков (~1 м); None — не разобрать."""
    text = (text or "").strip()
    if not text:
        return None
    try:
        return Decimal(text.replace(",", ".").replace("−", "-")).quantize(Decimal("0.00001"))
    except InvalidOperation:
        pass
    m = _DMS.match(text.replace("−", "-"))
    if m is None:
        return None
    sign, deg, minutes, seconds, hemi = m.groups()
    num = lambda v: Decimal(v.replace(",", ".")) if v else Decimal("0")
    if num(minutes) >= 60 or num(seconds) >= 60:
        return None
    value = num(deg) + num(minutes) / 60 + num(seconds) / 3600
    if sign or (hemi and hemi.upper() in ("S", "Ю")):
        value = -value
    return value.quantize(Decimal("0.00001"))


def format_latitude_dms(value: Decimal | None) -> str:
    """57.625 → «57°37′30″ с. ш.» (для подсказки у поля)."""
    if value is None:
        return ""
    total = int((abs(Decimal(value)) * 3600).quantize(Decimal("1"), ROUND_HALF_UP))
    d, rest = divmod(total, 3600)
    mnt, sec = divmod(rest, 60)
    return f"{d}°{mnt:02d}′{sec:02d}″ " + (_("с. ш.") if value >= 0 else _("ю. ш."))


def night_hours(latitude: Decimal | float, start: dt.date, end: dt.date) -> Decimal:
    """Тёмные часы (от заката до восхода — так работает фотореле фонарей)
    с start по end включительно на широте latitude, по формуле длины дня
    (склонение Солнца по дню года, высота −0,833° с рефракцией). Оценка:
    реальное фотореле включается чуть позже заката и гаснет чуть раньше
    восхода, в пасмурную погоду — наоборот."""
    if end < start:
        return Decimal("0")
    phi = math.radians(float(latitude))
    h0 = math.radians(-0.833)
    total = 0.0
    day = start
    while day <= end:
        n = day.timetuple().tm_yday
        decl = math.radians(23.44) * math.sin(2 * math.pi * (284 + n) / 365)
        cos_w = (math.sin(h0) - math.sin(phi) * math.sin(decl)) / (math.cos(phi) * math.cos(decl))
        if cos_w <= -1:
            day_len = 24.0          # полярный день
        elif cos_w >= 1:
            day_len = 0.0           # полярная ночь
        else:
            day_len = 2 * math.degrees(math.acos(cos_w)) / 15
        total += 24 - day_len
        day += dt.timedelta(days=1)
    return Decimal(str(round(total, 1)))


# Группы гаражей для правил начисления: код → (название на странице правил,
# причина у гаража). Порядок — какая причина называется первой.
GARAGE_GROUPS: dict[str, tuple[str, str]] = {
    "abandoned": ("Заброшенные", "заброшен"),
    "not_ours": ("Другого кооператива", "другого кооператива"),
    "outside": ("За территорией", "за территорией"),
    "power_off": ("Отключённые от сети", "отключён от сети"),
    "no_meter": ("Без счётчика", "без счётчика"),
    "supervisor": ("Гаражи старших", "гараж старшего"),
}

def supervisor_garage_ids() -> set[int]:
    """Гаражи старших (группа «Гаражи старших»): которыми старший владеет, а с
    настройкой Cooperative.supervisor_contact_garages — и где он указан лицом
    для связи. Кэш на запрос — group_exclusion зовут на каждый гараж."""
    from flask import g, has_request_context
    if has_request_context() and "_supervisor_garage_ids" in g:
        return g._supervisor_garage_ids
    from .models import Cooperative, GarageContact, GarageOwnership, GarageSupervisor
    session = database.db_session
    people = select(GarageSupervisor.person_id)
    ids = {gid for (gid,) in session.query(GarageOwnership.garage_id).filter(GarageOwnership.person_id.in_(people))}
    if session.query(Cooperative.id).filter(Cooperative.supervisor_contact_garages.is_(True)).first() is not None:
        ids |= {gid for (gid,) in session.query(GarageContact.garage_id).filter(GarageContact.person_id.in_(people))}
    if has_request_context():
        g._supervisor_garage_ids = ids
    return ids


def no_charge_groups(fee_type: FeeType | None) -> set[str]:
    """Каким группам гаражей взнос не начисляется (FeeType.no_charge_groups).
    Правило не задано — заброшенным и отключённым от сети; земельный налог от
    электричества не зависит — только заброшенным."""
    if fee_type is not None and fee_type.no_charge_groups is not None:
        return {code for code in fee_type.no_charge_groups.split(",") if code in GARAGE_GROUPS}
    if fee_type is not None and fee_type.code == "land_tax":
        return {"abandoned"}
    return {"abandoned", "power_off"}


def group_exclusion(garage: Garage, fee_type: FeeType | None) -> str | None:
    """Почему взнос не начисляется гаражу по правилу (без исключений); None — начисляется."""
    off = no_charge_groups(fee_type)
    belongs = {
        "abandoned": lambda: garage.abandoned, "not_ours": lambda: garage.not_ours,
        "outside": lambda: garage.outside_territory, "power_off": lambda: garage.power_off,
        "no_meter": lambda: not garage.meters,
        "supervisor": lambda: garage.id in supervisor_garage_ids(),
    }
    for code, (_label, reason) in GARAGE_GROUPS.items():
        if code in off and belongs[code]():
            return _(reason)
    return None


def fee_exclusion_reason(garage: Garage, fee_type: FeeType | None) -> str | None:
    """Почему взнос не начисляется гаражу; None — начисляется. Исключение
    гаража (Garage.fee_exceptions) главнее правила (страница «Правила
    начисления», app/charge_rules.py)."""
    if fee_type is not None:
        for exception in garage.fee_exceptions:
            if exception.fee_type_id == fee_type.id:
                if exception.charge:
                    return None
                return _("исключение: {reason}", reason=exception.reason or _("причина не указана"))
    return group_exclusion(garage, fee_type)


def garage_fee_excluded(garage: Garage, fee_type: FeeType | None) -> bool:
    return fee_exclusion_reason(garage, fee_type) is not None


def bank_fee_multiplier(bank_account) -> Decimal:
    """Множитель «надбавки на комиссию банка» (BankAccount.bank_fee_percent
    счёта, на который придёт платёж; у каждого банка свой процент):
    1 / (1 − %), а не 1 + % — банк (Сбербанк, реестр платежей) берёт
    комиссию с ОПЛАЧЕННОЙ суммы, а не с нужной кооперативу: оплачено
    1432,56 → комиссия 1,6% = 22,92 → зачислено 1409,64. С 1 + % на счёт
    поступало бы на ~0,026% меньше нужного (1409,64 × 1,016 = 1432,19 →
    зачислено 1409,28). Используется при начислении земельного налога
    (compute_land_tax — комиссия входит в само начисление) и через
    amount_with_bank_fee — в сумме к оплате за электроэнергию. Без счёта
    (None) — надбавки нет."""
    percent = (bank_account.bank_fee_percent if bank_account is not None else None) or Decimal("0")
    return Decimal("100") / (Decimal("100") - percent)


def amount_with_bank_fee(debt: Decimal, bank_account) -> Decimal:
    """Сумма К ОПЛАТЕ за электроэнергию (ПД-4/QR и реестр начислений) —
    долг считается по факту потребления, без комиссии; надбавка (см.
    bank_fee_multiplier, процент счёта bank_account) — только в сумме этого
    перевода, чтобы после удержания банком комиссии на счёт кооператива
    поступил ровно долг. Округление до копейки half-up — при комиссии
    банка, тоже округлённой half-up, зачисленная сумма совпадает с долгом
    копейка в копейку (проверено перебором долгов 0,01–3000 ₽ при 1,6%)."""
    return (debt * bank_fee_multiplier(bank_account)).quantize(Decimal("0.01"), ROUND_HALF_UP)


def amount_without_bank_fee(amount: Decimal, bank_account) -> Decimal:
    """Обратное к amount_with_bank_fee: сколько из поступившей на счёт
    bank_account суммы остаётся кооперативу после комиссии банка (amount ×
    (1 − %)). Нужно при разнесении строки выписки на электричество: банк,
    который не удерживает комиссию из самого платежа (у Модульбанка amount
    в истории операций — «без учёта банковской комиссии»), показывает в выписке полную оплаченную сумму —
    вместе с надбавкой, и без вычета гаражу досталась бы переплата на её
    размер. Реестр платежей Сбера передаёт уже сумму зачисления
    (credited_amount) и сюда не попадает. Округляется, как у банка, сама
    комиссия (half-up до копейки), а не остаток — на границе полкопейки
    это даёт разные результаты."""
    percent = (bank_account.bank_fee_percent if bank_account is not None else None) or Decimal("0")
    fee = (amount * percent / Decimal("100")).quantize(Decimal("0.01"), ROUND_HALF_UP)
    return amount - fee


def land_tax_total(coop: Cooperative | None) -> Decimal | None:
    """Земельный налог кооператива к уплате за год: кадастровая стоимость ×
    ставка. Это расход кооператива; начисления членам (compute_land_tax)
    в сумме другие — с % банка и вычетами за приватизированные участки."""
    if coop is None or coop.cadastral_value is None or coop.land_tax_rate_percent is None:
        return None
    return (coop.cadastral_value * coop.land_tax_rate_percent / Decimal("100")).quantize(Decimal("0.01"))


def compute_land_tax(year: int) -> dict[int, Decimal] | None:
    """
    Автоматический расчёт земельного налога на гараж.

    Формула:
    - чистая налогооблагаемая площадь = cadastral_area (текущая площадь
      кооператива на кадастровой карте, уже без приватизированных участков)
    - налог за 1 м2 = (cadastral_value / чистая площадь) * ставка налога, %
      (без промежуточного округления)
    - налог на общую территорию (на единицу коэффициента) = налог за 1 м2 *
      (common_area / сумма коэффициентов ВСЕХ гаражей) — делится не
      поголовно, а пропорционально коэффициенту (Garage.coefficient): у
      гаража с коэффициентом 2 доля в общей территории будет вдвое больше,
      чем у гаража с коэффициентом 1 (умножение на coefficient — ниже,
      общее для всех слагаемых)
      - эту часть платят АБСОЛЮТНО ВСЕ (и приватизированные, и нет)
    - налог под самим гаражом = налог за 1 м2 * standard_garage_land_area
      - эту часть платят ТОЛЬКО владельцы НЕприватизированных гаражей
    - ИТОГО для неприватизированного гаража: (налог на общую территорию + налог под гаражом) / (1 − % банка)
    - ИТОГО для приватизированного гаража: (налог на общую территорию МИНУС
      стоимость превышения фактической приватизированной площади над
      стандартной, если положительно, иначе 0) / (1 − % банка) — участок
      уже приватизирован и платится напрямую государству, а если он ещё и
      больше стандартного надела, разница вычитается из доли в общей
      территории (не суммируется поверх); % банка применяется в любом
      случае — это комиссия за зачисление платежа на счёт кооператива, не
      зависит от того, приватизирован участок или нет
    - Результат умножается на коэффициент гаража (coefficient)
    - Далее сумма делится между собственниками по их долям.

    Возвращает {garage_id: сумма} или None, если не хватает исходных данных
    (не указаны cadastral_area или cadastral_value).
    """
    coop = database.db_session.query(Cooperative).first()
    if coop is None:
        return None
    if coop.cadastral_area is None or coop.cadastral_value is None:
        return None
    if coop.common_area is None:
        return None

    # Гаражи, которым земельный налог не начисляется (правила начисления, см.
    # fee_exclusion_reason), не участвуют и в делении общей территории.
    land_tax_type = database.db_session.query(FeeType).filter_by(code="land_tax").first()
    garages = [g for g in database.db_session.query(Garage).all() if not garage_fee_excluded(g, land_tax_type)]
    if len(garages) == 0:
        return {}

    net_taxable_area = coop.cadastral_area
    if net_taxable_area <= 0:
        return None

    total_coefficient = sum((g.coefficient for g in garages), Decimal("0"))
    if total_coefficient <= 0:
        return None

    total_tax = coop.cadastral_value * (coop.land_tax_rate_percent / Decimal("100"))
    price_per_sqm = total_tax / net_taxable_area  # полная точность, без промежуточного округления

    # На единицу коэффициента — итоговая доля каждого гаража получится
    # умножением на его coefficient при формировании garage_tax ниже.
    common_area_tax = price_per_sqm * (coop.common_area / total_coefficient)
    standard_area = coop.standard_garage_land_area or Decimal("30")
    # % банка — того счёта, на который выставляются ПД-4 (основного): туда
    # и придёт оплата начисления.
    bank_multiplier = bank_fee_multiplier(get_primary_bank_account())

    result = {}
    for garage in garages:
        if garage.land_privatized:
            # Только доля в налоге за дороги — участок уже приватизирован.
            garage_tax = common_area_tax
            # Если фактически приватизированная площадь больше стандартной
            # (той, что для неприватизированных гаражей учитывается как
            # "площадь под гаражом") — стоимость превышения вычитается из
            # доли в налоге на общую территорию: разница уже "выкуплена"
            # собственником у кооператива при приватизации сверх нормы, не
            # повод дополнительно её ему начислять. Отрицательный итог
            # обнуляется — начисление не превращается в переплату
            # кооператива в пользу собственника.
            if garage.privatized_land_area is not None and garage.privatized_land_area > standard_area:
                excess_area = garage.privatized_land_area - standard_area
                garage_tax = max(garage_tax - excess_area * price_per_sqm, Decimal("0"))
            # % банка — комиссия за зачисление платежа на счёт кооператива,
            # применяется независимо от приватизации участка (см. докстринг).
            garage_tax = garage_tax * bank_multiplier
        else:
            under_building = standard_area * price_per_sqm
            garage_tax = (under_building + common_area_tax) * bank_multiplier
        # Коэффициент гаража (напр. 2 — двойной гараж, 0.5 — маленький)
        garage_tax = garage_tax * garage.coefficient
        result[garage.id] = garage_tax.quantize(Decimal("0.01"))
    return result


def dues_due_date(coop: Cooperative, year: int) -> dt.date | None:
    """
    Дата, до которой должен быть оплачен взнос за данный год (единая по
    уставу дата в году — см. Cooperative.dues_due_day/dues_due_month).
    None, если срок не настроен в реквизитах кооператива. День подрезается
    до последнего дня месяца, если в этом году короче (напр. 30/31 февраля).
    """
    if not coop or not coop.dues_due_day or not coop.dues_due_month:
        return None
    last_day = calendar.monthrange(year, coop.dues_due_month)[1]
    return dt.date(year, coop.dues_due_month, min(coop.dues_due_day, last_day))


def charge_due_date(coop: Cooperative, charge) -> dt.date | None:
    """
    Срок оплаты конкретного начисления для пени: срок оплаты взносов его
    года (dues_due_date), а если начисление заведено позже (Charge.created_on)
    — день заведения. Пеня — со следующего дня. None, если срок не настроен.
    """
    due = dues_due_date(coop, charge.year)
    if due is not None and charge.created_on is not None and charge.created_on > due:
        return charge.created_on
    return due


def key_rate_on(as_of: dt.date) -> KeyRate | None:
    """Действующая на указанную дату запись ключевой ставки ЦБ РФ (последняя не позже as_of)."""
    return (
        database.db_session.query(KeyRate)
        .filter(KeyRate.effective_date <= as_of)
        .order_by(KeyRate.effective_date.desc(), KeyRate.id.desc())
        .first()
    )


def penalty_sibling_account(member_account: MemberAccount) -> MemberAccount | None:
    """
    Для обычного (не пенного) счёта находит соответствующий счёт пени —
    тот же человек, тот же гараж, тот же код вида взноса (type_code), но
    is_penalty=True. Используется, чтобы при печати ПД-4 на земельный налог
    или взнос автоматически прицепить ПД-4 на пеню, если она есть.
    """
    if member_account.fee_type.is_penalty or not member_account.fee_type.type_code:
        return None
    return (
        database.db_session.query(MemberAccount)
        .join(FeeType, MemberAccount.fee_type_id == FeeType.id)
        .filter(
            MemberAccount.person_id == member_account.person_id,
            MemberAccount.garage_id == member_account.garage_id,
            FeeType.type_code == member_account.fee_type.type_code,
            FeeType.is_penalty.is_(True),
        )
        .first()
    )


def get_primary_bank_account():
    """Основной расчётный счёт кооператива (для реквизитов получателя на ПД-4)."""
    from .models import BankAccount
    return (
        database.db_session.query(BankAccount)
        .filter(BankAccount.is_archived.is_(False))
        .order_by(BankAccount.is_primary.desc(), BankAccount.id)
        .first()
    )


_NON_DIGIT_RE = re.compile(r"\D")


def account_digits(value: str | None) -> str:
    """
    Р/с, БИК и к/с — в поля QR-кода (ГОСТ Р 56042-2014: PersonalAcc/BIC/
    CorrespAcc) должны попадать строго цифрами, без пробелов/дефисов, ровно
    той длины, что и настоящий номер счёта (20 цифр у р/с и к/с, 9 у БИК).
    В самих реквизитах кооператива (BankAccount.checking_account и т.п.)
    номер может быть внесён с пробелами-разрядами для читаемости человеком
    (как на банковской выписке) — именно из-за лишних пробелов Сбербанк
    отказывался принимать QR-код («Нельзя оплатить по этому QR-коду»):
    PersonalAcc получался длиннее 20 символов и переставал быть валидным
    номером счёта. Тем же способом печатается и видимый номер Р/сч на самой
    квитанции ПД-4 (см. pd4/print.html — Jinja-глобал, зарегистрирован в
    app/__init__.py) — без пробелов, независимо от того, как он записан в
    реквизитах.
    """
    return _NON_DIGIT_RE.sub("", value or "")


def compact_requisite(value: str | None) -> str | None:
    """ИНН, КПП, ОГРН, БИК — без пробелов (лишний пробел при вставке из
    письма/PDF делает КПП длиннее 9 символов и ломает сравнение по ИНН).
    Пустое — None."""
    return re.sub(r"\s+", "", value or "") or None


def tidy_account_number(value: str | None) -> str | None:
    """Номер счёта как ввели — разрядные пробелы для читаемости сохраняются
    (см. account_digits), но без пробелов по краям и двойных пробелов."""
    return " ".join((value or "").split()) or None


# Сбербанк при переводе по реквизитам отвергает назначение со знаками
# «;», «|», «!» (подсказка в его приложении: «без знаков типа ; | !»), ВТБ
# такие пропускает. Убираем только их (и переводы строк) — заменой на
# пробел; остальной текст, в том числе кавычки и № из названия вида взноса,
# не трогаем.
_PAYMENT_TEXT_UNSAFE_RE = re.compile(r"[;|!\r\n\t]")
PURPOSE_MAX_LEN = 210


def payment_text(value) -> str:
    text = " ".join(_PAYMENT_TEXT_UNSAFE_RE.sub(" ", str(value or "")).split())
    return re.sub(r" ([,.])", r"\1", text)


def _qr_value(value) -> str:
    """Значение поля QR (ГОСТ Р 56042-2014): «|» — разделитель полей, внутри
    значения его быть не может (поле «съело» бы следующее), переводы строк —
    тоже."""
    return " ".join(str(value).replace("|", " ").split())


def pd4_purpose(account_number: str, fee_name: str, garage_number=None) -> str:
    """«Назначение платежа» для ПД-4 и её QR-кода: «ЛС 10640 Членский взнос,
    гараж №12». Номер лицевого счёта — В НАЧАЛЕ: межбанковский перевод не
    несёт отдельного поля «лицевой счёт» (PersAcc из QR до банка
    получателя не доходит), остаётся только этот текст, а банки обрезают
    назначение до 210 символов и часть приложений показывает человеку для
    правки лишь его начало. Формат «ЛС <номер>» распознаёт
    bank_sync.extract_account_number. Не переводится: это текст для банка.
    Без «;» и прочих символов, которые банки не принимают (payment_text)."""
    garage = f", гараж №{garage_number}" if garage_number is not None else ""
    return payment_text(f"ЛС {account_number} {fee_name}{garage}")[:PURPOSE_MAX_LEN]


def pd4_qr_payload(coop: Cooperative, bank_account, member_account: MemberAccount, amount: Decimal) -> str:
    """
    Строка для QR-кода платёжки по стандарту ГОСТ Р 56042-2014 (тот же формат,
    что используют банковские приложения при сканировании квитанций).
    """
    payer = member_account.person
    fields = {
        "Name": coop.short_name or coop.full_name,
        "PersonalAcc": account_digits(bank_account.checking_account) if bank_account else "",
        "BankName": bank_account.bank_name if bank_account else "",
        "BIC": account_digits(bank_account.bik) if bank_account else "",
        "CorrespAcc": account_digits(bank_account.correspondent_account) if bank_account else "",
        "PayeeINN": coop.inn,
        "KPP": coop.kpp,
        "Purpose": pd4_purpose(
            member_account.account_number, member_account.fee_type.name,
            member_account.garage.number if member_account.garage else None,
        ),
        "Sum": str(int((amount * 100).to_integral_value())),
        "LastName": payer.full_name,
        "PersAcc": member_account.account_number,
    }
    return "ST00012|" + "|".join(f"{k}={_qr_value(v)}" for k, v in fields.items() if v)


def pd4_qr_payload_electricity(coop: Cooperative, bank_account, garage: Garage, personal_account, amount: Decimal) -> str:
    """
    То же самое, но для лицевого счёта на электричество (PersonalAccount) — он общий
    на гараж, без привязки к конкретному собственнику, поэтому в поле «ФИО плательщика»
    подставляются все текущие собственники гаража через запятую.
    """
    owners = ", ".join(o.person.full_name for o in garage.ownerships)
    payer_name = owners or f"Гараж №{garage.number}"
    electricity_fee_type = database.db_session.query(FeeType).filter_by(code="electricity").first()
    purpose_label = electricity_fee_type.name if electricity_fee_type else "Электроэнергия"
    fields = {
        "Name": coop.short_name or coop.full_name,
        "PersonalAcc": account_digits(bank_account.checking_account) if bank_account else "",
        "BankName": bank_account.bank_name if bank_account else "",
        "BIC": account_digits(bank_account.bik) if bank_account else "",
        "CorrespAcc": account_digits(bank_account.correspondent_account) if bank_account else "",
        "PayeeINN": coop.inn,
        "KPP": coop.kpp,
        "Purpose": pd4_purpose(personal_account.account_number, purpose_label, garage.number),
        "Sum": str(int((amount * 100).to_integral_value())),
        "LastName": payer_name,
        "PersAcc": personal_account.account_number,
    }
    return "ST00012|" + "|".join(f"{k}={_qr_value(v)}" for k, v in fields.items() if v)