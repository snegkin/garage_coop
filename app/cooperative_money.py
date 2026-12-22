"""
«Деньги кооператива» — раздел годового отчёта председателя: остаток на
начало года, сколько собрано (взносы, земельный налог, электроэнергия) и
потрачено по тем же направлениям, остаток на конец года и где он лежит.

Собирается сам каждый год: остаток на начало — это остаток на конец из
отчёта за прошлый год, вручную его вписывают один раз, в первом отчёте на
сайте (AnnualReport.opening_balance).

Остаток считается «по обязательствам», как в отчётах до сайта: остаток на
начало + собрано − потрачено, где потрачено — расходы года, даже если счёт
оплачен в январе. Поэтому он не равен деньгам на счёте; разницу
показывает расшифровка: банк, наличные, авансы у поставщиков, долги
кооператива. Что не сошлось (удержанные банком комиссии, строка, которой
нет в выписке) — отдельной строкой, а не молча.
"""
import datetime as dt
from decimal import Decimal

from . import database
from .accounting import counterparty_balance, get_electricity_settings
from .gifts import GIFT_SETTLEMENT_COMMENT
from .models import AnnualReport, BankAccount, BankStatementLine, Counterparty, CounterpartyPayment

ZERO = Decimal("0")


def bank_balance_at(day: dt.date) -> Decimal:
    """Деньги на счетах на конец дня: нынешний остаток минус движение по
    выписке после этого дня. Архивные (закрытые) счета тоже считаем — на
    прошлую дату деньги ещё могли лежать там."""
    total = sum((a.balance for a in database.db_session.query(BankAccount) if a.balance is not None), ZERO)
    for direction, amount in database.db_session.query(BankStatementLine.direction, BankStatementLine.amount).filter(
            BankStatementLine.operation_date > day):
        total += amount if direction == "debit" else -amount
    return total


def _cash_paid(year: int) -> Decimal:
    """Заплачено контрагентам наличными за год: не со счёта, не зачётом
    (app/offsets.py) и не подарком (app/gifts.py) — там денег не было."""
    payments = database.db_session.query(CounterpartyPayment).filter(
        CounterpartyPayment.date >= dt.date(year, 1, 1), CounterpartyPayment.date <= dt.date(year, 12, 31),
        CounterpartyPayment.bank_account_id.is_(None), CounterpartyPayment.bank_statement_line_id.is_(None))
    return sum((p.amount for p in payments if not p.offset_payments and p.comment != GIFT_SETTLEMENT_COMMENT), ZERO)


def _directions(year: int, income: dict, spending: dict) -> list[dict]:
    """Собрано и потрачено по трём направлениям: взносы на нужды
    кооператива (по видам), земельный налог, электроэнергия (с оценкой, на
    что ушла: гаражи, сами счётчики, наружное освещение, потери)."""
    from .year_report import _electricity_breakdown, is_land_tax_section

    supplier_id = get_electricity_settings().supplier_id
    rows = {key: {"key": key, "received": ZERO, "spent": ZERO, "kinds": [], "uses": []}
            for key in ("needs", "land_tax", "electricity")}
    for r in income["rows"]:
        key = r["code"] if r["code"] in ("land_tax", "electricity") else "needs"
        rows[key]["received"] += r["received"]
        if key == "needs" and r["received"]:
            rows[key]["kinds"].append({"name": r["name"], "amount": r["received"]})
    for group in spending["groups"]:
        for e in group["expenses"]:
            if (supplier_id is not None and e.counterparty_id == supplier_id) or \
                    group["name"].lower().startswith("электроэнерг"):
                key = "electricity"
            else:
                key = "land_tax" if is_land_tax_section(group["name"]) else "needs"
            rows[key]["spent"] += e.amount
    power = _electricity_breakdown(year)
    if power is not None and power["total"] == rows["electricity"]["spent"]:
        rows["electricity"]["uses"] = [{"key": key, "amount": power[key]}
                                       for key in ("rest", "meters", "lighting", "losses") if power[key]]
    for row in rows.values():
        row["diff"] = row["received"] - row["spent"]
    return [row for row in rows.values() if row["received"] or row["spent"]]


def previous_money(year: int) -> dict | None:
    """Раздел из отчёта за прошлый год: утверждённый — из снимка."""
    from .annual_reports import thaw_snapshot
    from .year_report import _income, _spending

    report = database.db_session.query(AnnualReport).filter_by(year=year - 1).first()
    if report is None:
        return None
    if report.status == AnnualReport.STATUS_APPROVED and report.snapshot:
        frozen = thaw_snapshot(report.snapshot).get("money")
        if frozen is not None:
            return frozen
    return money_data(report, _income(year - 1), _spending(year - 1))


def money_data(report: AnnualReport, income: dict, spending: dict) -> dict:
    year = report.year
    day = min(dt.date.today(), dt.date(year, 12, 31))
    previous = previous_money(year)
    carried = previous["closing"] if previous is not None else None
    opening = report.opening_balance if report.opening_balance is not None else carried
    received, spent = income["total"]["received"], spending["total"]
    data = {"date": day, "opening": opening, "carried": carried, "received": received, "spent": spent,
            "result": received - spent, "directions": _directions(year, income, spending), "closing": None}
    # Наличные копятся от отчёта к отчёту: в первом — только движение года.
    cash = (previous["cash"] if previous is not None else ZERO) + income["cash_received"] - _cash_paid(year)
    advances = debts = ZERO
    for counterparty in database.db_session.query(Counterparty):
        balance = counterparty_balance(counterparty, day)
        if balance > 0:
            advances += balance
        else:
            debts -= balance
    data.update(bank=bank_balance_at(day), cash=cash, advances=advances, debts=debts)
    if opening is not None:
        data["closing"] = opening + received - spent
        data["other"] = data["closing"] - (data["bank"] + cash + advances - debts)
    return data
