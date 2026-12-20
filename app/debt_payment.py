"""
Оплата долга одной суммой: человек должен по нескольким счетам и даёт,
сколько может. Деньги раскладываются по счетам сами, в порядке:
1) взносы и налог — на них набегает пеня; сначала самые старые начисления
   по всем счетам;
2) электроэнергия его гаражей;
3) пеня.
Дали больше, чем весь долг, — остаток переплатой на членский взнос.

На каждый счёт записывается обычный платёж (его можно поправить или
удалить отдельно), общая сумма — в комментарии.
"""
import datetime as dt
from decimal import Decimal

from . import audit, database
from .accounting import charge_sort_date
from .i18n import translate as _
from .models import Garage, MemberAccount, Payment, Person
from .offsets import _reallocate_target, debts


class DebtPaymentError(ValueError):
    """Текст — для пользователя."""


def _unpaid(target, debt: Decimal) -> list[tuple[dt.date, Decimal]]:
    """Непогашенные части начислений, старые первыми: оплаты закрывают
    начисления по порядку (accounting._reallocate_fifo)."""
    charges = sorted(target.charges, key=charge_sort_date)
    paid = sum((c.amount for c in charges), Decimal("0")) - debt
    result = []
    for charge in charges:
        covered = min(charge.amount, max(paid, Decimal("0")))
        paid -= covered
        if charge.amount > covered:
            result.append((charge_sort_date(charge), charge.amount - covered))
    return result


def debt_queue(person: Person) -> list[dict]:
    """Очередь погашения: [{"key", "target", "label", "number", "amount"}] —
    части долга в том порядке, в каком их закрывают деньги."""
    parts = []
    for row in debts(person):
        target = row["target"]
        stage = 1 if isinstance(target, Garage) else 2 if target.fee_type.is_penalty else 0
        for date, amount in _unpaid(target, row["debt"]):
            parts.append((stage, date, {**row, "amount": amount}))
    parts.sort(key=lambda p: p[:2])
    return [part for _stage, _date, part in parts]


def surplus_account(person: Person) -> MemberAccount | None:
    """Куда записать переплату: действующий счёт членского взноса."""
    accounts = [a for a in database.db_session.query(MemberAccount).filter_by(person_id=person.id, is_archived=False)
                .order_by(MemberAccount.account_number) if a.fee_type.code == "membership"]
    return accounts[0] if accounts else None


def split(person: Person, amount: Decimal) -> list[dict]:
    """Разложить сумму: [{"target", "label", "number", "amount"}] по счетам."""
    result: dict[str, dict] = {}

    def put(key, target, label, number, part):
        row = result.setdefault(key, {"target": target, "label": label, "number": number, "amount": Decimal("0")})
        row["amount"] += part

    left = amount
    for part in debt_queue(person):
        if left <= 0:
            break
        taken = min(left, part["amount"])
        put(part["key"], part["target"], part["label"], part["number"], taken)
        left -= taken
    if left > 0:
        account = surplus_account(person)
        if account is None:
            raise DebtPaymentError(_("Сумма больше долга, а счёта членского взноса для переплаты у человека нет — внесите остаток на нужный счёт отдельно."))
        where = f"№{account.garage.number} · " if account.garage else ""
        put(f"account-{account.id}", account, where + account.fee_type.name, account.account_number, left)
    return list(result.values())


def pay(person: Person, amount: Decimal, date: dt.date, comment: str = "") -> list[dict]:
    """Записать платежи. Не коммитит. -> split()."""
    if amount <= 0:
        raise DebtPaymentError(_("Сумма платежа должна быть больше нуля."))
    amount = amount.quantize(Decimal("0.01"))
    rows = split(person, amount)
    note = f"оплата долга, всего {audit.format_amount(amount)}" + (f": {comment.strip()}" if comment.strip() else "")
    for row in rows:
        target = row["target"]
        if isinstance(target, Garage):
            payment = Payment(garage_id=target.id, comment=note[0].upper() + note[1:])
        else:
            payment = Payment(account_id=target.id, comment=f"Л/С {target.account_number}: {note}")
        payment.date, payment.amount, payment.payer_person_id = date, row["amount"], person.id
        database.db_session.add(payment)
    database.db_session.flush()
    for row in rows:
        _reallocate_target(row["target"])
    audit.record(
        "payment.create", entity_type="person", entity_id=person.id,
        summary=f"Оплата долга {audit.format_amount(amount)} от {audit.format_date(date)}, {person.short_name}: "
                + "; ".join(f"{r['label']} — {audit.format_amount(r['amount'])}" for r in rows),
    )
    return rows
