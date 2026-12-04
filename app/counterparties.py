import datetime as dt
import os

from flask import Blueprint, render_template, request, redirect, url_for, flash, abort, current_app, jsonify
from markupsafe import Markup
from werkzeug.utils import secure_filename

from . import database
from . import audit
from . import gifts
from . import offsets
from .i18n import translate as _, parse_decimal, parse_optional_decimal as _parse_decimal
from .auth import roles_required
from .models import (
    Counterparty, CounterpartyApiProvider, CounterpartyApiCredential, Expense, ExpenseKind, CounterpartyPayment, ReconciliationAct,
    BALANCE_SYNC_INTERVAL_CHOICES,
    BankAccount, BankStatementLine, Document, DocumentTemplate, DocumentType, IssuedDocument, MasterMeterReading, Person, RoleEnum,
)
from .accounting import (
    counterparty_balance, counterparty_amount_to_pay, counterparty_unbilled_usage, counterparty_ledger,
    reallocate_counterparty_expenses, pay_counterparty,
    expense_paid_amount, edit_counterparty_payment, edit_counterparty_payment_details,
    reverse_counterparty_payment, delete_counterparty_payment_reversal,
    available_statement_lines, resolve_statement_line, compact_requisite,
)
from .uploads import save_upload
from .bank_api import crypto

bp = Blueprint("counterparties", __name__, url_prefix="/counterparties")


def _save_document(
    file_key: str, title_key: str, default_title: str,
    counterparty: Counterparty, doc_type: DocumentType = DocumentType.ACT,
) -> int | None:
    """Сохраняет прикреплённый файл (если есть) как Document, возвращает document_id или None.
    Документ сразу привязывается к контрагенту (Document.counterparty_id) — чтобы
    его можно было найти фильтром по контрагенту в общем списке документов.
    is_internal=True всегда — документы по расчётам с контрагентом (счета,
    акты, платёжки) не для рядовых членов кооператива, только для правления."""
    file_path = save_upload(request.files.get(file_key), current_app.config["UPLOAD_FOLDER"])
    if not file_path:
        return None
    title = request.form.get(title_key) or default_title
    doc = Document(
        doc_type=doc_type, date=dt.date.today(), title=title, file_path=file_path,
        counterparty_id=counterparty.id, is_internal=True,
    )
    database.db_session.add(doc)
    database.db_session.flush()
    return doc.id


def _save_expense_documents(
    file_key: str, title_key: str, default_title: str,
    counterparty: Counterparty, expense: Expense, doc_type: DocumentType = DocumentType.UTD,
) -> list[Document]:
    """Как _save_document, но для расходов — которым иногда нужно сразу
    несколько подтверждающих документов (см. Expense.documents: например
    регистрация домена оформляется одним УПД, а аренда ПО веб-панели для
    его DNS — отдельным, но кооператив ведёт это одной строкой расхода).
    <input type="file" multiple> — каждый выбранный файл становится своим
    Document с expense_id. Явный заголовок (title_key) применяется только
    когда файл один — для нескольких он был бы неотличим на разных
    документах, вместо этого берётся оригинальное имя каждого файла.
    Вызывается и при редактировании — тогда только ДОБАВЛЯЕТ новые
    документы, не трогая уже прикреплённые (у каждого уже есть свои
    изменить/удалить в общем разделе «Документы», см. detail.html)."""
    files = [fs for fs in request.files.getlist(file_key) if fs and fs.filename]
    if not files:
        return []
    explicit_title = request.form.get(title_key) or None
    single = len(files) == 1
    documents = []
    for file_storage in files:
        file_path = save_upload(file_storage, current_app.config["UPLOAD_FOLDER"])
        if not file_path:
            continue
        title = (explicit_title if single else None) or file_storage.filename or default_title
        doc = Document(
            doc_type=doc_type, date=dt.date.today(), title=title, file_path=file_path,
            file_name=secure_filename(file_storage.filename),
            counterparty_id=counterparty.id, expense_id=expense.id, is_internal=True,
        )
        database.db_session.add(doc)
        documents.append(doc)
    if documents:
        database.db_session.flush()
    return documents


def _parse_api_provider(value: str | None) -> CounterpartyApiProvider:
    """Значение <select> ограничено enum'ом на разметке, но форма — обычный
    POST, поэтому не доверяем ему вслепую: неизвестное/пустое значение —
    NONE, как и было бы у только что созданного контрагента."""
    try:
        return CounterpartyApiProvider(value)
    except ValueError:
        return CounterpartyApiProvider.NONE


def _parse_balance_sync_interval(value: str | None) -> int:
    """Тот же принцип, что _parse_api_provider: значение вне
    BALANCE_SYNC_INTERVAL_CHOICES — ежедневно (значение по умолчанию)."""
    try:
        days = int(value or "")
    except ValueError:
        return 1
    return days if days in BALANCE_SYNC_INTERVAL_CHOICES else 1


def _parse_expense_kind(counterparty: Counterparty, value: str | None) -> ExpenseKind:
    """Вид нового расхода из формы: у контрагента на предоплате его задаёт
    таблица, из которой открыта форма (скрытое поле kind, по умолчанию —
    счёт на оплату); у остальных всегда начисление, что бы ни пришло в POST.
    Вид существующей записи меняется только переносом (move_expense)."""
    if not counterparty.prepaid:
        return ExpenseKind.CHARGE
    try:
        return ExpenseKind(value)
    except ValueError:
        return ExpenseKind.INVOICE


def _delete_document_with_file(doc: Document) -> None:
    """Удаляет документ вместе с файлом в uploads — как cooperative.delete_document."""
    if doc.file_path:
        full_path = os.path.join(current_app.config["UPLOAD_FOLDER"], doc.file_path)
        if os.path.exists(full_path):
            os.remove(full_path)
    database.db_session.delete(doc)


def _sync_expense_document_types(expense: Expense) -> None:
    """Тип прикреплённых к расходу документов — по его виду: у счёта на
    оплату — «Счёт», у начисления — «УПД» (вручную выставленный «Акт» или
    другой тип у начисления не трогаем, меняем только бывший «Счёт»)."""
    for doc in expense.documents:
        if expense.kind == ExpenseKind.INVOICE:
            doc.doc_type = DocumentType.INVOICE
        elif doc.doc_type == DocumentType.INVOICE:
            doc.doc_type = DocumentType.UTD


def _expense_document_args(counterparty: Counterparty, kind: ExpenseKind) -> tuple[str, DocumentType]:
    """Заголовок по умолчанию и тип документа для файлов расхода."""
    if kind == ExpenseKind.INVOICE:
        return _("Счёт от {name}", name=counterparty.name), DocumentType.INVOICE
    return _("Акт/УПД от {name}", name=counterparty.name), DocumentType.UTD


@bp.route("/")
@roles_required(RoleEnum.BOARD)
def list_counterparties():
    items = database.db_session.query(Counterparty).order_by(Counterparty.name).all()
    rows = [(c, counterparty_balance(c)) for c in items]
    return render_template("counterparties/list.html", rows=rows)


@bp.route("/new", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def create():
    f = request.form
    counterparty = Counterparty(
        name=f["name"],
        inn=compact_requisite(f.get("inn")),
        kpp=compact_requisite(f.get("kpp")),
        category=f.get("category") or None,
        phone=f.get("phone") or None,
        email=f.get("email") or None,
        address=f.get("address") or None,
        comment=f.get("comment") or None,
        contract_number=(f.get("contract_number") or "").strip() or None,
        contract_date=dt.date.fromisoformat(f["contract_date"]) if f.get("contract_date") else None,
        opening_balance=_parse_decimal(f.get("opening_balance")),
        opening_balance_date=dt.date.fromisoformat(f["opening_balance_date"]) if f.get("opening_balance_date") else None,
        api_provider=_parse_api_provider(f.get("api_provider")),
        balance_sync_interval_days=_parse_balance_sync_interval(f.get("balance_sync_interval_days")),
        prepaid=bool(f.get("prepaid")),
    )
    database.db_session.add(counterparty)
    database.db_session.flush()
    audit.record("counterparty.create", f"Добавлен контрагент: {counterparty.name}", entity_type="counterparty", entity_id=counterparty.id)
    database.db_session.commit()
    flash(_("Контрагент добавлен."), "success")
    return redirect(url_for("counterparties.list_counterparties"))


@bp.route("/<int:counterparty_id>/edit", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def edit(counterparty_id):
    counterparty = database.db_session.get(Counterparty, counterparty_id)
    if counterparty is None:
        abort(404)

    f = request.form
    counterparty.name = f["name"]
    counterparty.inn = compact_requisite(f.get("inn"))
    counterparty.kpp = compact_requisite(f.get("kpp"))
    counterparty.category = f.get("category") or None
    counterparty.phone = f.get("phone") or None
    counterparty.email = f.get("email") or None
    counterparty.address = f.get("address") or None
    counterparty.comment = f.get("comment") or None
    counterparty.contract_number = (f.get("contract_number") or "").strip() or None
    counterparty.contract_date = dt.date.fromisoformat(f["contract_date"]) if f.get("contract_date") else None
    counterparty.opening_balance = _parse_decimal(f.get("opening_balance"))
    opening_date = f.get("opening_balance_date")
    counterparty.opening_balance_date = dt.date.fromisoformat(opening_date) if opening_date else None
    counterparty.api_provider = _parse_api_provider(f.get("api_provider"))
    counterparty.balance_sync_interval_days = _parse_balance_sync_interval(f.get("balance_sync_interval_days"))
    prepaid = bool(f.get("prepaid"))
    if counterparty.prepaid and not prepaid and any(e.kind == ExpenseKind.INVOICE for e in counterparty.expenses):
        # Счёт на оплату без предоплаты не имеет смысла (у постоплатного всё
        # — начисления), а молча превратить счета в долг было бы хуже.
        database.db_session.rollback()
        flash(_("Нельзя снять «Предоплата» — у контрагента есть счета на оплату. Сначала переведите их в акты/УПД или удалите."), "danger")
        return redirect(url_for("counterparties.list_counterparties"))
    if prepaid != counterparty.prepaid:
        counterparty.prepaid = prepaid
        database.db_session.flush()
        reallocate_counterparty_expenses(counterparty)
    audit.record("counterparty.edit", f"Изменены данные контрагента: {counterparty.name}", entity_type="counterparty", entity_id=counterparty.id)
    database.db_session.commit()
    flash(_("Данные контрагента обновлены."), "success")
    return redirect(url_for("counterparties.list_counterparties"))


@bp.route("/<int:counterparty_id>/delete", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def delete(counterparty_id):
    counterparty = database.db_session.get(Counterparty, counterparty_id)
    if counterparty is None:
        abort(404)

    if counterparty.expenses or counterparty.payments:
        flash(_("Нельзя удалить контрагента — по нему есть записи о расходах или платежах."), "danger")
        return redirect(url_for("counterparties.list_counterparties"))

    if counterparty.api_provider != CounterpartyApiProvider.NONE:
        # Не проверяем api_credential напрямую — при смене провайдера на
        # NONE старая запись кредов намеренно не удаляется (см.
        # save_api_credential ниже, чтобы не терять введённые данные при
        # временном отключении интеграции), но раз провайдер уже "Не
        # используется", удалению контрагента это мешать не должно.
        flash(_("Нельзя удалить контрагента с настроенным API — сначала уберите API («Не используется») на карточке."), "danger")
        return redirect(url_for("counterparties.list_counterparties"))

    audit.record("counterparty.delete", f"Удалён контрагент: {counterparty.name}")
    database.db_session.delete(counterparty)
    database.db_session.commit()
    flash(_("Контрагент удалён."), "success")
    return redirect(url_for("counterparties.list_counterparties"))


@bp.route("/<int:counterparty_id>/api-credential", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def save_api_credential(counterparty_id):
    """Логин/секрет для API контрагента (SMS Aero, Beget и т.п., см.
    CounterpartyApiCredential) — единая точка настройки на карточке
    контрагента, независимо от провайдера. Пустой secret оставляет
    прежнее значение (не заставляем правление вводить его заново при
    правке одного лишь логина/подписи) — тот же приём, что у client_secret
    банка/App Secret eWeLink."""
    counterparty = database.db_session.get(Counterparty, counterparty_id)
    if counterparty is None:
        abort(404)
    if counterparty.api_provider == CounterpartyApiProvider.NONE:
        flash(_("Сначала выберите API в настройках контрагента."), "danger")
        return redirect(url_for("counterparties.detail", counterparty_id=counterparty_id))

    f = request.form
    if counterparty.api_provider == CounterpartyApiProvider.TNS_ENERGO_BUSINESS and not f.get("extra", "").strip():
        # Регион обязателен — без него не собрать адрес lk-b2b-<регион>.tns-e.ru.
        # Пример в подсказке формы ("yar") — только подсказка, не placeholder
        # со значением по умолчанию: раньше он лежал в HTML-атрибуте
        # placeholder и выглядел как "уже заполнено", из-за чего поле
        # оставляли пустым, думая, что оно само подставится при сохранении.
        flash(_("Для ТНС-Энерго Бизнес обязательно укажите регион (поддомен личного кабинета)."), "danger")
        return redirect(url_for("counterparties.detail", counterparty_id=counterparty_id))

    cred = counterparty.api_credential
    if cred is None:
        cred = CounterpartyApiCredential(counterparty_id=counterparty.id)
        database.db_session.add(cred)

    cred.login = f.get("login", "").strip() or None
    secret = f.get("secret", "").strip()
    if secret:
        cred.secret_encrypted = crypto.encrypt(secret)
    cred.extra = f.get("extra", "").strip() or None

    audit.record("counterparty_api.credential_save", f"Обновлены реквизиты API контрагента: {counterparty.name}", entity_type="counterparty", entity_id=counterparty.id)
    database.db_session.commit()
    flash(_("Настройки API сохранены."), "success")
    return redirect(url_for("counterparties.detail", counterparty_id=counterparty_id))


# ---------------------------------------------------------------------------
# Карточка контрагента: расходы, платежи, акты сверки
# ---------------------------------------------------------------------------

@bp.route("/<int:counterparty_id>")
@roles_required(RoleEnum.BOARD)
def detail(counterparty_id):
    counterparty = database.db_session.get(Counterparty, counterparty_id)
    if counterparty is None:
        abort(404)

    expenses = sorted(counterparty.expenses, key=lambda e: e.date, reverse=True)
    payments = sorted(counterparty.payments, key=lambda p: p.date, reverse=True)
    acts = sorted(counterparty.reconciliation_acts, key=lambda a: a.period_end, reverse=True)
    # Документы контрагента (Document.counterparty_id) — как проставленные
    # вручную в форме документа, так и автоматически при прикреплении файла
    # к расходу/платежу/акту сверки (см. _save_document выше).
    documents = sorted(counterparty.documents, key=lambda d: d.date, reverse=True)
    # Документы, прикреплённые к строкам расходов/платежей/актов сверки, — для
    # меню файла в ячейке «Документ» (просмотреть/скачать/заменить/удалить).
    file_docs = {d.id: d for d in documents}
    for e in expenses:
        file_docs.update((d.id, d) for d in e.documents)
    missing = ({p.document_id for p in payments if p.document_id}
               | {a.document_id for a in acts if a.document_id}) - file_docs.keys()
    if missing:
        file_docs.update((d.id, d) for d in database.db_session.query(Document).filter(Document.id.in_(missing)))
    bank_accounts = database.db_session.query(BankAccount).order_by(BankAccount.is_primary.desc(), BankAccount.bank_name).all()
    # Письма на бланке кооператива этому контрагенту (app/documents.py,
    # шаблоны «контрагент») и шаблоны, по которым их составить.
    letters = (database.db_session.query(IssuedDocument).filter_by(counterparty_id=counterparty.id)
               .order_by(IssuedDocument.issued_at.desc(), IssuedDocument.id.desc()).all())
    letter_templates = (database.db_session.query(DocumentTemplate)
                        .filter_by(recipient="contractor", is_archived=False)
                        .order_by(DocumentTemplate.sort_order, DocumentTemplate.name).all())

    expense_paid = {e.id: expense_paid_amount(e) for e in expenses}
    originals = [p for p in counterparty.payments if p.reverses_payment_id is None]
    last_payment = max(originals, key=lambda p: (p.date, p.id)) if originals else None
    last_payment_id = last_payment.id if last_payment else None

    # Строки выписки банка (списания), на которые ещё можно сослаться вместо
    # прикрепления скана платёжки — см. add_payment/resolve_statement_line
    # (accounting.py). Строка, уже привязанная к правящемуся сейчас платежу
    # (last_payment), тоже входит в список — иначе форма правки не смогла бы
    # показать текущий выбор как selected.
    referenceable_statement_lines = available_statement_lines(last_payment_id)

    # Баланс по нашим данным на конец периода каждого акта сверки — чтобы
    # видеть, сходится ли акт с тем, что в системе сейчас (задним числом
    # могли добавить/поправить расходы и платежи после подписания акта).
    act_ledger_balance = {a.id: counterparty_balance(counterparty, as_of=a.period_end) for a in acts}

    return render_template(
        "counterparties/detail.html",
        counterparty=counterparty,
        balance=counterparty_balance(counterparty),
        amount_to_pay=counterparty_amount_to_pay(counterparty),
        unbilled_usage=counterparty_unbilled_usage(counterparty),
        # История баланса расчётов — новые сверху, как остальные таблицы карточки.
        ledger=list(reversed(counterparty_ledger(counterparty))),
        act_ledger_balance=act_ledger_balance,
        expense_kinds=ExpenseKind,
        invoices=[e for e in expenses if e.kind == ExpenseKind.INVOICE],
        charges=[e for e in expenses if e.kind == ExpenseKind.CHARGE],
        expenses=expenses,
        payments=payments,
        acts=acts,
        documents=documents,
        file_docs=file_docs,
        letters=letters,
        letter_templates=letter_templates,
        doc_types=DocumentType,
        bank_accounts=bank_accounts,
        expense_paid=expense_paid,
        last_payment_id=last_payment_id,
        referenceable_statement_lines=referenceable_statement_lines,
        today=dt.date.today(),
        persons=database.db_session.query(Person).filter(Person.is_archived.is_(False)).order_by(Person.full_name).all(),
        pay_modes=_pay_modes(expenses),
    )


def _pay_modes(expenses) -> dict:
    """Как оплачена каждая трата не через банк (year_report.expense_payment_mode)."""
    from .year_report import expense_payment_mode
    return {e.id: expense_payment_mode(e) for e in expenses}


@bp.route("/<int:counterparty_id>/expenses/new", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def add_expense(counterparty_id):
    counterparty = database.db_session.get(Counterparty, counterparty_id)
    if counterparty is None:
        abort(404)

    f = request.form
    expense_date = dt.date.fromisoformat(f["date"])
    expense_amount = parse_decimal(f["amount"])
    kind = _parse_expense_kind(counterparty, f.get("kind"))
    expense = Expense(
        counterparty_id=counterparty.id,
        date=expense_date,
        amount=expense_amount,
        category=f.get("category") or None,
        description=f.get("description") or None,
        kind=kind,
    )
    database.db_session.add(expense)
    database.db_session.flush()
    default_title, doc_type = _expense_document_args(counterparty, kind)
    _save_expense_documents(
        "document_file", "document_title", default_title, counterparty, expense, doc_type,
    )
    reallocate_counterparty_expenses(counterparty)
    label = "Счёт на оплату" if kind == ExpenseKind.INVOICE else "Расход"
    audit.record(
        "expense.create", entity_type="counterparty", entity_id=counterparty.id,
        summary=f"{label} {audit.format_amount(expense_amount)} — {counterparty.name}, "
                f"{audit.format_date(expense_date)}",
    )
    database.db_session.commit()
    flash(_("Счёт на оплату добавлен.") if kind == ExpenseKind.INVOICE else _("Расход добавлен."), "success")
    return redirect(url_for("counterparties.detail", counterparty_id=counterparty.id))


@bp.route("/<int:counterparty_id>/expenses/<int:expense_id>/edit", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def edit_expense(counterparty_id, expense_id):
    """
    Правка расхода — в отличие от платежей (см. edit_payment), разрешена
    для ЛЮБОГО расхода, не только последнего: Expense не трогает баланс
    банковского счёта (в отличие от CounterpartyPayment), а разнесение
    платежей по расходам (reallocate_counterparty_expenses) полностью
    идемпотентно и пересчитывается заново при любом изменении — задним
    числом переписывать здесь нечего, в отличие от платежей, где правка
    затрагивает уже списанный баланс счёта.

    Новые файлы (если выбраны) ДОБАВЛЯЮТСЯ к уже прикреплённым документам
    расхода (см. _save_expense_documents), не заменяют их — у каждого
    документа уже есть свои изменить/удалить в разделе «Документы» ниже.
    """
    counterparty = database.db_session.get(Counterparty, counterparty_id)
    expense = database.db_session.get(Expense, expense_id)
    if counterparty is None or expense is None or expense.counterparty_id != counterparty.id:
        abort(404)
    if expense is not None and gifts.is_gift_expense(expense):
        flash(_("Это подарок в счёт взносов — отменяется на лицевом счёте члена («Отменить подарок»)."), "danger")
        return redirect(url_for("counterparties.detail", counterparty_id=counterparty_id))

    f = request.form
    from .year_report import change_expense_payment_mode, expense_payment_mode
    mode_before = expense_payment_mode(expense)
    expense.date = dt.date.fromisoformat(f["date"])
    expense.amount = parse_decimal(f["amount"])
    expense.category = f.get("category") or None
    expense.description = f.get("description") or None
    default_title, doc_type = _expense_document_args(counterparty, expense.kind)
    _save_expense_documents(
        "document_file", "document_title", default_title, counterparty, expense, doc_type,
    )
    database.db_session.flush()
    # Сумма/дата наличной траты — и её собственная оплата «не через банк»
    # (одна трата на платёж), иначе оплата разошлась бы с расходом.
    booked = expense.booked_payment
    if (mode_before == "cash" and booked is not None and booked.bank_account_id is None
            and booked.bank_statement_line_id is None
            and database.db_session.query(Expense).filter(Expense.booked_payment_id == booked.id).count() == 1):
        booked.amount, booked.date = expense.amount, expense.date
    reallocate_counterparty_expenses(counterparty)
    # Человек (кому начислено / выплачено, кто платил за свой счёт) и, у
    # трат не через банк, — за чей счёт оплачено.
    if "person_id" in f:
        person_id = f.get("person_id", type=int)
        person = database.db_session.get(Person, person_id) if person_id else None
        mode = f.get("pay_mode") if mode_before is not None else None
        if mode and (mode != mode_before or (mode != "cash" and person is not None and person.id != expense.person_id)):
            try:
                target = change_expense_payment_mode(expense, mode, person)
            except ValueError as exc:
                database.db_session.rollback()
                flash(str(exc), "danger")
                return redirect(url_for("counterparties.detail", counterparty_id=counterparty.id))
            if target.id != counterparty.id:
                audit.record(
                    "expense.edit", entity_type="counterparty", entity_id=target.id,
                    summary=f"Расход #{expense.id} {audit.format_amount(expense.amount)} перенесён: "
                            f"{counterparty.name} → {target.name}",
                )
                database.db_session.commit()
                # Остаёмся на этой странице (форма — AJAX, страница просто
                # обновится без расхода), а куда он переехал — во всплывающем
                # уведомлении со ссылкой: переход и «Назад» вернули бы
                # закэшированную копию с открытой формой.
                flash(Markup('{} <a class="link-light fw-semibold" href="{}">{}</a>').format(
                    _("Расход перенесён к контрагенту «{name}».", name=target.name),
                    url_for("counterparties.detail", counterparty_id=target.id), _("Открыть")), "toast-success")
                return redirect(url_for("counterparties.detail", counterparty_id=counterparty.id))
        else:
            expense.person_id = person.id if person else None
    audit.record(
        "expense.edit", entity_type="counterparty", entity_id=counterparty.id,
        summary=f"Изменён расход #{expense.id} — {counterparty.name}, "
                f"новая сумма {audit.format_amount(expense.amount)}",
    )
    database.db_session.commit()
    flash(_("Расход изменён."), "success")
    return redirect(url_for("counterparties.detail", counterparty_id=counterparty.id))


@bp.route("/<int:counterparty_id>/expenses/<int:expense_id>/delete", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def delete_expense(counterparty_id, expense_id):
    """Удаление счёта/акта/расхода вместе с прикреплёнными файлами (они
    загружались этой же формой и без записи не нужны). Платежи остаются и
    переразносятся заново. Расход за электроэнергию удаляется только вместе
    с показанием счётчика (power.delete_reading) — иначе показание осталось
    бы с суммой, которой нет в расчётах с поставщиком."""
    counterparty = database.db_session.get(Counterparty, counterparty_id)
    expense = database.db_session.get(Expense, expense_id)
    if counterparty is None or expense is None or expense.counterparty_id != counterparty.id:
        abort(404)
    if expense is not None and gifts.is_gift_expense(expense):
        flash(_("Это подарок в счёт взносов — отменяется на лицевом счёте члена («Отменить подарок»)."), "danger")
        return redirect(url_for("counterparties.detail", counterparty_id=counterparty_id))
    if database.db_session.query(MasterMeterReading).filter_by(expense_id=expense.id).first() is not None:
        flash(_("Этот расход создан показанием общего счётчика — удалите показание на странице электроэнергии."), "danger")
        return redirect(url_for("counterparties.detail", counterparty_id=counterparty.id))

    label = "Счёт на оплату" if expense.kind == ExpenseKind.INVOICE else "Расход"
    summary = (f"Удалён: {label} {audit.format_amount(expense.amount)} от "
               f"{audit.format_date(expense.date)} — {counterparty.name}")
    for doc in list(expense.documents):
        _delete_document_with_file(doc)
    database.db_session.delete(expense)
    database.db_session.flush()
    reallocate_counterparty_expenses(counterparty)
    audit.record("expense.delete", entity_type="counterparty", entity_id=counterparty.id, summary=summary)
    database.db_session.commit()
    flash(_("Счёт на оплату удалён.") if label == "Счёт на оплату" else _("Расход удалён."), "success")
    return redirect(url_for("counterparties.detail", counterparty_id=counterparty.id))


@bp.route("/<int:counterparty_id>/expenses/<int:expense_id>/move", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def move_expense(counterparty_id, expense_id):
    """Перенос записи между таблицами «Счета на оплату» и «Акты / УПД» у
    контрагента на предоплате — вид меняется только так, явным действием, а
    не полем формы (вид задаёт таблица, в которую запись добавили). Нужен,
    если внесли не в ту таблицу, и для счетов, внесённых начислениями ещё до
    включения предоплаты. Тип прикреплённых документов меняется вместе с
    видом (_sync_expense_document_types)."""
    counterparty = database.db_session.get(Counterparty, counterparty_id)
    expense = database.db_session.get(Expense, expense_id)
    if counterparty is None or expense is None or expense.counterparty_id != counterparty.id:
        abort(404)
    if expense is not None and gifts.is_gift_expense(expense):
        flash(_("Это подарок в счёт взносов — отменяется на лицевом счёте члена («Отменить подарок»)."), "danger")
        return redirect(url_for("counterparties.detail", counterparty_id=counterparty_id))
    if not counterparty.prepaid:
        abort(400)

    expense.kind = ExpenseKind.CHARGE if expense.kind == ExpenseKind.INVOICE else ExpenseKind.INVOICE
    _sync_expense_document_types(expense)
    database.db_session.flush()
    reallocate_counterparty_expenses(counterparty)
    target = "счета на оплату" if expense.kind == ExpenseKind.INVOICE else "акты/УПД"
    audit.record(
        "expense.move", entity_type="counterparty", entity_id=counterparty.id,
        summary=f"Расход #{expense.id} ({audit.format_amount(expense.amount)}) перенесён в {target} — {counterparty.name}",
    )
    database.db_session.commit()
    flash(_("Перенесено в счета на оплату.") if expense.kind == ExpenseKind.INVOICE else _("Перенесено в акты / УПД."), "success")
    return redirect(url_for("counterparties.detail", counterparty_id=counterparty.id))


@bp.route("/<int:counterparty_id>/payments/new", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def add_payment(counterparty_id):
    counterparty = database.db_session.get(Counterparty, counterparty_id)
    if counterparty is None:
        abort(404)

    f = request.form
    amount_raw = (f.get("amount") or "").strip()
    if amount_raw:
        amount = parse_decimal(amount_raw)
    else:
        # Пустое поле — закрыть текущий долг полностью (см. placeholder в
        # форме, показывающий именно эту сумму); если долга нет, пустое
        # поле ничего не означает — сумму нужно указать явно. Тот же приём,
        # что и у finance.add_member_payment.
        # У контрагента на предоплате «долг» — это неоплаченные счета.
        amount = counterparty_amount_to_pay(counterparty)
        if amount <= 0:
            flash(_("Укажите сумму платежа — задолженности перед контрагентом нет, чтобы закрыть её пустым полем."), "danger")
            return redirect(url_for("counterparties.detail", counterparty_id=counterparty.id))
    if amount <= 0:
        flash(_("Сумма платежа должна быть больше нуля."), "danger")
        return redirect(url_for("counterparties.detail", counterparty_id=counterparty.id))

    statement_line, error = resolve_statement_line(f)
    if error:
        flash(error, "danger")
        return redirect(url_for("counterparties.detail", counterparty_id=counterparty.id))

    payment_date = dt.date.fromisoformat(f["date"])
    bank_account_id = f.get("bank_account_id")
    bank_account = database.db_session.get(BankAccount, int(bank_account_id)) if bank_account_id else None
    document_id = _save_document(
        "document_file", "document_title",
        _("Платёжный документ — {name}", name=counterparty.name), counterparty,
    )
    pay_counterparty(
        counterparty=counterparty,
        date=payment_date,
        amount=amount,
        bank_account=bank_account,
        document_id=document_id,
        comment=f.get("comment") or None,
        adjust_balance=bool(f.get("adjust_balance")),
        bank_statement_line_id=statement_line.id if statement_line else None,
    )
    audit.record(
        "counterparty_payment.create", entity_type="counterparty", entity_id=counterparty.id,
        summary=f"Платёж контрагенту {audit.format_amount(amount)} — {counterparty.name}, "
                f"{audit.format_date(payment_date)}",
    )
    database.db_session.commit()
    flash(_("Платёж добавлен."), "success")
    return redirect(url_for("counterparties.detail", counterparty_id=counterparty.id))


@bp.route("/<int:counterparty_id>/payments/<int:payment_id>/edit", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def edit_payment(counterparty_id, payment_id):
    """
    Полная правка (сумма/счёт списания/документ) — только для последнего
    (по дате, среди не-сторно) платежа контрагента, т.к. это трогает уже
    списанный баланс банковского счёта и последующие сверки. Для более
    ранних платежей — облегчённая правка ниже: только дата/комментарий, без
    влияния на баланс (см. accounting.edit_counterparty_payment_details).
    В обоих случаях платёж не должен быть отменяющей проводкой и не должен
    быть уже сторнирован — для этого есть сторно (см. reverse_payment).
    """
    counterparty = database.db_session.get(Counterparty, counterparty_id)
    payment = database.db_session.get(CounterpartyPayment, payment_id)
    if counterparty is None or payment is None or payment.counterparty_id != counterparty.id:
        abort(404)
    if payment is not None and gifts.is_gift_settlement(payment):
        flash(_("Это зачёт подарка в счёт взносов — отменяется на лицевом счёте члена («Отменить подарок»)."), "danger")
        return redirect(url_for("counterparties.detail", counterparty_id=counterparty_id))
    if offsets.is_offset_settlement(payment):
        flash(_("Это зачёт встречных требований — отменяется целиком («Отменить зачёт»)."), "danger")
        return redirect(url_for("counterparties.detail", counterparty_id=counterparty_id))
    if payment.reverses_payment_id is not None:
        flash(_("Это отменяющая проводка (сторно) — её нельзя редактировать."), "danger")
        return redirect(url_for("counterparties.detail", counterparty_id=counterparty.id))
    if payment.reversed_by:
        flash(_("Этот платёж уже сторнирован — редактировать его нельзя."), "danger")
        return redirect(url_for("counterparties.detail", counterparty_id=counterparty.id))

    originals = [p for p in counterparty.payments if p.reverses_payment_id is None]
    last_payment = max(originals, key=lambda p: (p.date, p.id)) if originals else None
    is_last = last_payment is not None and payment.id == last_payment.id

    f = request.form

    if not is_last:
        # Не последний платёж — сумму/счёт списания/документ не трогаем
        # (уже могли повлиять на баланс счёта и последующие операции),
        # только дата и комментарий.
        edit_counterparty_payment_details(
            payment=payment, date=dt.date.fromisoformat(f["date"]), comment=f.get("comment") or None,
        )
        audit.record(
            "counterparty_payment.edit", entity_type="counterparty_payment", entity_id=payment.id,
            summary=f"Изменены дата/комментарий платежа контрагенту #{payment.id} — {counterparty.name}",
        )
        database.db_session.commit()
        flash(_("Платёж изменён."), "success")
        return redirect(url_for("counterparties.detail", counterparty_id=counterparty.id))

    statement_line, error = resolve_statement_line(f, exclude_payment_id=payment.id)
    if error:
        flash(error, "danger")
        return redirect(url_for("counterparties.detail", counterparty_id=counterparty.id))

    edited_amount = parse_decimal(f["amount"])
    bank_account_id = f.get("bank_account_id")
    bank_account = database.db_session.get(BankAccount, int(bank_account_id)) if bank_account_id else None
    document_id = _save_document(
        "document_file", "document_title",
        _("Платёжный документ — {name}", name=counterparty.name), counterparty,
    )
    edit_counterparty_payment(
        payment=payment,
        date=dt.date.fromisoformat(f["date"]),
        amount=edited_amount,
        bank_account=bank_account,
        document_id=document_id,
        clear_document=bool(f.get("remove_document")),
        comment=f.get("comment") or None,
        adjust_balance=bool(f.get("adjust_balance")),
        bank_statement_line_id=statement_line.id if statement_line else None,
    )
    audit.record(
        "counterparty_payment.edit", entity_type="counterparty_payment", entity_id=payment.id,
        summary=f"Изменён платёж контрагенту #{payment.id} — {counterparty.name}, "
                f"новая сумма {audit.format_amount(edited_amount)}",
    )
    database.db_session.commit()
    flash(_("Платёж изменён."), "success")
    return redirect(url_for("counterparties.detail", counterparty_id=counterparty.id))


@bp.route("/<int:counterparty_id>/payments/<int:payment_id>/reverse", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def reverse_payment(counterparty_id, payment_id):
    """
    Отменяющая проводка (сторно) — для платежа, который реально ушёл в
    банк с ошибкой в реквизитах/организации, а потом вернулся. В отличие
    от правки, разрешена для ЛЮБОГО платежа (не только последнего) — ведь
    возврат могут обнаружить не сразу, а сам факт «платёж уходил» должен
    остаться в истории.
    """
    counterparty = database.db_session.get(Counterparty, counterparty_id)
    payment = database.db_session.get(CounterpartyPayment, payment_id)
    if counterparty is None or payment is None or payment.counterparty_id != counterparty.id:
        abort(404)
    if payment is not None and gifts.is_gift_settlement(payment):
        flash(_("Это зачёт подарка в счёт взносов — отменяется на лицевом счёте члена («Отменить подарок»)."), "danger")
        return redirect(url_for("counterparties.detail", counterparty_id=counterparty_id))
    if offsets.is_offset_settlement(payment):
        flash(_("Это зачёт встречных требований — отменяется целиком («Отменить зачёт»)."), "danger")
        return redirect(url_for("counterparties.detail", counterparty_id=counterparty_id))
    if payment.reverses_payment_id is not None:
        flash(_("Это уже отменяющая проводка (сторно) — сторнировать сторно нельзя."), "danger")
        return redirect(url_for("counterparties.detail", counterparty_id=counterparty.id))
    if payment.reversed_by:
        flash(_("Этот платёж уже сторнирован."), "danger")
        return redirect(url_for("counterparties.detail", counterparty_id=counterparty.id))

    f = request.form
    reverse_date = dt.date.fromisoformat(f["date"]) if f.get("date") else dt.date.today()
    reverse_counterparty_payment(
        payment=payment,
        date=reverse_date,
        comment=f.get("comment") or None,
    )
    audit.record(
        "counterparty_payment.reverse", entity_type="counterparty_payment", entity_id=payment.id,
        summary=f"Сторно платежа #{payment.id} — {counterparty.name}, дата сторно {audit.format_date(reverse_date)}",
    )
    database.db_session.commit()
    flash(_("Отменяющая проводка добавлена."), "success")
    return redirect(url_for("counterparties.detail", counterparty_id=counterparty.id))


@bp.route("/<int:counterparty_id>/payments/<int:payment_id>/delete-reversal", methods=["POST"])
@roles_required(RoleEnum.CHAIRMAN)
def delete_reversal(counterparty_id, payment_id):
    """
    Удаление сторно-проводки, внесённой по ошибке (не тот платёж, не та
    дата и т.п.) — возвращает исходный платёж в действующее состояние.
    Сам исходный платёж не трогается и остаётся в истории. Только
    председатель — как и удаление обычного платежа (finance.
    delete_member_payment), это более необратимое действие, чем сторно
    (которое как раз доступно всему правлению).
    """
    counterparty = database.db_session.get(Counterparty, counterparty_id)
    reversal = database.db_session.get(CounterpartyPayment, payment_id)
    if counterparty is None or reversal is None or reversal.counterparty_id != counterparty.id:
        abort(404)
    if reversal.reverses_payment_id is None:
        flash(_("Это не сторно-проводка — её нельзя удалить этой кнопкой."), "danger")
        return redirect(url_for("counterparties.detail", counterparty_id=counterparty.id))

    audit.record(
        "counterparty_payment.delete_reversal", entity_type="counterparty", entity_id=counterparty.id,
        summary=f"Удалено сторно платежа #{reversal.reverses_payment_id} — {counterparty.name}, "
                f"{audit.format_amount(-reversal.amount)}",
    )
    delete_counterparty_payment_reversal(reversal)
    database.db_session.commit()
    flash(_("Сторно удалено — исходный платёж снова действует."), "success")
    return redirect(url_for("counterparties.detail", counterparty_id=counterparty.id))


@bp.route("/<int:counterparty_id>/balance")
@roles_required(RoleEnum.BOARD)
def balance_as_of(counterparty_id):
    """Баланс расчётов на дату (?as_of=YYYY-MM-DD) — подставляется в поле
    «Наш баланс» формы акта сверки при смене даты окончания периода."""
    counterparty = database.db_session.get(Counterparty, counterparty_id)
    if counterparty is None:
        abort(404)
    try:
        as_of = dt.date.fromisoformat(request.args.get("as_of", ""))
    except ValueError:
        abort(400)
    return jsonify(balance=str(counterparty_balance(counterparty, as_of=as_of)))


@bp.route("/<int:counterparty_id>/reconciliation/new", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def add_reconciliation_act(counterparty_id):
    counterparty = database.db_session.get(Counterparty, counterparty_id)
    if counterparty is None:
        abort(404)

    f = request.form
    document_id = _save_document(
        "document_file", "document_title",
        _("Акт сверки — {name}", name=counterparty.name), counterparty,
    )
    database.db_session.add(ReconciliationAct(
        counterparty_id=counterparty.id,
        period_start=dt.date.fromisoformat(f["period_start"]),
        period_end=dt.date.fromisoformat(f["period_end"]),
        our_balance=(
            _parse_decimal(f.get("our_balance")) if f.get("our_balance")
            else counterparty_balance(counterparty, as_of=dt.date.fromisoformat(f["period_end"]))
        ),
        counterparty_balance=_parse_decimal(f.get("counterparty_balance")),
        document_id=document_id,
        comment=f.get("comment") or None,
    ))
    audit.record(
        "reconciliation_act.create",
        f"Добавлен акт сверки с {counterparty.name} за {audit.format_date(dt.date.fromisoformat(f['period_start']))}"
        f"—{audit.format_date(dt.date.fromisoformat(f['period_end']))}",
        entity_type="counterparty", entity_id=counterparty.id,
    )
    database.db_session.commit()
    flash(_("Акт сверки добавлен."), "success")
    return redirect(url_for("counterparties.detail", counterparty_id=counterparty.id))


@bp.route("/<int:counterparty_id>/reconciliation/<int:act_id>/delete", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def delete_reconciliation_act(counterparty_id, act_id):
    """Акт сверки — информационная запись, удаляется вместе со сканом."""
    counterparty = database.db_session.get(Counterparty, counterparty_id)
    act = database.db_session.get(ReconciliationAct, act_id)
    if counterparty is None or act is None or act.counterparty_id != counterparty.id:
        abort(404)
    if act.document_id:
        doc = database.db_session.get(Document, act.document_id)
        if doc is not None:
            _delete_document_with_file(doc)
    audit.record(
        "reconciliation_act.delete",
        f"Удалён акт сверки с {counterparty.name} за {audit.format_date(act.period_start)}"
        f"—{audit.format_date(act.period_end)}",
        entity_type="counterparty", entity_id=counterparty.id,
    )
    database.db_session.delete(act)
    database.db_session.commit()
    flash(_("Акт сверки удалён."), "success")
    return redirect(url_for("counterparties.detail", counterparty_id=counterparty.id))


# ---------------------------------------------------------------------------
# Документы контрагента (не связанные с конкретным расходом/платежом/актом
# сверки — те получают документ через _save_document выше). Форма — тот же
# набор полей, что в общем списке документов (cooperative/_document_fields.html,
# без поля «Контрагент» — он и так фиксирован страницей).
# ---------------------------------------------------------------------------

@bp.route("/<int:counterparty_id>/documents/new", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def add_document(counterparty_id):
    counterparty = database.db_session.get(Counterparty, counterparty_id)
    if counterparty is None:
        abort(404)

    f = request.form
    file_storage = request.files.get("file")
    file_path = save_upload(file_storage, current_app.config["UPLOAD_FOLDER"])

    database.db_session.add(Document(
        doc_type=DocumentType(f["doc_type"]),
        number=f.get("number") or None,
        date=dt.date.fromisoformat(f["date"]),
        title=f["title"],
        file_path=file_path,
        file_name=secure_filename(file_storage.filename) if file_storage and file_storage.filename else None,
        comment=f.get("comment") or None,
        is_internal=True,  # документы по расчётам с контрагентом — только для правления, без выбора (см. _document_fields.html)
        counterparty_id=counterparty.id,
    ))
    audit.record("document.create", f"Добавлен документ контрагента {counterparty.name}: {f['title']}", entity_type="counterparty", entity_id=counterparty.id)
    database.db_session.commit()
    flash(_("Документ сохранён."), "success")
    return redirect(url_for("counterparties.detail", counterparty_id=counterparty.id))
