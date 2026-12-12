"""
Годовой отчёт председателя (`/annual-reports/`) — отчёт по расходам,
финансовая отчётность и ставки взносов на следующий год, составляется на
конкретном годовом отчётном собрании (GeneralMeeting.is_annual_report_meeting).
Одно такое собрание — один отчёт (AnnualReport.meeting_id уникален, см.
app/models.py). Создать/изменить отчёт может только председатель — сам
отчёт, как и список собраний, виден любому вошедшему пользователю
(прозрачность для членов кооператива).

Отчёт за год N собирается из живых данных сайта (report_data): итоги
года — из «Финансов за год» (year_report), собираемость и задолженность —
из «Статистики взносов» (только суммы, без списков людей), проект сметы на
N+1 — из «Планирования сметы» (budget_plan) рядом с планом и фактом года
N, расчёт взносов на N+1 — из сметы. Печатная версия (print_report) —
один документ на бланке кооператива для правления и общего собрания.

Своими словами председатель пишет два текста: что сделано за год
(summary_text) и линию развития — что предлагается на следующий год
(development_text); к каждому разделу сметы — обоснование
(BudgetSection.note, на странице сметы). Для текстов есть заготовка из
цифр отчёта (draft_texts) — её правят, а не пишут с нуля.
"""
import datetime as dt
from decimal import Decimal

from flask import Blueprint, render_template, request, redirect, url_for, flash, abort, current_app
from werkzeug.utils import secure_filename

from . import database
from . import audit
from .i18n import fmt2, translate as _, parse_optional_decimal
from .auth import login_required, roles_required
from .models import AnnualReport, FeeRate, FeeType, GeneralMeeting, Document, DocumentType, RoleEnum
from .uploads import save_upload

bp = Blueprint("annual_reports", __name__, url_prefix="/annual-reports")


def _rated_fee_types():
    """Виды взноса, на которые имеет смысл утверждать ставку — те же, что
    предлагаются в finance.mass_charge (с type_code, не пеня): земельный
    налог, членский взнос, целевой взнос и т.п."""
    return database.db_session.query(FeeType).filter(
        FeeType.type_code.isnot(None), FeeType.is_penalty.is_(False), FeeType.per_garage.is_(True)
    ).order_by(FeeType.name).all()


def _save_report_document(file_storage, doc_type: DocumentType, title: str) -> int | None:
    """Сохраняет файл как новый Document (см. app/meetings.py: create() —
    тот же приём: отчётный документ создаётся прямо инлайн из формы
    отчёта, отдельного экрана «прикрепить документ» для этого не заводим).
    Возвращает id нового документа или None, если файл не выбран."""
    if not file_storage or not file_storage.filename:
        return None
    file_path = save_upload(file_storage, current_app.config["UPLOAD_FOLDER"])
    if not file_path:
        return None
    doc = Document(
        doc_type=doc_type,
        date=dt.date.today(),
        title=title,
        file_path=file_path,
        file_name=secure_filename(file_storage.filename),
    )
    database.db_session.add(doc)
    database.db_session.flush()
    return doc.id


def _apply_fee_rates(report: AnnualReport, form) -> None:
    """Приводит FeeRate отчёта в соответствие с формой: по каждому виду
    взноса, где заполнено хотя бы одно из полей, — создаёт или обновляет
    строку; где оба поля пусты — удаляет (если была). Пустые строки не
    хранятся — не захламлять таблицу нулями за виды взноса, по которым
    правление ставку в этом году не меняло."""
    existing = {rate.fee_type_id: rate for rate in report.fee_rates}
    for fee_type in _rated_fee_types():
        rate_per_sqm = parse_optional_decimal(form.get(f"rate_per_sqm_{fee_type.id}"))
        fixed_amount = parse_optional_decimal(form.get(f"fixed_amount_{fee_type.id}"))
        rate = existing.get(fee_type.id)
        if rate_per_sqm is None and fixed_amount is None:
            if rate is not None:
                database.db_session.delete(rate)
            continue
        if rate is None:
            rate = FeeRate(annual_report=report, fee_type_id=fee_type.id)
            database.db_session.add(rate)
        rate.rate_per_sqm = rate_per_sqm
        rate.fixed_amount = fixed_amount


def report_data(report: AnnualReport) -> dict:
    """Данные отчёта за год N из «Финансов за год», «Статистики взносов» и
    сметы N+1. Импорты внутри — модули отчётов тяжёлые и сами тянут
    многое из приложения."""
    from .accounting import compute_land_tax
    from .budget_plan import _accounts_count, year_sections
    from .finance import _collection_progress, account_stats_now, collection_rate_at_due
    from .models import Cooperative
    from .year_report import (
        _budget, _electricity_breakdown, _income, _plan_fact, _spending, _with_funding, is_land_tax_section,
    )

    year, next_year = report.year, report.year + 1
    coop = database.db_session.query(Cooperative).first()
    budget = _budget(year)
    plan_fact = _with_funding(_plan_fact(year), budget)
    progress = _collection_progress(coop, year)

    # Проект сметы N+1 — по разделам, рядом план и факт того же раздела в N.
    this_year = {s["name"]: s for s in plan_fact["sections"]}
    sections = []
    for sec in year_sections(next_year):
        prev = this_year.get(sec["name"])
        sections.append({
            "name": sec["name"], "is_target": sec["is_target"], "is_land_tax": is_land_tax_section(sec["name"]),
            "amount": sec["amount"], "items": sec["items"], "note": sec["note"],
            "prev_plan": prev["plan"] if prev else None, "prev_fact": prev["fact"] if prev else None,
        })
    land = sum((s["amount"] for s in sections if s["is_land_tax"]), Decimal("0"))
    membership = sum((s["amount"] for s in sections if not s["is_target"] and not s["is_land_tax"]), Decimal("0"))
    target = sum((s["amount"] for s in sections if s["is_target"] and not s["is_land_tax"]), Decimal("0"))
    membership_accounts, target_accounts = _accounts_count(False), _accounts_count(True)

    def _per_garage(amount: Decimal, accounts: int) -> Decimal | None:
        return (amount / accounts).quantize(Decimal("0.01")) if amount and accounts else None

    # Минимум с гаража — по ненулевым суммам: гаражи с нулевым
    # коэффициентом налог не платят, «от 0 ₽» только путало бы.
    land_amounts = {k: v for k, v in (compute_land_tax(next_year) or {}).items() if v > 0}
    fees = {
        "membership": {"budget": membership, "accounts": membership_accounts,
                       "per_garage": _per_garage(membership if target_accounts else membership + target,
                                                 membership_accounts)},
        "target": {"budget": target, "accounts": target_accounts,
                   "per_garage": _per_garage(target, target_accounts) if target_accounts else None},
        "land_tax": {"budget": land,
                     "computed": sum(land_amounts.values(), Decimal("0")).quantize(Decimal("0.01"))
                     if land_amounts else None,
                     "min": min(land_amounts.values()).quantize(Decimal("0.01")) if land_amounts else None,
                     "max": max(land_amounts.values()).quantize(Decimal("0.01")) if land_amounts else None},
    }
    return {
        "year": year, "next_year": next_year, "coop": coop,
        "income": _income(year), "spending": _spending(year), "budget": budget, "plan_fact": plan_fact,
        "electricity": _electricity_breakdown(year),
        "progress": progress, "rate_at_due": collection_rate_at_due(progress),
        "debts": account_stats_now(),
        "next_budget": {"sections": sections, "total": membership + target + land,
                        "membership": membership, "target": target, "land": land},
        "fees": fees,
        "approved": {rate.fee_type.code: rate for rate in report.fee_rates},
    }


def draft_texts(data: dict) -> dict[str, str]:
    """Заготовки слова председателя и линии развития из цифр отчёта —
    кнопка «заготовка» в форме подставляет их в пустое поле."""
    year, next_year = data["year"], data["next_year"]
    total = data["income"]["total"]
    summary = [_("В {year} году начислено {charged} ₽, получено {received} ₽, потрачено {spent} ₽.",
                 year=year, charged=fmt2(total["charged"]), received=fmt2(total["received"]),
                 spent=fmt2(data["spending"]["total"]))]
    if total.get("rate") is not None:
        summary.append(_("Из начисленного за год собрано {rate}%.", rate=total["rate"]))
    plan_fact = data["plan_fact"]
    if plan_fact["sections"]:
        if plan_fact["meter"]["rate"] is not None:
            summary.append(_("Смета исполнена на {rate}%.", rate=plan_fact["meter"]["rate"]))
        summary.append("")
        summary.append(_("По разделам сметы:"))
        for sec in plan_fact["sections"]:
            summary.append(_("• {name}: план {plan} ₽, сделано на {fact} ₽.",
                             name=sec["name"], plan=fmt2(sec["plan"]), fact=fmt2(sec["fact"])))
    debts = data["debts"]
    if debts["total_debt_accounts"]:
        summary.append("")
        summary.append(_("Задолженность на сегодня: {count} счетов на {amount} ₽.",
                         count=debts["total_debt_accounts"], amount=fmt2(-debts["total_debt"])))

    nb, fees = data["next_budget"], data["fees"]
    development = []
    if nb["sections"]:
        development.append(_("На {year} год предлагается смета на {total} ₽.", year=next_year, total=fmt2(nb["total"])))
        if fees["membership"]["per_garage"]:
            development.append(_("Членский взнос — около {amount} ₽ с гаража.",
                                 amount=fmt2(fees["membership"]["per_garage"])))
        if fees["target"]["per_garage"]:
            development.append(_("Целевой взнос — около {amount} ₽ с гаража.",
                                 amount=fmt2(fees["target"]["per_garage"])))
        development.append("")
        for sec in nb["sections"]:
            line = _("• {name}: {amount} ₽.", name=sec["name"], amount=fmt2(sec["amount"]))
            if sec["prev_fact"] is not None:
                line = _("• {name}: {amount} ₽ (в {year} году потрачено {fact} ₽).", name=sec["name"],
                         amount=fmt2(sec["amount"]), year=year, fact=fmt2(sec["prev_fact"]))
            if sec["note"]:
                line += " " + sec["note"]
            development.append(line)
    else:
        development.append(_("Смета на {year} год ещё не составлена.", year=next_year))
    return {"summary": "\n".join(summary), "development": "\n".join(development)}


def proposed_fee_amounts(data: dict) -> dict[str, Decimal]:
    """Код вида взноса → сумма с гаража по проекту сметы (для подсказки в
    форме ставок)."""
    return {code: f["per_garage"] for code, f in data["fees"].items() if f.get("per_garage")}


@bp.route("/")
@login_required
def list_reports():
    reports = database.db_session.query(AnnualReport).order_by(AnnualReport.year.desc()).all()
    return render_template("annual_reports/list.html", reports=reports)


@bp.route("/<int:report_id>")
@login_required
def view(report_id):
    report = database.db_session.get(AnnualReport, report_id)
    if report is None:
        abort(404)
    return render_template("annual_reports/view.html", report=report, data=report_data(report))


PRINT_PARTS = ("summary", "income", "spending", "plan", "electricity", "collection",
               "development", "next_budget", "next_items", "fees")
PRINT_PARTS_DEFAULT = {"summary", "income", "spending", "plan", "collection",
                       "development", "next_budget", "next_items", "fees"}


@bp.route("/<int:report_id>/print")
@login_required
def print_report(report_id):
    """Печатная версия годового отчёта — для правления и общего собрания:
    итоги года, собираемость и задолженность (суммы, без списков людей),
    проект сметы на следующий год и взносы. Разделы включаются галочками.
    Отчёт виден всем членам, поэтому построчных расшифровок трат здесь
    нет — они в печатной версии «Финансов за год» у председателя."""
    from .models import Person
    report = database.db_session.get(AnnualReport, report_id)
    if report is None:
        abort(404)
    if any(part in request.args for part in PRINT_PARTS):
        parts = {part for part in PRINT_PARTS if request.args.get(part) == "1"}
    else:
        parts = set(PRINT_PARTS_DEFAULT)
    data = report_data(report)
    return render_template(
        "annual_reports/print.html", report=report, parts=parts, source="all",
        today=dt.date.today(), d=data,
        chairman=database.db_session.query(Person).filter(Person.is_chairman.is_(True)).first(),
        **data,
    )


@bp.route("/new/<int:meeting_id>", methods=["GET", "POST"])
@roles_required(RoleEnum.CHAIRMAN)
def create(meeting_id):
    meeting = database.db_session.get(GeneralMeeting, meeting_id)
    if meeting is None or not meeting.is_annual_report_meeting:
        abort(404)
    if meeting.annual_report is not None:
        return redirect(url_for("annual_reports.edit", report_id=meeting.annual_report.id))

    if request.method == "POST":
        f = request.form
        year = int(f.get("year") or meeting.date.year)
        report = AnnualReport(
            year=year,
            meeting_id=meeting.id,
            budget_total=parse_optional_decimal(f.get("budget_total")),
            budget_approved=bool(f.get("budget_approved")),
            comment=f.get("comment") or None,
            summary_text=(f.get("summary_text") or "").strip() or None,
            development_text=(f.get("development_text") or "").strip() or None,
        )
        report.spending_report_document_id = _save_report_document(
            request.files.get("spending_report_file"), DocumentType.REPORT,
            _("Отчёт о расходах за {year} год", year=year),
        )
        report.accounting_report_document_id = _save_report_document(
            request.files.get("accounting_report_file"), DocumentType.REPORT,
            _("Финансовая отчётность за {year} год", year=year),
        )
        database.db_session.add(report)
        database.db_session.flush()
        _apply_fee_rates(report, f)
        audit.record(
            "annual_report.create", entity_type="annual_report", entity_id=report.id,
            summary=f"Составлен годовой отчёт за {year} год",
        )
        database.db_session.commit()
        flash(_("Годовой отчёт сохранён."), "success")
        return redirect(url_for("annual_reports.view", report_id=report.id))

    # Отчёта ещё нет — цифры для подсказок по году собрания (не в сессии:
    # ничего не сохраняется).
    data = report_data(AnnualReport(year=meeting.date.year))
    return render_template(
        "annual_reports/form.html", report=None, meeting=meeting,
        fee_types=_rated_fee_types(), rates_by_fee_type={},
        proposed=proposed_fee_amounts(data), next_budget_total=data["next_budget"]["total"],
        drafts=draft_texts(data),
    )


@bp.route("/<int:report_id>/edit", methods=["GET", "POST"])
@roles_required(RoleEnum.CHAIRMAN)
def edit(report_id):
    report = database.db_session.get(AnnualReport, report_id)
    if report is None:
        abort(404)

    if request.method == "POST":
        f = request.form
        report.year = int(f.get("year") or report.year)
        report.budget_total = parse_optional_decimal(f.get("budget_total"))
        report.budget_approved = bool(f.get("budget_approved"))
        report.comment = f.get("comment") or None
        report.summary_text = (f.get("summary_text") or "").strip() or None
        report.development_text = (f.get("development_text") or "").strip() or None

        new_spending_id = _save_report_document(
            request.files.get("spending_report_file"), DocumentType.REPORT,
            _("Отчёт о расходах за {year} год", year=report.year),
        )
        if new_spending_id is not None:
            report.spending_report_document_id = new_spending_id
        new_accounting_id = _save_report_document(
            request.files.get("accounting_report_file"), DocumentType.REPORT,
            _("Финансовая отчётность за {year} год", year=report.year),
        )
        if new_accounting_id is not None:
            report.accounting_report_document_id = new_accounting_id

        _apply_fee_rates(report, f)
        audit.record(
            "annual_report.edit", entity_type="annual_report", entity_id=report.id,
            summary=f"Изменён годовой отчёт за {report.year} год",
        )
        database.db_session.commit()
        flash(_("Годовой отчёт сохранён."), "success")
        return redirect(url_for("annual_reports.view", report_id=report.id))

    rates_by_fee_type = {rate.fee_type_id: rate for rate in report.fee_rates}
    data = report_data(report)
    return render_template(
        "annual_reports/form.html", report=report, meeting=report.meeting,
        fee_types=_rated_fee_types(), rates_by_fee_type=rates_by_fee_type,
        proposed=proposed_fee_amounts(data), next_budget_total=data["next_budget"]["total"],
        drafts=draft_texts(data),
    )
