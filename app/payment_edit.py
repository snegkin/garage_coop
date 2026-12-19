"""
Правка внесённого платежа — на лицевой счёт члена (finance.edit_member_payment)
и на гараж за электроэнергию (garages.edit_payment): дата, сумма, комментарий,
у гаража ещё плательщик.

Платёж, разнесённый из выписки или реестра, повторяет банковскую операцию:
дата и сумма у него не правятся, только остальное. Платёж без денег
(подарок, зачёт, списание по амнистии) — половина парной записи, его не
правят, а отменяют своей кнопкой.
"""
import datetime as dt
from decimal import InvalidOperation

from . import audit, database
from .i18n import parse_decimal, translate as _
from .models import BankStatementLine, Payment, PaymentRegistryEntry


def is_paired(payment: Payment) -> bool:
    return any(link is not None for link in (
        payment.offset_charge_id, payment.gift_expense_id, payment.offset_settlement_id, payment.amnesty_for_charge_id))


def paired_payment_ids(payments: list[Payment]) -> set[int]:
    return {p.id for p in payments if is_paired(p)}


def bank_payment_ids(payments: list[Payment]) -> set[int]:
    """Платежи, разнесённые из выписки или реестра."""
    ids = [p.id for p in payments]
    s = database.db_session
    return {pid for model in (BankStatementLine, PaymentRegistryEntry)
            for (pid,) in s.query(model.matched_payment_id).filter(model.matched_payment_id.in_(ids))}


def apply(payment: Payment, f) -> tuple[str | None, str]:
    """Записать правку из формы. -> (ошибка или None, «было → стало» для
    журнала). Не коммитит и не пересчитывает разнесение."""
    if is_paired(payment):
        return _("Это зачёт, подарок или списание, а не оплата — его можно только отменить."), ""
    date, amount = payment.date, payment.amount
    if not bank_payment_ids([payment]):
        try:
            date = dt.date.fromisoformat(f.get("date") or "")
        except ValueError:
            return _("Проверьте дату платежа."), ""
        try:
            amount = parse_decimal(f.get("amount") or "")
        except InvalidOperation:
            return _("Проверьте сумму платежа."), ""
        if amount <= 0:
            return _("Сумма платежа должна быть больше нуля."), ""
    change = (f"{audit.format_amount(payment.amount)} от {audit.format_date(payment.date)} → "
              f"{audit.format_amount(amount)} от {audit.format_date(date)}")
    payment.date, payment.amount = date, amount
    payment.comment = (f.get("comment") or "").strip() or None
    return None, change
