"""
Приём платежей без расчётного счёта (Cooperative.payment_method). Кооператив
без юрлица принимает взносы лично: наличными — старшему по гаражу
(GarageSupervisor) или председателю, а если разрешено настройкой и получатель
сам вписал в профиле телефон и банк — ещё и переводом ему по СБП. Вместо
платёжек ПД-4 владелец видит страницу «Кому платить» (pd4.print_slips).
Поступившее вносит получатель вручную: перевод на личную карту сайт не видит.
"""
from decimal import Decimal

from . import database
from .accounting import balance, payment_text
from .models import Cooperative, Garage, GarageSupervisor, Person

BANK, CASH, CASH_SBP = "bank", "cash", "cash_sbp"
PAYMENT_METHODS = {
    BANK: "На расчётный счёт кооператива",
    CASH: "Наличными лично старшему по гаражам или председателю",
    CASH_SBP: "Наличными лично или переводом по СБП старшему либо председателю",
}


def payment_method() -> str:
    row = database.db_session.query(Cooperative.payment_method).first()
    return row[0] if row and row[0] in PAYMENT_METHODS else BANK


def is_personal() -> bool:
    return payment_method() != BANK


def requisites_line(coop, sep: str = " ") -> str:
    """«ИНН …, КПП …, ОГРН …» — только заполненные: у кооператива без
    юрлица их нет."""
    from .i18n import translate as _
    if coop is None:
        return ""
    pairs = ((_("ИНН"), coop.inn), (_("КПП"), coop.kpp), (_("ОГРН"), coop.ogrn))
    return ", ".join(f"{label}{sep}{value}" for label, value in pairs if value)


def may_receive(person: Person | None) -> bool:
    """Платежи принимают старшие по гаражам и председатель."""
    if person is None or person.is_archived:
        return False
    return person.is_chairman or database.db_session.query(GarageSupervisor.id).filter(
        GarageSupervisor.person_id == person.id).first() is not None


def recipients(garage: Garage | None, payer_id: int | None = None) -> list[Person]:
    """Кому платить за гараж: его старшие, а если их нет — председатель.
    Самому себе не платят: старший за свой гараж платит председателю."""
    s = database.db_session
    people = []
    if garage is not None:
        people = (
            s.query(Person).join(GarageSupervisor, GarageSupervisor.person_id == Person.id)
            .filter(GarageSupervisor.garage_id == garage.id, Person.is_archived.is_(False), Person.id != (payer_id or 0))
            .order_by(Person.full_name).all()
        )
    return people or s.query(Person).filter(
        Person.is_chairman.is_(True), Person.is_archived.is_(False), Person.id != (payer_id or 0)).all()


def amount_to_copy(amount: Decimal) -> str:
    """Для вставки в приложение банка: рубли без копеек, если их нет."""
    return str(int(amount)) if amount == int(amount) else f"{amount:.2f}".replace(".", ",")


def build_groups(accounts, garages, payer_id: int | None, own_garages=()) -> list[dict]:
    """Долги по гаражам: [{garage, recipients, rows: [(вид, счёт, сумма)],
    total, message}]. own_garages — показать и без долга (заплатить вперёд)."""
    groups: dict[int | None, dict] = {}

    def group(garage):
        key = garage.id if garage is not None else None
        if key not in groups:
            groups[key] = {"garage": garage, "recipients": recipients(garage, payer_id), "rows": [], "total": Decimal("0")}
        return groups[key]

    def add(garage, name, number, debt):
        if debt < 0:
            g = group(garage)
            g["rows"].append((name, number, -debt))
            g["total"] += -debt

    for garage in own_garages:
        group(garage)
    for garage in garages:
        if garage.account is not None:
            add(garage, "Электроэнергия", garage.account.account_number, balance(garage))
    for account in accounts:
        add(account.garage, account.fee_type.name, account.account_number, balance(account))
    receives = may_receive(database.db_session.get(Person, payer_id)) if payer_id else False
    for g in groups.values():
        g["own"] = receives and not g["recipients"]  # председатель за свой гараж
        # Сообщение к переводу: по нему получатель поймёт, что и за какой гараж.
        parts = [f"Гараж {g['garage'].number}"] if g["garage"] is not None else []
        g["message"] = payment_text(", ".join(parts + [name for name, _number, _amount in g["rows"]]))[:140]
        g["copy_total"] = amount_to_copy(g["total"])
    return list(groups.values())
