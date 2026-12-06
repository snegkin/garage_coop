"""
Автоматическое начисление пени по просроченным взносам членов кооператива.

Формула (аналог ст. 155 ЖК РФ): сумма непогашенного остатка конкретного
начисления × ключевая ставка ЦБ РФ (действующая на этот день) × 1/300 —
для первых 30 дней просрочки, 1/150 — начиная с 31-го дня × 1 день,
просуммированная по всем дням просрочки.

Срок оплаты — единая по уставу дата в году (Cooperative.dues_due_day/month,
см. cooperative.edit). Ключевая ставка ЦБ РФ хранится в таблице key_rate
(история, см. models.KeyRate) — подгружается с cbr.ru (официальный SOAP-сервис
DailyInfoWebServ, метод KeyRate) либо вносится вручную, если сайт недоступен.

Расчёт идёт по каждому обычному (не пенному) начислению члена кооператива
отдельно, с учётом реальных дат частичных платежей (FIFO-разнесение —
см. accounting.reallocate_member_charges) — непогашенный остаток на каждый
день просрочки считается точно, а не по балансу счёта в целом. Повторные
запуски идемпотентны: каждое начисление помнит дату, по которую пеня уже
посчитана (Charge.penalty_calculated_through), и досчитывает только новые дни.
"""
import bisect
import datetime as dt
from decimal import Decimal, InvalidOperation
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

from flask import Blueprint, abort, render_template, request, redirect, url_for, flash

from . import database
from . import progress as progress_ui
from . import audit
from .i18n import translate as _, parse_decimal
from .auth import roles_required
from .models import Charge, Cooperative, FeeType, KeyRate, MemberAccount, Payment, PenaltyAmnesty, RoleEnum
from .permissions import is_privileged
from .accounting import charge_due_date, dues_due_date, penalty_sibling_account, reallocate_member_charges

bp = Blueprint("penalty", __name__, url_prefix="/finance/penalty")

CBR_URL = "https://www.cbr.ru/DailyInfoWebServ/DailyInfo.asmx"
CBR_SOAP_ACTION = "http://web.cbr.ru/KeyRate"


# ---------------------------------------------------------------------------
# Загрузка истории ключевой ставки с cbr.ru
# ---------------------------------------------------------------------------

def _local_tag(tag: str) -> str:
    """Имя тега без namespace-префикса ('{ns}Rate' -> 'Rate')."""
    return tag.rsplit("}", 1)[-1]


def _cbr_soap_envelope(from_date: dt.date, to_date: dt.date) -> bytes:
    body = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<soap:Envelope xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
        'xmlns:xsd="http://www.w3.org/2001/XMLSchema" '
        'xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">'
        "<soap:Body>"
        '<KeyRate xmlns="http://web.cbr.ru/">'
        f"<fromDate>{from_date.isoformat()}T00:00:00</fromDate>"
        f"<ToDate>{to_date.isoformat()}T00:00:00</ToDate>"
        "</KeyRate>"
        "</soap:Body>"
        "</soap:Envelope>"
    )
    return body.encode("utf-8")


def fetch_key_rates_from_cbr(from_date: dt.date, to_date: dt.date, timeout: int = 15) -> list[tuple[dt.date, Decimal]]:
    """
    Запрашивает историю ключевой ставки ЦБ РФ за период через официальный
    SOAP-сервис (см. https://www.cbr.ru/DailyInfoWebServ/DailyInfo.asmx?op=KeyRate).
    Возвращает [(дата_действия, ставка_%)], отсортировано по дате.
    Кидает исключение при сетевой ошибке или неожиданном формате ответа —
    вызывающий код (penalty.fetch_key_rate) обязан её поймать и показать
    пользователю понятное сообщение вместо падения с 500-й ошибкой.

    Ответ ASMX сериализует DataSet как настоящие вложенные XML-элементы
    (diffgram) прямо внутри <KeyRateResult> — не как экранированную строку —
    поэтому просто ищем по всему дереву ответа элементы-строки, у которых
    среди дочерних есть <DT> и <Rate> (без привязки к namespace-префиксам,
    т.к. схема не документирована формально и могла бы отличаться).
    """
    req = urllib.request.Request(
        CBR_URL,
        data=_cbr_soap_envelope(from_date, to_date),
        headers={
            "Content-Type": "text/xml; charset=utf-8",
            "SOAPAction": f'"{CBR_SOAP_ACTION}"',
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()

    root = ET.fromstring(raw)
    rows: list[tuple[dt.date, Decimal]] = []
    for el in root.iter():
        children = {_local_tag(c.tag): (c.text or "").strip() for c in el}
        if children.get("DT") and children.get("Rate"):
            try:
                rate_date = dt.date.fromisoformat(children["DT"][:10])
                rate_value = Decimal(children["Rate"].replace(",", "."))
            except (ValueError, InvalidOperation):
                continue
            rows.append((rate_date, rate_value))

    if not rows:
        raise ValueError("Не удалось найти данные в ответе ЦБ РФ.")

    rows.sort(key=lambda r: r[0])
    return _compress_to_change_points(rows)


def _compress_to_change_points(rows: list[tuple[dt.date, Decimal]]) -> list[tuple[dt.date, Decimal]]:
    """
    cbr.ru отдаёт по записи на каждый календарный день, даже если ставка не
    менялась — а для расчёта пени (см. key_rate_on/compute_charge_penalty)
    важны только даты фактических изменений, промежуточные повторы значения
    не нужны и только раздувают таблицу. `rows` должен быть отсортирован по
    дате — оставляет только первую дату каждого нового значения.
    """
    compressed: list[tuple[dt.date, Decimal]] = []
    last_value: Decimal | None = None
    for eff_date, rate in rows:
        if last_value is None or rate != last_value:
            compressed.append((eff_date, rate))
            last_value = rate
    return compressed


def save_key_rates(rows: list[tuple[dt.date, Decimal]]) -> int:
    """
    Сохраняет загруженные с ЦБ ставки в базу — обновляет существующие записи
    (кроме внесённых вручную, is_manual=True — они в приоритете) и добавляет
    новые. `rows` уже сжат до точек изменения (см. _compress_to_change_points).
    Возвращает количество затронутых записей. Не коммитит сама.
    """
    existing = {r.effective_date: r for r in database.db_session.query(KeyRate).all()}
    touched = 0
    for eff_date, rate in rows:
        row = existing.get(eff_date)
        if row is None:
            database.db_session.add(KeyRate(effective_date=eff_date, rate_percent=rate, is_manual=False))
            touched += 1
        elif not row.is_manual and row.rate_percent != rate:
            row.rate_percent = rate
            touched += 1
    return touched


def compact_key_rates() -> int:
    """
    Проход по уже сохранённой истории ставки — убирает записи, которые не
    меняют действующее значение по сравнению с предыдущей (сохранённой)
    записью. Нужен по двум причинам: (1) старые данные, загруженные до
    появления сжатия на входе (_compress_to_change_points), могли остаться
    «по записи на день»; (2) даже со сжатием на входе возможен шов на
    границе двух отдельных загрузок — первая дата новой загрузки может
    совпасть по значению с последней датой предыдущей. Ручные записи
    (is_manual=True) никогда не удаляются, даже если совпадают по значению
    с соседней — это явное решение правления. Возвращает количество
    удалённых записей. Не коммитит сама.
    """
    rows = database.db_session.query(KeyRate).order_by(KeyRate.effective_date, KeyRate.id).all()
    removed = 0
    last_value: Decimal | None = None
    for row in rows:
        if row.is_manual:
            last_value = row.rate_percent
            continue
        if last_value is not None and row.rate_percent == last_value:
            database.db_session.delete(row)
            removed += 1
        else:
            last_value = row.rate_percent
    return removed


# ---------------------------------------------------------------------------
# Расчёт пени
# ---------------------------------------------------------------------------

def _rate_on(dates: list[dt.date], rates: list[Decimal], as_of: dt.date) -> Decimal | None:
    """dates отсортирован по возрастанию — находим последнюю ставку не позже as_of."""
    idx = bisect.bisect_right(dates, as_of) - 1
    return rates[idx] if idx >= 0 else None


AmnestyPeriods = list[tuple[dt.date, dt.date]]


def load_amnesty_periods(coop: Cooperative | None) -> AmnestyPeriods:
    """
    Периоды амнистии пени (см. models.PenaltyAmnesty) как [(начало, конец)]:
    начало — крайний срок оплаты взносов года амнистии (сам этот день ещё
    не просрочка, амнистия действует со следующего), конец — end_date
    включительно. Отсортировано по началу. Пусто, если срок оплаты не
    настроен — тогда и начала амнистии не определить.
    """
    periods = []
    for amnesty in database.db_session.query(PenaltyAmnesty).all():
        start = dues_due_date(coop, amnesty.year)
        if start is not None and amnesty.end_date > start:
            periods.append((start, amnesty.end_date))
    periods.sort()
    return periods


def _iter_penalty_days(
    charge: Charge, due: dt.date, start: dt.date, target_date: dt.date,
    key_dates: list[dt.date], key_rates: list[Decimal], amnesties: AmnestyPeriods,
):
    """
    Общий посуточный проход для compute_charge_penalty и
    compute_charge_penalty_breakdown — по дням start..target_date, по
    которым пеня реально набегает: (день, непогашенный остаток, ставка ЦБ,
    знаменатель, пеня за день). Пропускает дни без долга, без ставки и
    попавшие в амнистию. Знаменатель (300 первые 30 дней, 150 дальше)
    отсчитывается от срока оплаты, а если после него была амнистия — от
    конца последней такой амнистии (просрочка после неё «начинается заново»).
    """
    allocations = sorted(
        ((a.payment.date, a.amount) for a in charge.allocations), key=lambda x: x[0]
    )
    one_day = dt.timedelta(days=1)
    d = start
    while d <= target_date:
        if not any(a_start < d <= a_end for a_start, a_end in amnesties):
            paid = sum((amt for pdate, amt in allocations if pdate <= d), Decimal("0"))
            unpaid = charge.amount - paid
            if unpaid > 0:
                rate = _rate_on(key_dates, key_rates, d)
                if rate is not None:
                    anchor = max([due] + [a_end for _, a_end in amnesties if due < a_end < d])
                    divisor = Decimal(300) if (d - anchor).days <= 30 else Decimal(150)
                    yield d, unpaid, rate, divisor, unpaid * (rate / Decimal("100")) / divisor
        d += one_day


def compute_charge_penalty(
    charge: Charge, coop: Cooperative, target_date: dt.date,
    key_dates: list[dt.date], key_rates: list[Decimal],
    amnesties: AmnestyPeriods | None = None,
) -> tuple[Decimal, dt.date | None]:
    """
    Считает пеню по одному начислению за новые дни просрочки (с прошлого
    расчёта, если он был, иначе с первого дня после срока оплаты) по
    target_date включительно. Возвращает (сумма, дата_по_которую_учтено) —
    вторая координата None, если срок оплаты не настроен или считать нечего
    (начисление ещё не просрочено / уже полностью учтено ранее).
    amnesties — см. load_amnesty_periods (None — загрузить из БД).
    """
    due = charge_due_date(coop, charge)
    if due is None:
        return Decimal("0"), None
    if amnesties is None:
        amnesties = load_amnesty_periods(coop)

    start = due + dt.timedelta(days=1)
    if charge.penalty_calculated_through is not None and charge.penalty_calculated_through >= start:
        start = charge.penalty_calculated_through + dt.timedelta(days=1)
    if start > target_date:
        return Decimal("0"), None

    total = sum(
        (day[4] for day in _iter_penalty_days(charge, due, start, target_date, key_dates, key_rates, amnesties)),
        Decimal("0"),
    )
    return total.quantize(Decimal("0.01")), target_date


def compute_charge_penalty_breakdown(
    charge: Charge, coop: Cooperative, target_date: dt.date,
    key_dates: list[dt.date], key_rates: list[Decimal],
    amnesties: AmnestyPeriods | None = None,
) -> list[dict]:
    """
    Тот же день-за-днём проход, что и compute_charge_penalty, но вместо
    одной суммы возвращает построчную раскладку по периодам — для
    официального расчёта пени, который истец (кооператив) прикладывает к
    исковому заявлению (см. app/templates/persons/penalty_calculation.html):
    период (с — по), число дней, непогашенный остаток, ставка ЦБ РФ,
    знаменатель (300 или 150), сумма пени за период. Дни с одинаковым
    (остаток, ставка, знаменатель) схлопываются в одну строку; смена
    любого из них (частичный платёж изменил остаток, ставка ЦБ изменилась,
    наступил 31-й день просрочки) начинает новую строку. Дни амнистии в
    раскладку не попадают вовсе — строки до и после неё всегда отдельные
    (разрыв по датам).

    В отличие от compute_charge_penalty — считает ВСЕГДА с самого первого
    дня просрочки по target_date включительно, не учитывает
    penalty_calculated_through (это поле — только для идемпотентности
    бухгалтерских проводок accrue_penalties, для судебного расчёта нужна
    вся история целиком, а не только «новые» дни с последнего запуска
    начисления). Не пишет ничего в БД.
    """
    due = charge_due_date(coop, charge)
    if due is None:
        return []
    if amnesties is None:
        amnesties = load_amnesty_periods(coop)
    start = due + dt.timedelta(days=1)
    if start > target_date:
        return []

    periods: list[dict] = []
    current: dict | None = None
    one_day = dt.timedelta(days=1)
    for d, unpaid, rate, divisor, day_amount in _iter_penalty_days(
        charge, due, start, target_date, key_dates, key_rates, amnesties,
    ):
        if (current is not None and current["end"] + one_day == d and current["unpaid"] == unpaid
                and current["rate"] == rate and current["divisor"] == divisor):
            current["end"] = d
            current["days"] += 1
            current["amount"] += day_amount
        else:
            if current is not None:
                periods.append(current)
            current = {
                "start": d, "end": d, "days": 1,
                "unpaid": unpaid, "rate": rate, "divisor": divisor, "amount": day_amount,
            }
    if current is not None:
        periods.append(current)

    # Строки округляются по отдельности, итог — как у compute_charge_penalty
    # (округлена сумма по дням): копейку расхождения отдаём последней строке,
    # чтобы строки расчёта сходились с начисленной пеней.
    if periods:
        total = sum((p["amount"] for p in periods), Decimal("0")).quantize(Decimal("0.01"))
        for p in periods:
            p["amount"] = p["amount"].quantize(Decimal("0.01"))
        periods[-1]["amount"] += total - sum((p["amount"] for p in periods), Decimal("0"))
    return periods


def accrued_penalty_entries(person) -> list[dict]:
    """
    Расчёт уже НАЧИСЛЕННОЙ пени человека — по каждому его обычному
    начислению, по которому cron считал пеню, раскладка по периодам
    (compute_charge_penalty_breakdown) от начала просрочки по
    penalty_calculated_through, то есть ровно за те дни, за которые пеня
    проведена бухгалтерией, а не «по сегодня», как судебный расчёт
    persons.penalty_calculation. Для уведомления о задолженности: когда
    основной долг погашен и остались одни пени, это единственное место,
    где видно, откуда сумма. Итог может отличаться от начисленного на
    копейки (каждый запуск cron округляет свою часть отдельно).
    [{charge, account, periods, subtotal}], отсортировано по виду взноса и году.
    """
    coop = database.db_session.query(Cooperative).first()
    charges = (
        database.db_session.query(Charge)
        .join(MemberAccount, Charge.account_id == MemberAccount.id)
        .join(FeeType, MemberAccount.fee_type_id == FeeType.id)
        .filter(FeeType.is_penalty.is_(False), MemberAccount.person_id == person.id,
                Charge.penalty_calculated_through.isnot(None))
        .all()
    )
    if coop is None or not charges:
        return []
    key_rows = database.db_session.query(KeyRate).order_by(KeyRate.effective_date).all()
    key_dates = [r.effective_date for r in key_rows]
    key_rates = [r.rate_percent for r in key_rows]
    amnesties = load_amnesty_periods(coop)
    entries = []
    for charge in charges:
        periods = compute_charge_penalty_breakdown(
            charge, coop, charge.penalty_calculated_through, key_dates, key_rates, amnesties,
        )
        if periods:
            entries.append({
                "charge": charge, "account": charge.account, "periods": periods,
                "subtotal": sum((p["amount"] for p in periods), Decimal("0")),
            })
    entries.sort(key=lambda e: (e["account"].fee_type.name, e["charge"].year))
    return entries


def accrue_penalties(target_date: dt.date | None = None) -> dict:
    """
    Начисляет пеню по всем просроченным начислениям членов кооператива
    (обычные — не пенные — начисления на MemberAccount). Идемпотентна:
    повторный запуск на ту же (или более раннюю) дату не создаёт дублей —
    досчитывает только новые дни с прошлого запуска. Коммитит сама.

    Вызывается ТОЛЬКО скриптом scripts/accrue_penalty.py по cron (раз в
    месяц, см. docs/deployment.md) — раньше запускалась ещё и тихо на каждом
    открытии дашборда/страницы «Пеня», но от этого отказались: начисления
    происходили неочевидно для правления (просто открыл страницу — и уже
    что-то начислилось) и раздували историю начислений построчно почти на
    каждый день, если в систему заходили часто. Раз в месяц — то же самое
    итоговое начисление (день-в-день, ставка та же), но одной строкой на
    начисление за период, а не десятками.

    Возвращает словарь с результатами или {"error": "no_due_date" / "no_key_rate"}.
    """
    target_date = target_date or dt.date.today()
    coop = database.db_session.query(Cooperative).first()
    if coop is None or dues_due_date(coop, target_date.year) is None:
        return {"error": "no_due_date"}

    key_rows = database.db_session.query(KeyRate).order_by(KeyRate.effective_date).all()
    if not key_rows:
        return {"error": "no_key_rate"}
    key_dates = [r.effective_date for r in key_rows]
    key_rates = [r.rate_percent for r in key_rows]
    amnesties = load_amnesty_periods(coop)

    charges = (
        database.db_session.query(Charge)
        .join(MemberAccount, Charge.account_id == MemberAccount.id)
        .join(FeeType, MemberAccount.fee_type_id == FeeType.id)
        .filter(FeeType.is_penalty.is_(False))
        .all()
    )

    charged_rows = []          # (person_name, sibling_account_number, charge_year, amount)
    skipped_rows = []          # (person_name, account_number, charge_year) — нет счёта пени
    total = Decimal("0")
    siblings_to_reallocate: dict[int, MemberAccount] = {}

    for charge in charges:
        account = charge.account
        amount, through = compute_charge_penalty(charge, coop, target_date, key_dates, key_rates, amnesties)
        if through is None:
            continue
        charge.penalty_calculated_through = through
        if amount <= 0:
            continue
        sibling = penalty_sibling_account(account)
        if sibling is None:
            skipped_rows.append((account.person.full_name, account.account_number, charge.year))
            continue
        database.db_session.add(Charge(
            account_id=sibling.id,
            year=target_date.year,
            amount=amount,
            penalty_for_charge_id=charge.id,
            comment=f"Пеня по начислению №{charge.id} за {charge.year} г., по {through.isoformat()}",
        ))
        charged_rows.append((account.person.full_name, sibling.account_number, charge.year, amount))
        total += amount
        siblings_to_reallocate[sibling.id] = sibling

    database.db_session.flush()
    for sibling in siblings_to_reallocate.values():
        reallocate_member_charges(sibling)
    database.db_session.commit()

    return {
        "target_date": target_date,
        "charged_rows": charged_rows,
        "skipped_rows": skipped_rows,
        "total": total,
    }


def reconcile_amnesty_write_offs(today: dt.date | None = None) -> dict:
    """
    Приводит списания пени по амнистии (Payment.amnesty_for_charge_id) в
    соответствие с текущим набором амнистий — вызывается после каждого
    добавления/изменения/удаления PenaltyAmnesty. По каждому обычному
    начислению, по которому уже начислялась пеня (penalty_calculated_through),
    сумма к списанию = пеня без амнистий минус пеня с амнистиями за тот же
    отрезок (due, penalty_calculated_through] — т.е. ровно то, что cron
    начислил за дни амнистии, плюс разница от «перезапуска» 1/300 после
    неё; не больше фактически начисленной по этому начислению пени (её
    могли удалить вручную). Если уже списанное отличается от нужного —
    прежние списания по этому начислению удаляются и заводится одно новое
    (поэтому удаление/сокращение амнистии возвращает пеню обратно).
    Идемпотентна. Не коммитит сама.

    Если пеня уже была оплачена, списание оставит на счёте пени переплату —
    это осознанно: по амнистии член кооператива эту пеню не должен.
    """
    today = today or dt.date.today()
    coop = database.db_session.query(Cooperative).first()
    amnesties = load_amnesty_periods(coop)
    key_rows = database.db_session.query(KeyRate).order_by(KeyRate.effective_date).all()
    key_dates = [r.effective_date for r in key_rows]
    key_rates = [r.rate_percent for r in key_rows]

    existing: dict[int, list[Payment]] = {}
    for payment in database.db_session.query(Payment).filter(Payment.amnesty_for_charge_id.isnot(None)):
        existing.setdefault(payment.amnesty_for_charge_id, []).append(payment)

    accrued: dict[int, Decimal] = {}
    for penalty_charge in database.db_session.query(Charge).filter(Charge.penalty_for_charge_id.isnot(None)):
        accrued[penalty_charge.penalty_for_charge_id] = accrued.get(penalty_charge.penalty_for_charge_id, Decimal("0")) + penalty_charge.amount

    charges = (
        database.db_session.query(Charge)
        .join(MemberAccount, Charge.account_id == MemberAccount.id)
        .join(FeeType, MemberAccount.fee_type_id == FeeType.id)
        .filter(FeeType.is_penalty.is_(False))
        .filter((Charge.penalty_calculated_through.isnot(None)) | (Charge.id.in_(list(existing))))
        .all()
    )

    written_off = Decimal("0")
    restored = Decimal("0")
    skipped_rows = []          # (person_name, account_number, charge_year) — нет счёта пени
    accounts_to_reallocate: dict[int, MemberAccount] = {}

    for charge in charges:
        due = charge_due_date(coop, charge)
        through = charge.penalty_calculated_through
        target = Decimal("0")
        if due is not None and through is not None and through > due and any(
            a_end > due and a_start < through for a_start, a_end in amnesties
        ):
            start = due + dt.timedelta(days=1)
            full = sum((day[4] for day in _iter_penalty_days(charge, due, start, through, key_dates, key_rates, [])), Decimal("0"))
            corrected = sum((day[4] for day in _iter_penalty_days(charge, due, start, through, key_dates, key_rates, amnesties)), Decimal("0"))
            target = full.quantize(Decimal("0.01")) - corrected.quantize(Decimal("0.01"))
            target = max(Decimal("0"), min(target, accrued.get(charge.id, Decimal("0"))))

        old_payments = existing.get(charge.id, [])
        old_sum = sum((p.amount for p in old_payments), Decimal("0"))
        if old_sum == target:
            continue

        sibling = penalty_sibling_account(charge.account)
        if target > 0 and sibling is None:
            skipped_rows.append((charge.account.person.full_name, charge.account.account_number, charge.year))
            continue
        for payment in old_payments:
            accounts_to_reallocate[payment.account.id] = payment.account
            database.db_session.delete(payment)
        if target > 0:
            database.db_session.add(Payment(
                account_id=sibling.id, date=today, amount=target, amnesty_for_charge_id=charge.id,
                comment=f"Списание пени за дни амнистии по начислению №{charge.id} за {charge.year} г.",
            ))
            accounts_to_reallocate[sibling.id] = sibling
        if target > old_sum:
            written_off += target - old_sum
        else:
            restored += old_sum - target

    database.db_session.flush()
    for account in accounts_to_reallocate.values():
        reallocate_member_charges(account)

    return {"written_off": written_off, "restored": restored, "skipped_rows": skipped_rows}


# ---------------------------------------------------------------------------
# Роуты
# ---------------------------------------------------------------------------

@bp.route("/")
@roles_required(RoleEnum.BOARD)
def view():
    coop = database.db_session.query(Cooperative).first()
    due_date_this_year = dues_due_date(coop, dt.date.today().year) if coop else None

    rates = database.db_session.query(KeyRate).order_by(KeyRate.effective_date.desc()).all()

    # "С даты" в форме загрузки с ЦБ подставляется от самой свежей загруженной
    # ставки в БД целиком.
    latest_rate = database.db_session.query(KeyRate).order_by(KeyRate.effective_date.desc()).first()
    suggested_from_date = (latest_rate.effective_date + dt.timedelta(days=1)) if latest_rate else dt.date(2020, 1, 1)

    amnesties = [
        {"amnesty": a, "start": dues_due_date(coop, a.year) if coop else None}
        for a in database.db_session.query(PenaltyAmnesty).order_by(PenaltyAmnesty.year.desc()).all()
    ]

    # Непогашенная пеня по всем счетам кооператива — карточка со «Списать»/
    # «Удалить» (finance.write_off_all_penalties/delete_all_penalties);
    # нечего гасить — карточки нет.
    from .accounting import balance
    unpaid = [
        -bal for bal in (
            balance(a) for a in database.db_session.query(MemberAccount)
            .join(FeeType, MemberAccount.fee_type_id == FeeType.id)
            .filter(FeeType.is_penalty.is_(True)).all()
        ) if bal < 0
    ]

    return render_template(
        "finance/penalty.html",
        coop=coop, due_date_this_year=due_date_this_year, rates=rates,
        today=dt.date.today(), suggested_from_date=suggested_from_date,
        amnesties=amnesties, can_manage_amnesty=is_privileged(),
        unpaid_penalty_total=sum(unpaid, Decimal("0")), unpaid_penalty_accounts=len(unpaid),
    )


@bp.route("/key-rate/fetch", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def fetch_key_rate():
    f = request.form
    try:
        from_date = dt.date.fromisoformat(f["from_date"])
        to_date = dt.date.fromisoformat(f["to_date"]) if f.get("to_date") else dt.date.today()
    except ValueError:
        flash(_("Некорректные даты."), "danger")
        return redirect(url_for("penalty.view"))

    back = url_for("penalty.view")

    def task(progress):
        period = f"{from_date.strftime('%d.%m.%Y')} — {to_date.strftime('%d.%m.%Y')}"
        try:
            with progress.step(_("Ключевая ставка с cbr.ru за {period}", period=period)) as step:
                rows = fetch_key_rates_from_cbr(from_date, to_date)
                step.ok(_("записей: {n}", n=len(rows)))
        except (urllib.error.URLError, TimeoutError, ET.ParseError, ValueError) as exc:
            return progress_ui.Result(False, _("Не удалось загрузить ставку с cbr.ru: {error}. Можно внести "
                                               "значение вручную ниже.", error=str(exc)), back)
        if not rows:
            return progress_ui.Result(False, _("ЦБ РФ не вернул ни одной записи за указанный период."), back,
                                      "warning")
        with progress.step(_("Сохранение")) as step:
            touched = save_key_rates(rows)
            compacted = compact_key_rates()
            database.db_session.commit()
            step.ok(_("новых и изменённых: {n}", n=touched))
        msg = _("Загружено записей ключевой ставки: {n}.", n=touched)
        if compacted:
            msg += " " + _("Убрано избыточных (без изменения значения): {n}.", n=compacted)
        return progress_ui.Result(True, msg, back)

    return progress_ui.respond(task)


@bp.route("/key-rate/manual", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def add_manual_key_rate():
    f = request.form
    effective_date = dt.date.fromisoformat(f["effective_date"])
    rate_percent = parse_decimal(f["rate_percent"])

    row = database.db_session.query(KeyRate).filter_by(effective_date=effective_date).first()
    if row is None:
        row = KeyRate(effective_date=effective_date)
        database.db_session.add(row)
    row.rate_percent = rate_percent
    row.is_manual = True
    database.db_session.commit()
    flash(_("Ставка на {date} сохранена вручную.", date=effective_date.strftime("%d.%m.%Y")), "success")
    return redirect(url_for("penalty.view"))


@bp.route("/key-rate/<int:rate_id>/delete", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def delete_key_rate(rate_id):
    row = database.db_session.get(KeyRate, rate_id)
    if row is not None:
        audit.record("key_rate.delete", f"Удалена запись ключевой ставки ЦБ РФ {row.rate}% с {audit.format_date(row.effective_date)}")
        database.db_session.delete(row)
        database.db_session.commit()
        flash(_("Запись ставки удалена."), "success")
    return redirect(url_for("penalty.view"))


# ---------------------------------------------------------------------------
# Амнистия пени по годам (см. models.PenaltyAmnesty). Сохранение/удаление
# сразу пересчитывает списания уже начисленной пени
# (reconcile_amnesty_write_offs) — поэтому, как и «Списать пеню», только
# председатель и бухгалтер (is_privileged()), не любой член правления.
# ---------------------------------------------------------------------------

def _flash_amnesty_result(result: dict) -> None:
    if result["written_off"]:
        flash(_("Списано ранее начисленной пени: {amount}.", amount=f"{result['written_off']:.2f}"), "info")
    if result["restored"]:
        flash(_("Восстановлено ранее списанной по амнистии пени: {amount}.", amount=f"{result['restored']:.2f}"), "info")
    if result["skipped_rows"]:
        flash(_("Не найден счёт пени для списания по {n} начислениям.", n=len(result["skipped_rows"])), "warning")


@bp.route("/amnesty", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def save_amnesty():
    if not is_privileged():
        abort(403)
    f = request.form
    try:
        year = int(f["year"])
        end_date = dt.date.fromisoformat(f["end_date"])
    except (KeyError, ValueError):
        flash(_("Некорректный год или дата."), "danger")
        return redirect(url_for("penalty.view"))

    coop = database.db_session.query(Cooperative).first()
    start = dues_due_date(coop, year) if coop else None
    if start is None:
        flash(_("Сначала задайте срок оплаты взносов в реквизитах — с него начинается амнистия."), "danger")
        return redirect(url_for("penalty.view"))
    if end_date <= start:
        flash(_("Дата конца амнистии должна быть позже срока оплаты взносов за {year} г. ({date}).",
                year=year, date=start.strftime("%d.%m.%Y")), "danger")
        return redirect(url_for("penalty.view"))

    amnesty = database.db_session.query(PenaltyAmnesty).filter_by(year=year).first()
    if amnesty is None:
        amnesty = PenaltyAmnesty(year=year)
        database.db_session.add(amnesty)
    amnesty.end_date = end_date
    amnesty.comment = (f.get("comment") or "").strip() or None
    database.db_session.flush()

    result = reconcile_amnesty_write_offs()
    audit.record(
        "penalty_amnesty.save",
        f"Амнистия пени за {year} г.: с {audit.format_date(start)} по {audit.format_date(end_date)}"
        + (f", списано {audit.format_amount(result['written_off'])}" if result["written_off"] else "")
        + (f", восстановлено {audit.format_amount(result['restored'])}" if result["restored"] else ""),
    )
    database.db_session.commit()
    flash(_("Амнистия пени за {year} г. сохранена.", year=year), "success")
    _flash_amnesty_result(result)
    return redirect(url_for("penalty.view"))


@bp.route("/amnesty/<int:amnesty_id>/delete", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def delete_amnesty(amnesty_id):
    if not is_privileged():
        abort(403)
    amnesty = database.db_session.get(PenaltyAmnesty, amnesty_id)
    if amnesty is None:
        abort(404)
    year = amnesty.year
    database.db_session.delete(amnesty)
    database.db_session.flush()

    result = reconcile_amnesty_write_offs()
    audit.record(
        "penalty_amnesty.delete",
        f"Удалена амнистия пени за {year} г."
        + (f", восстановлено {audit.format_amount(result['restored'])}" if result["restored"] else ""),
    )
    database.db_session.commit()
    flash(_("Амнистия пени за {year} г. удалена.", year=year), "success")
    _flash_amnesty_result(result)
    return redirect(url_for("penalty.view"))
