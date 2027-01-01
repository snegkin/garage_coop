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
import json
from decimal import Decimal

from flask import Blueprint, render_template, request, redirect, url_for, flash, abort, current_app
from werkzeug.utils import secure_filename

from . import database
from . import audit
from .i18n import fmt2, translate as _, parse_optional_decimal
from .auth import login_required, roles_required
from .permissions import is_board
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
    from .cooperative_money import money_data
    from .budget_plan import carryover_applied, garage_units, per_garage, retro_approval_list, year_sections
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
    membership_units, target_units = garage_units(False), garage_units(True)
    carryover = carryover_applied(next_year, membership, target, target_units)

    # Минимум с гаража — по ненулевым суммам: гаражи с нулевым
    # коэффициентом налог не платят, «от 0 ₽» только путало бы.
    land_amounts = {k: v for k, v in (compute_land_tax(next_year) or {}).items() if v > 0}
    fees = {
        "membership": {"budget": membership,
                       "per_garage": per_garage((membership if target_units else membership + target) - carryover, membership_units)},
        "target": {"budget": target, "per_garage": per_garage(target, target_units)},
        "land_tax": {"budget": land,
                     "computed": sum(land_amounts.values(), Decimal("0")).quantize(Decimal("0.01"))
                     if land_amounts else None,
                     "min": min(land_amounts.values()).quantize(Decimal("0.01")) if land_amounts else None,
                     "max": max(land_amounts.values()).quantize(Decimal("0.01")) if land_amounts else None},
    }
    income, spending = _income(year), _spending(year)
    data = {
        "year": year, "next_year": next_year, "coop": coop,
        "income": income, "spending": spending, "money": money_data(report, income, spending), "budget": budget, "plan_fact": plan_fact,
        "electricity": _electricity_breakdown(year),
        "progress": progress, "rate_at_due": collection_rate_at_due(progress),
        "debts": account_stats_now(),
        "next_budget": {"sections": sections, "total": membership + target + land,
                        "membership": membership, "target": target, "land": land, "carryover": carryover},
        "fees": fees,
        # Траты года вне сметы — на последующее одобрение собранием.
        "retro": retro_approval_list(year, plan_fact),
        "approved": {rate.fee_type.code: rate for rate in report.fee_rates},
        "frozen": False, "live_next_total": None,
    }
    if report.status == AnnualReport.STATUS_APPROVED and report.snapshot:
        # Утверждённый отчёт: смета и взносы — как на собрании; живая сумма
        # сметы — только чтобы заметить, что её с тех пор правили.
        frozen = thaw_snapshot(report.snapshot)
        data.update(next_budget=frozen["next_budget"], fees=frozen["fees"], frozen=True,
                    retro=frozen.get("retro", data["retro"]), money=frozen.get("money", data["money"]),
                    live_next_total=data["next_budget"]["total"])
    return data


_SNAPSHOT_NUMBERS = {"amount", "prev_plan", "prev_fact", "total", "membership", "target", "land", "carryover",
                     "budget", "per_garage", "computed", "min", "max", "quantity", "price",
                     "opening", "carried", "received", "spent", "result", "closing", "diff", "bank", "cash",
                     "advances", "debts", "other"}


def freeze_snapshot(data: dict) -> str:
    """Смета N+1 и расчёт взносов из report_data — в JSON для
    AnnualReport.snapshot (позиции — словарями, суммы — строками)."""
    nb = data["next_budget"]
    sections = [{
        **{k: sec[k] for k in ("name", "is_target", "is_land_tax", "amount", "note", "prev_plan", "prev_fact")},
        "items": [{"name": i.name, "quantity": i.quantity, "price": i.price, "amount": i.amount}
                  for i in sec["items"]],
    } for sec in nb["sections"]]
    payload = {"next_budget": {**{k: nb[k] for k in ("total", "membership", "target", "land", "carryover")}, "sections": sections},
               "fees": data["fees"], "retro": data["retro"], "money": data["money"]}
    return json.dumps(payload, ensure_ascii=False, default=str)


def thaw_snapshot(raw: str) -> dict:
    def restore(value, key=None):
        if isinstance(value, dict):
            return {k: restore(v, k) for k, v in value.items()}
        if isinstance(value, list):
            return [restore(v) for v in value]
        if key == "date" and isinstance(value, str):
            return dt.date.fromisoformat(value)
        if key in _SNAPSHOT_NUMBERS and isinstance(value, (str, int, float)) and not isinstance(value, bool):
            return Decimal(str(value))
        return value
    return restore(json.loads(raw))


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
        if nb.get("carryover"):
            development.append(_("Из них {amount} ₽ покрывает остаток прошлого года, взносами они не собираются.",
                                 amount=fmt2(nb["carryover"])))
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
    retro = data.get("retro") or {}
    if retro.get("groups"):
        development.append("")
        development.append(_("На одобрение собранию — расходы {year} года, которых не было в смете, на {total} ₽:",
                             year=year, total=fmt2(retro["total"])))
        for group in retro["groups"]:
            development.append(_("• {name}: {amount} ₽.", name=group["name"], amount=fmt2(group["total"])))
    return {"summary": "\n".join(summary), "development": "\n".join(development)}


def proposed_fee_amounts(data: dict) -> dict[str, Decimal]:
    """Код вида взноса → сумма с гаража по проекту сметы (для подсказки в
    форме ставок)."""
    return {code: f["per_garage"] for code, f in data["fees"].items() if f.get("per_garage")}




# --- Доступ и статусы ---------------------------------------------------------

def _visible(report: AnnualReport) -> bool:
    """Черновик видит только правление; переданный правлению и утверждённый
    отчёт — все члены (прозрачность)."""
    return report.status != AnnualReport.STATUS_DRAFT or is_board()


def _get_visible(report_id: int) -> AnnualReport:
    report = database.db_session.get(AnnualReport, report_id)
    if report is None or not _visible(report):
        abort(404)
    return report


def _free_meetings(report: AnnualReport | None = None) -> list[GeneralMeeting]:
    """Годовые отчётные собрания, к которым можно привязать отчёт: без
    своего отчёта или уже привязанное к этому."""
    meetings = (database.db_session.query(GeneralMeeting)
                .filter(GeneralMeeting.is_annual_report_meeting.is_(True))
                .order_by(GeneralMeeting.date.desc()).all())
    return [m for m in meetings if m.annual_report is None or (report is not None and m.annual_report is report)]


def _default_year(today: dt.date | None = None) -> int:
    """Отчёт готовят в конце года или к весеннему собранию: до июля —
    за прошлый год, с июля — за текущий."""
    today = today or dt.date.today()
    return today.year if today.month >= 7 else today.year - 1


# --- Просмотр -----------------------------------------------------------------

@bp.route("/")
@login_required
def list_reports():
    query = database.db_session.query(AnnualReport)
    if not is_board():
        query = query.filter(AnnualReport.status != AnnualReport.STATUS_DRAFT)
    reports = query.order_by(AnnualReport.year.desc()).all()
    return render_template("annual_reports/list.html", reports=reports)


@bp.route("/<int:report_id>")
@login_required
def view(report_id):
    report = _get_visible(report_id)
    data = report_data(report)
    return render_template("annual_reports/view.html", report=report, data=data, site_books=_has_site_books(data))


PRINT_PARTS = ("summary", "money", "income", "spending", "plan", "retro", "electricity", "collection",
               "development", "next_budget", "next_items", "fees")
PRINT_PARTS_DEFAULT = {"summary", "money", "income", "spending", "plan", "retro", "collection",
                       "development", "next_budget", "next_items", "fees"}


# Документы отчёта, которые сайт формирует сам, пока не приложен свой файл:
# та же печатная версия, но со своим заголовком и только нужными разделами.
PRINT_DOCS = {
    "spending": {"spending", "plan", "retro"},
    "accounting": {"money", "income", "spending", "electricity", "collection"},
}


def _has_site_books(data: dict) -> bool:
    """Велись ли деньги года на сайте — есть из чего формировать документы."""
    return bool(data["spending"]["total"] or data["income"]["total"]["received"])


@bp.route("/<int:report_id>/print")
@login_required
def print_report(report_id):
    """Печатная версия годового отчёта — для правления и общего собрания:
    итоги года, собираемость и задолженность (суммы, без списков людей),
    проект сметы на следующий год и взносы. Разделы включаются галочками.
    Отчёт виден всем членам, поэтому построчных расшифровок трат здесь
    нет — они в печатной версии «Финансов за год» у председателя."""
    from .models import Person
    report = _get_visible(report_id)
    doc = request.args.get("doc") if request.args.get("doc") in PRINT_DOCS else None
    if any(part in request.args for part in PRINT_PARTS):
        parts = {part for part in PRINT_PARTS if request.args.get(part) == "1"}
    else:
        parts = set(PRINT_DOCS.get(doc, PRINT_PARTS_DEFAULT))
    data = report_data(report)
    return render_template(
        "annual_reports/print.html", report=report, parts=parts, doc=doc, source="all",
        today=dt.date.today(), d=data,
        chairman=database.db_session.query(Person).filter(Person.is_chairman.is_(True)).first(),
        **data,
    )


# --- Создание и правка --------------------------------------------------------

def _apply_form(report: AnnualReport, f) -> None:
    """Поля формы отчёта. У утверждённого отчёта смета и ставки заморожены:
    сумма сметы и ставки взносов из формы не меняются."""
    report.comment = f.get("comment") or None
    report.summary_text = (f.get("summary_text") or "").strip() or None
    report.development_text = (f.get("development_text") or "").strip() or None
    meeting_id = f.get("meeting_id", type=int)
    report.meeting = next((m for m in _free_meetings(report) if m.id == meeting_id), None)
    if report.status != AnnualReport.STATUS_APPROVED:
        report.budget_total = parse_optional_decimal(f.get("budget_total"))
        report.opening_balance = parse_optional_decimal(f.get("opening_balance"))
        _apply_fee_rates(report, f)
    for field, doc_title in (("spending_report_file", _("Отчёт о расходах за {year} год", year=report.year)),
                             ("accounting_report_file", _("Финансовая отчётность за {year} год", year=report.year))):
        doc_id = _save_report_document(request.files.get(field), DocumentType.REPORT, doc_title)
        if doc_id is not None:
            setattr(report, field.replace("_file", "_document_id"), doc_id)
        elif f.get(f"remove_{field}"):  # вместо файла — снова документ с сайта
            setattr(report, field.replace("_file", "_document_id"), None)


def _render_form(report: AnnualReport | None, meeting: GeneralMeeting | None, year: int):
    # Отчёта ещё нет — цифры для подсказок по выбранному году (объект не в
    # сессии: ничего не сохраняется).
    data = report_data(report if report is not None else AnnualReport(year=year))
    return render_template(
        "annual_reports/form.html", report=report, meeting=meeting, year=year,
        meetings=_free_meetings(report), fee_types=_rated_fee_types(),
        rates_by_fee_type={rate.fee_type_id: rate for rate in report.fee_rates} if report else {},
        proposed=proposed_fee_amounts(data), next_budget_total=data["next_budget"]["total"], carried=data["money"].get("carried"),
        drafts=draft_texts(data), site_books=_has_site_books(data), frozen=bool(report and report.status == AnnualReport.STATUS_APPROVED),
    )


@bp.route("/new", methods=["GET", "POST"])
@bp.route("/new/<int:meeting_id>", methods=["GET", "POST"])
@roles_required(RoleEnum.CHAIRMAN)
def create(meeting_id=None):
    """Новый отчёт — черновиком. Собрание можно указать сразу (со страницы
    собраний) или позже, в правке. Отчёт за год один: если он уже есть,
    открывается его правка (и привязывается собрание, если не было)."""
    meeting = None
    if meeting_id is not None:
        meeting = database.db_session.get(GeneralMeeting, meeting_id)
        if meeting is None or not meeting.is_annual_report_meeting:
            abort(404)
        if meeting.annual_report is not None:
            return redirect(url_for("annual_reports.edit", report_id=meeting.annual_report.id))
    year = request.values.get("year", type=int) or (meeting.date.year if meeting else _default_year())

    existing = database.db_session.query(AnnualReport).filter_by(year=year).first()
    if request.method == "POST" and existing is not None:
        if meeting is not None and existing.meeting is None:
            existing.meeting = meeting
            database.db_session.commit()
        flash(_("Отчёт за {year} год уже есть — открыт он.", year=year), "info")
        return redirect(url_for("annual_reports.edit", report_id=existing.id))

    if request.method == "POST":
        report = AnnualReport(year=year, status=AnnualReport.STATUS_DRAFT)
        database.db_session.add(report)
        _apply_form(report, request.form)
        if meeting is not None and report.meeting is None:
            report.meeting = meeting
        database.db_session.flush()
        audit.record("annual_report.create", entity_type="annual_report", entity_id=report.id,
                     summary=f"Начат годовой отчёт за {year} год")
        database.db_session.commit()
        flash(_("Годовой отчёт сохранён."), "success")
        return redirect(url_for("annual_reports.view", report_id=report.id))

    return _render_form(None, meeting, year)


@bp.route("/<int:report_id>/edit", methods=["GET", "POST"])
@roles_required(RoleEnum.CHAIRMAN)
def edit(report_id):
    report = database.db_session.get(AnnualReport, report_id)
    if report is None:
        abort(404)
    if request.method == "POST":
        year = request.form.get("year", type=int) or report.year
        if year != report.year and database.db_session.query(AnnualReport).filter(
                AnnualReport.year == year, AnnualReport.id != report.id).first():
            flash(_("Отчёт за {year} год уже есть.", year=year), "danger")
            return redirect(url_for("annual_reports.edit", report_id=report.id))
        if report.status != AnnualReport.STATUS_APPROVED:
            report.year = year
        _apply_form(report, request.form)
        database.db_session.commit()
        flash(_("Годовой отчёт сохранён."), "success")
        return redirect(url_for("annual_reports.view", report_id=report.id))
    return _render_form(report, report.meeting, report.year)


@bp.route("/<int:report_id>/status", methods=["POST"])
@roles_required(RoleEnum.CHAIRMAN)
def set_status(report_id):
    """Черновик → показан всем членам → утверждён собранием (и обратно на шаг).
    При утверждении смета N+1 и расчёт взносов замораживаются, снятие
    утверждения снимок убирает."""
    report = database.db_session.get(AnnualReport, report_id)
    if report is None:
        abort(404)
    target = request.form.get("status")
    allowed = {
        AnnualReport.STATUS_DRAFT: {AnnualReport.STATUS_BOARD},
        AnnualReport.STATUS_BOARD: {AnnualReport.STATUS_DRAFT, AnnualReport.STATUS_APPROVED},
        AnnualReport.STATUS_APPROVED: {AnnualReport.STATUS_BOARD},
    }
    if target not in allowed.get(report.status, set()):
        abort(400)
    back = redirect(url_for("annual_reports.view", report_id=report.id))
    if target == AnnualReport.STATUS_APPROVED:
        if report.meeting is None:
            flash(_("Укажите собрание, на котором утверждён отчёт, — в правке отчёта."), "danger")
            return back
        data = report_data(report)
        report.snapshot = freeze_snapshot(data)
        report.approved_on = report.meeting.date
        report.budget_approved = True
        if report.budget_total is None:
            report.budget_total = data["next_budget"]["total"]
        summary = (f"Годовой отчёт за {report.year} год утверждён собранием {report.meeting.date:%d.%m.%Y}, "
                   f"смета на {report.year + 1} год — {audit.format_amount(data['next_budget']['total'])}")
    elif report.status == AnnualReport.STATUS_APPROVED:
        report.snapshot = None
        report.approved_on = None
        report.budget_approved = False
        summary = f"С годового отчёта за {report.year} год снято утверждение"
    elif target == AnnualReport.STATUS_BOARD:
        summary = f"Годовой отчёт за {report.year} год показан всем членам"
    else:
        summary = f"Годовой отчёт за {report.year} год возвращён в черновик"
    report.status = target
    audit.record("annual_report.status", entity_type="annual_report", entity_id=report.id, summary=summary)
    database.db_session.commit()
    return back


def approved_fee_amounts() -> dict[int, dict[str, dict]]:
    """Год начисления → код вида взноса → утверждённая ставка (fixed /
    per_sqm) из утверждённых отчётов: отчёт за N утверждает взносы на N+1.
    Для кнопок в массовом начислении (finance.mass_charge)."""
    result: dict[int, dict[str, dict]] = {}
    reports = database.db_session.query(AnnualReport).filter(
        AnnualReport.status == AnnualReport.STATUS_APPROVED)
    for report in reports:
        for rate in report.fee_rates:
            result.setdefault(report.year + 1, {})[rate.fee_type.code] = {
                "fixed": float(rate.fixed_amount) if rate.fixed_amount is not None else None,
                "per_sqm": float(rate.rate_per_sqm) if rate.rate_per_sqm is not None else None,
            }
    return result
