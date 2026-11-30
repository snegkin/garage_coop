"""
Зачёт встречных требований с человеком (ст. 410 ГК РФ): кооператив должен
человеку (начисленная оплата труда, траты за свой счёт к возмещению — см.
year_report.owed_people, «К выплате людям»), а человек должен кооперативу
(взносы, электричество, земельный налог, пеня). Вместо того чтобы
перечислять деньги туда и обратно, долги гасятся друг другом.

Зачёт — связанные записи без движения денег:
- оплата «зачётом» у контрагента на имя человека (CounterpartyPayment без
  банка) — гасит долг кооператива перед ним;
- платежи на его лицевые счета и счета гаражей за электричество
  (Payment.offset_settlement_id → эта оплата) — гасят его долги.
Сумма оплаты всегда равна сумме платежей. Отменяется только целиком
(cancel_offset); при удалении одного лицевого счёта его доля из зачёта
убирается (drop_offset_payment).
"""
import datetime as dt
from decimal import Decimal

from . import database
from .accounting import (
    balance, counterparty_balance, reallocate_counterparty_expenses, reallocate_garage_charges,
    reallocate_member_charges,
)
from .models import Counterparty, CounterpartyPayment, Expense, Garage, GarageOwnership, MemberAccount, Payment, Person


class OffsetError(ValueError):
    """Текст — для пользователя."""


def creditors(person: Person) -> list[dict]:
    """Кто из контрагентов — это долг кооператива перед человеком: расходы с
    ним в получателях (Expense.person_id) у контрагента на его имя, ещё не
    выплаченные. Обычно один. [{"counterparty", "owed"}], больший долг первым."""
    from .year_report import CASH_COUNTERPARTY_NAME

    ids = {cp_id for (cp_id,) in database.db_session.query(Expense.counterparty_id)
           .filter(Expense.person_id == person.id).distinct()}
    rows = []
    for counterparty in database.db_session.query(Counterparty).filter(Counterparty.id.in_(ids)):
        if counterparty.name == CASH_COUNTERPARTY_NAME:
            continue
        owed = -counterparty_balance(counterparty)
        if owed > 0:
            rows.append({"counterparty": counterparty, "owed": owed})
    return sorted(rows, key=lambda r: -r["owed"])


def debts(person: Person) -> list[dict]:
    """Долги человека перед кооперативом, которые можно погасить зачётом:
    его лицевые счета и счета за электричество его гаражей с долгом.
    [{"key", "target", "debt", "label", "number"}]; key — для поля формы."""
    rows = []
    garages = sorted(
        (o.garage for o in database.db_session.query(GarageOwnership).filter_by(person_id=person.id)
         if o.garage.account is not None),
        key=lambda g: g.id,
    )
    for garage in garages:
        debt = -balance(garage)
        if debt > 0:
            rows.append({"key": f"garage-{garage.id}", "target": garage, "debt": debt,
                         "label": f"№{garage.number} · электроэнергия", "number": garage.account.account_number})
    accounts = (database.db_session.query(MemberAccount).filter_by(person_id=person.id)
                .order_by(MemberAccount.account_number).all())
    for account in accounts:
        debt = -balance(account)
        if debt > 0:
            where = f"№{account.garage.number} · " if account.garage else ""
            rows.append({"key": f"account-{account.id}", "target": account, "debt": debt,
                         "label": where + account.fee_type.name, "number": account.account_number})
    return rows


def _reallocate_target(target) -> None:
    if isinstance(target, Garage):
        reallocate_garage_charges(target)
    else:
        reallocate_member_charges(target)


def create_offset(person: Person, counterparty: Counterparty, date: dt.date,
                  items: list[tuple[object, Decimal]], basis: str | None = None) -> CounterpartyPayment:
    """Зачесть долг кооператива перед человеком (у этого контрагента) в
    погашение его долгов: items — [(MemberAccount | Garage, сумма)]. Каждая
    сумма — не больше долга по счёту, всего — не больше долга кооператива."""
    from .i18n import fmt2, translate as _

    items = [(target, amount) for target, amount in items if amount]
    if not items:
        raise OffsetError(_("Укажите, какие долги погасить зачётом, и суммы."))
    owed = next((r["owed"] for r in creditors(person) if r["counterparty"].id == counterparty.id), None)
    if owed is None:
        raise OffsetError(_("Кооператив сейчас ничего не должен {name}.").format(name=person.short_name))
    allowed = {row["key"]: row for row in debts(person)}
    total = Decimal("0")
    for target, amount in items:
        key = f"garage-{target.id}" if isinstance(target, Garage) else f"account-{target.id}"
        row = allowed.get(key)
        if row is None:
            raise OffsetError(_("Зачётом гасятся только долги самого человека — по его счетам и гаражам."))
        if amount < 0:
            raise OffsetError(_("Сумма зачёта не может быть отрицательной."))
        if amount > row["debt"]:
            raise OffsetError(_("По счёту {number} долг {debt} ₽ — больше зачесть нельзя.").format(
                number=row["number"], debt=fmt2(row["debt"])))
        total += amount
    if total > owed:
        raise OffsetError(_("Кооператив должен {name} {owed} ₽ — зачесть больше нельзя (указано {total} ₽).").format(
            name=person.short_name, owed=fmt2(owed), total=fmt2(total)))

    basis = (basis or "").strip()
    suffix = f" ({basis})" if basis else ""
    settlement = CounterpartyPayment(
        counterparty_id=counterparty.id, date=date, amount=total, adjusts_bank_balance=False,
        comment=(_("Зачёт встречных требований: погашены долги {name} перед кооперативом").format(
            name=person.short_name) + suffix)[:2000],
    )
    database.db_session.add(settlement)
    database.db_session.flush()
    comment = (_("Зачёт встречных требований: в счёт долга кооператива перед {name}").format(
        name=person.short_name) + suffix)[:2000]
    for target, amount in items:
        payment = Payment(date=date, amount=amount, payer_person_id=person.id, comment=comment,
                          offset_settlement_id=settlement.id)
        if isinstance(target, Garage):
            payment.garage_id = target.id
        else:
            payment.account_id = target.id
        database.db_session.add(payment)
    database.db_session.flush()
    for target, _amount in items:
        _reallocate_target(target)
    reallocate_counterparty_expenses(counterparty)
    return settlement


def is_offset_settlement(payment: CounterpartyPayment) -> bool:
    return database.db_session.query(Payment).filter(Payment.offset_settlement_id == payment.id).first() is not None


def cancel_offset(settlement: CounterpartyPayment) -> list:
    """Отменить зачёт целиком: оплату «зачётом» и все платежи на счетах.
    Возвращает затронутые счета/гаражи."""
    counterparty = settlement.counterparty
    payments = database.db_session.query(Payment).filter(Payment.offset_settlement_id == settlement.id).all()
    targets = [p.garage if p.garage_id is not None else p.account for p in payments]
    for payment in payments:
        database.db_session.delete(payment)
    database.db_session.delete(settlement)
    database.db_session.flush()
    for target in {id(t): t for t in targets}.values():
        _reallocate_target(target)
    reallocate_counterparty_expenses(counterparty)
    return targets


def drop_offset_payment(payment: Payment) -> None:
    """Убрать из зачёта один платёж (счёт удаляют): оплата «зачётом»
    уменьшается на его сумму, без платежей — удаляется. Пересчёт счёта —
    на вызывающей стороне."""
    settlement = payment.offset_settlement
    database.db_session.delete(payment)
    database.db_session.flush()
    if settlement is None:
        return
    counterparty = settlement.counterparty
    settlement.amount -= payment.amount
    if settlement.amount <= 0:
        database.db_session.delete(settlement)
    database.db_session.flush()
    reallocate_counterparty_expenses(counterparty)
