"""Комплект документов ТНС энерго из почты правления.

Раз в месяц ТНС энерго (urlic@yar.tns-e.ru и т. п. — домен tns-e.ru)
присылает письмо «Комплект документов от ПАО "ТНС энерго Ярославль" за
октябрь 2026г.» с одним PDF: счёт «Окончательный расчет за октябрь»,
УПД, авансовые счета на следующий период, акт сверки, ведомость
электропотребления (показания общего счётчика) и акт съёма показаний.

Из PDF берутся номер и дата счёта, сумма с НДС, кВт·ч и тариф, номер УПД
и показания из ведомости. Дальше — как при ручном вводе на странице
«Электроэнергия» (app/power.py):
- показание общего счётчика за месяц (конечное по ведомости, потери —
  кВт·ч счёта минус расход по счётчику), если его ещё нет;
- расход перед поставщиком на сумму счёта (начисление);
- PDF прикладывается к расходу и показанию документом «УПД» с номером
  счёта — по нему выписка («По счету №76250303289/390831 от 31.10.26»)
  сама гасит этот расход (accounting.expense_refs).

Если показание или расход за месяц уже внесены вручную, PDF только
прикладывается; расхождения с суммой счёта, начальными показаниями или
тарифом попадают в лог — исправляет правление. Авансовые счета на
следующий период не заводятся: кооператив платит по окончательному.

Повтор не дублирует: признак — документ контрагента с датой конца
расчётного месяца и номером (так же выглядят комплекты, загруженные раньше
вручную).
"""
import datetime as dt
import re
from dataclasses import dataclass
from decimal import Decimal

from . import audit
from . import database
from .models import (
    Counterparty, Document, DocumentType, ElectricityTariffKind, Expense, ExpenseKind, MasterMeterReading,
)

_MONTHS = ("январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август", "сентябрь", "октябрь",
           "ноябрь", "декабрь")
_MONTH_RE = "|".join(_MONTHS)
_MONTHS_GEN = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября",
               "ноября", "декабря")
_MONTH_GEN_RE = "|".join(_MONTHS_GEN)
# Домен отправителя и слова темы — в правилах (app/mail_rules.py); месяц
# комплекта — «за октябрь 2026» в теме.
_SUBJECT_PERIOD_RE = re.compile(rf"\bза\s+({_MONTH_RE})\s+(\d{{4}})", re.IGNORECASE)
_NUM = r"\d[\d\s ]*(?:,\d+)?"


def _dec(text: str) -> Decimal:
    return Decimal(re.sub(r"[\s ]", "", text).replace(",", "."))


def _month_end(year: int, month: int) -> dt.date:
    return (dt.date(year + month // 12, month % 12 + 1, 1)) - dt.timedelta(days=1)


def subject_period(subject: str) -> tuple[int, int] | None:
    """(год, месяц) из темы письма; None — месяца в теме нет."""
    match = _SUBJECT_PERIOD_RE.search(subject or "")
    if not match:
        return None
    return int(match.group(2)), _MONTHS.index(match.group(1).lower()) + 1


@dataclass
class TnsMeter:
    """Строка ведомости электропотребления — один прибор учёта."""
    serial: str
    start: Decimal
    end: Decimal
    consumption: Decimal  # разность показаний × расчётный коэффициент


@dataclass
class TnsBill:
    number: str  # «76250303289/390831» — так он указан в назначении платежа
    date: dt.date
    year: int
    month: int
    amount: Decimal  # с НДС
    due_date: dt.date | None = None  # «Срок оплаты до 16 ноября 2026 г.»
    kwh: Decimal | None = None
    rate: Decimal | None = None
    upd_number: str | None = None
    seller_name: str | None = None
    seller_inn: str | None = None
    buyer_inn: str | None = None
    meters: tuple[TnsMeter, ...] = ()

    @property
    def meter(self) -> TnsMeter | None:
        """Единственный прибор учёта — общий счётчик; при нескольких
        показание не вносится (не знаем, какой из них общий)."""
        return self.meters[0] if len(self.meters) == 1 else None

    @property
    def line_loss(self) -> Decimal | None:
        """Потери в линии: начисленные кВт·ч сверх расхода по счётчику."""
        if self.meter is None or self.kwh is None:
            return None
        return max(self.kwh - self.meter.consumption, Decimal(0))

    def period(self) -> str:
        return f"{self.month}.{self.year}"


def _parse_meters(text: str) -> tuple[TnsMeter, ...]:
    """Строки ведомости: «760700004444  42941111  31  30  38893  39550  КП
    657  1  657 …» — код точки (12 цифр), заводской номер, …, начальные и
    конечные показания, тип показаний (буквы), разность, коэффициент,
    основной расход."""
    page = next((p for p in text.split("\f") if "Ведомость электропотребления" in p), "")
    meters = []
    num = r"\d+(?:,\d+)?"  # колонки ведомости разделены пробелами — тысячи без пробелов
    row = re.compile(rf"^\s*\d{{12}}\s+(\d+)\s.*?\s({num})\s+({num})\s+[А-ЯA-Z]{{1,4}}\s+({num})\s+({num})\s+({num})")
    for line in page.splitlines():
        match = row.match(line.replace(" ", " "))
        if match:
            serial, start, end, _diff, _coef, consumption = match.groups()
            meters.append(TnsMeter(serial=serial, start=_dec(start), end=_dec(end), consumption=_dec(consumption)))
    return tuple(meters)


def parse_tns_bill(text: str) -> TnsBill | None:
    """Комплект ТНС из текста PDF (pdftotext -layout); None — нет счёта
    «Окончательный расчет» или суммы."""
    page = next((p for p in text.split("\f") if re.search(r"Окончательный\s+расч[её]т", p)), None)
    if page is None:
        return None
    header = re.search(r"СЧ[ЕЁ]Т\s*№\s*(\S+)\s+от\s+(\d{2})\.(\d{2})\.(\d{4})", page, re.IGNORECASE)
    period = re.search(rf"Окончательный\s+расч[её]т\s+за\s+({_MONTH_RE})\s+(\d{{4}})", page, re.IGNORECASE)
    amount = re.search(rf"Всего с НДС:\s*({_NUM})", page)
    due = re.search(rf"Срок оплаты до\s+(\d{{1,2}})\s+({_MONTH_GEN_RE})\s+(\d{{4}})", page, re.IGNORECASE)
    if not header or not period or not amount:
        return None
    # Строка позиции: «1  Электроэнергия по НН …  672,131  6,3  3 470,84 …».
    item = re.search(rf"^\s*1\s+Электроэнерги\S*.*?\s{{2,}}(\d+,\d+)\s{{2,}}(\d+(?:,\d+)?)\s{{2,}}", page,
                     re.MULTILINE)
    seller = re.search(r"Продавец\s{2,}(.+?)\s*$", page, re.MULTILINE)
    seller_inn = re.search(r"ИНН\s*/\s*КПП продавца\s+(\d{10,12})", page)
    buyer_inn = re.search(r"ИНН\s*/\s*КПП покупателя\s+(\d{10,12})", page)
    upd = re.search(r"Сч[её]т-фактура\s*№\s*(\S+)\s+от", text)
    return TnsBill(
        number=header.group(1).rstrip(","),
        date=dt.date(int(header.group(4)), int(header.group(3)), int(header.group(2))),
        year=int(period.group(2)),
        month=_MONTHS.index(period.group(1).lower()) + 1,
        amount=_dec(amount.group(1)),
        due_date=(dt.date(int(due.group(3)), _MONTHS_GEN.index(due.group(2).lower()) + 1, int(due.group(1)))
                  if due else None),
        kwh=_dec(item.group(1)) if item else None,
        rate=_dec(item.group(2)) if item else None,
        upd_number=upd.group(1) if upd else None,
        seller_name=seller.group(1).strip() if seller else None,
        seller_inn=seller_inn.group(1) if seller_inn else None,
        buyer_inn=buyer_inn.group(1) if buyer_inn else None,
        meters=_parse_meters(text),
    )


def tns_counterparty(inn: str | None, name: str | None = None) -> Counterparty | None:
    """Контрагент по ИНН из счёта; если у нас ИНН не заполнен — поставщик
    электроэнергии из настроек, когда это ТНС. Не нашёлся и задано имя —
    заводится новый."""
    query = database.db_session.query(Counterparty)
    if inn:
        found = query.filter(Counterparty.inn == inn).first()
        if found is not None:
            return found
    from .accounting import get_electricity_settings
    supplier = get_electricity_settings().supplier
    if supplier is not None and not supplier.inn and "тнс" in (supplier.name or "").lower():
        return supplier
    if name is None:
        return None
    cp = Counterparty(name=name[:255], inn=inn, category="электрика", prepaid=False)
    database.db_session.add(cp)
    database.db_session.flush()
    audit.record("counterparty.create", f"Добавлен контрагент: {cp.name} (по счёту из почты)",
                 entity_type="counterparty", entity_id=cp.id)
    return cp


def has_period_document(counterparty: Counterparty | None, year: int, month: int) -> bool:
    """Комплект за месяц уже есть: документ контрагента с номером и датой
    конца месяца (счёт и УПД ТНС датированы последним днём периода)."""
    if counterparty is None:
        return False
    return (database.db_session.query(Document.id)
            .filter(Document.counterparty_id == counterparty.id, Document.date == _month_end(year, month),
                    Document.number.isnot(None))
            .first()) is not None


def _bill_expense(counterparty: Counterparty, bill: TnsBill) -> Expense | None:
    """Расход по этому счёту, заведённый раньше письма — по выписке
    («Завести»: номер счёта в описании или в назначении платежа)."""
    for expense in counterparty.expenses:
        payment = expense.booked_payment
        if bill.number in (expense.description or "") or (payment is not None and bill.number in (payment.comment or "")):
            return expense
    return None


def _create_reading(bill: TnsBill, notes: list[str]) -> MasterMeterReading | None:
    """Показание общего счётчика за месяц по ведомости, как на странице
    «Электроэнергия»; None — нечего или не по чему вносить."""
    from .accounting import current_tariff
    from .power import _readings_with_amounts
    meter = bill.meter
    if meter is None:
        notes.append("показания не внесены — в ведомости не один прибор учёта" if bill.meters
                     else "показания не внесены — ведомость не прочитана")
        return None
    tariff = current_tariff(ElectricityTariffKind.SUPPLIER, dt.date(bill.year, bill.month, 1))
    if tariff is None:
        notes.append("показания не внесены — нет тарифа поставщика на этот месяц")
        return None
    previous = (database.db_session.query(MasterMeterReading)
                .filter((MasterMeterReading.year * 12 + MasterMeterReading.month) < bill.year * 12 + bill.month)
                .order_by(MasterMeterReading.year.desc(), MasterMeterReading.month.desc())
                .first())
    if previous is not None and previous.reading != meter.start:
        notes.append(f"начальные показания в ведомости {meter.start:f}, на сайте предыдущие {previous.reading:f}")
    if bill.rate is not None and tariff.rate != bill.rate:
        notes.append(f"тариф в счёте {bill.rate:f}, на сайте {tariff.rate.normalize():f} — проверьте тарифы")
    reading = MasterMeterReading(
        year=bill.year, month=bill.month, reading_date=dt.date(bill.year, bill.month, 1), reading=meter.end,
        line_loss=bill.line_loss, tariff_id=tariff.id, comment="По ведомости ТНС из почты",
    )
    database.db_session.add(reading)
    database.db_session.flush()
    readings = (database.db_session.query(MasterMeterReading)
                .order_by(MasterMeterReading.year.desc(), MasterMeterReading.month.desc()).all())
    reading.amount = {r.id: a for r, a, _d in _readings_with_amounts(readings)}.get(reading.id)
    return reading


def import_tns_bill(bill: TnsBill, pdf: bytes, save_pdf) -> str | None:
    """Заводит расход (и показание) по комплекту или прикладывает PDF к уже
    внесённым. Возвращает строку для лога; None — уже был. Без commit."""
    from .accounting import get_electricity_settings, reallocate_counterparty_expenses
    from .models import Cooperative
    label = f"ТНС за {bill.period()}"
    coop = database.db_session.query(Cooperative).first()
    if coop is not None and coop.inn and bill.buyer_inn and bill.buyer_inn != coop.inn:
        return f"{label}: покупатель ИНН {bill.buyer_inn} — не наш, пропущен"
    counterparty = tns_counterparty(bill.seller_inn, bill.seller_name or "ТНС энерго")
    if has_period_document(counterparty, bill.year, bill.month):
        return None
    numbers = {bill.number, bill.upd_number} - {None}
    if (database.db_session.query(Document.id)
            .filter(Document.counterparty_id == counterparty.id, Document.number.in_(numbers)).first()):
        return None

    notes: list[str] = []
    is_supplier = get_electricity_settings().supplier_id == counterparty.id
    reading = None
    if is_supplier:
        reading = (database.db_session.query(MasterMeterReading)
                   .filter_by(year=bill.year, month=bill.month).first())
    expense = _bill_expense(counterparty, bill) or (reading.expense if reading is not None else None)
    created_reading = False
    if is_supplier and reading is None:
        reading = _create_reading(bill, notes)
        created_reading = reading is not None
    created = expense is None
    if created:
        expense = Expense(
            counterparty_id=counterparty.id, date=dt.date(bill.year, bill.month, 1), amount=bill.amount,
            category="Электроэнергия", kind=ExpenseKind.CHARGE, due_date=bill.due_date,
            description=f"Электроэнергия за {bill.period()} (общий счётчик)",
        )
        database.db_session.add(expense)
        database.db_session.flush()
    else:
        expense.due_date = expense.due_date or bill.due_date
    if not created and expense.amount != bill.amount:
        notes.append(f"в счёте {bill.amount} ₽, в расходе {expense.amount} ₽")
    if reading is not None:
        if reading.expense_id is None:
            reading.expense_id = expense.id
        if reading.amount is not None and reading.amount != bill.amount:
            notes.append(f"по показаниям и тарифу на сайте {reading.amount} ₽, в счёте {bill.amount} ₽")

    title = f"Комплект документов за {bill.period()}: счёт № {bill.number}"
    if bill.upd_number:
        title += f", УПД № {bill.upd_number}"
    doc = Document(
        doc_type=DocumentType.UTD, number=bill.number, date=bill.date, title=title[:255], file_path=save_pdf(pdf),
        file_name=f"tns-{bill.year}-{bill.month:02d}.pdf", counterparty_id=counterparty.id, expense_id=expense.id,
        is_internal=True,
    )
    database.db_session.add(doc)
    database.db_session.flush()
    if reading is not None and reading.document_id is None:
        reading.document_id = doc.id

    if created_reading and not created:
        notes.insert(0, "внесены показания")
    tail = f" ({'; '.join(notes)})" if notes else ""
    if created:
        reallocate_counterparty_expenses(counterparty)
        what = "заведены показания и расход" if created_reading else "заведён расход"
        audit.record(
            "expense.create", entity_type="counterparty", entity_id=counterparty.id,
            summary=f"Электроэнергия за {bill.period()}: счёт ТНС № {bill.number} "
                    f"{audit.format_amount(bill.amount)} — {what} из письма",
        )
        return f"{label}: счёт {bill.number} на {bill.amount} ₽ — {what}{tail}"
    return f"{label}: комплект приложен к расходу #{expense.id}{tail}"
