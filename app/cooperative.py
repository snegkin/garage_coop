import datetime as dt
import os
from decimal import Decimal

from flask import Blueprint, render_template, request, redirect, url_for, flash, abort, send_file, current_app, g
from werkzeug.utils import secure_filename

from . import database
from . import audit
from . import coop_contacts
from . import notifications
from . import pay_to
from .i18n import translate as _, parse_optional_decimal as _parse_decimal
from .auth import login_required, roles_required
from .models import Cooperative, BankAccount, BankApiProvider, RoleEnum, Document, DocumentType, Person, Counterparty, PostalDispatch
from .accounting import (
    bank_accounts_with_history, compact_requisite, cooperative_balance, get_primary_bank_account, tidy_account_number,
)
from .uploads import save_upload, inline_viewable
from .permissions import is_board

bp = Blueprint("cooperative", __name__, url_prefix="/cooperative")


# Значок по центру QR-кода — по домену адреса: (иконка Bootstrap Icons или
# текст плашки, цвет). VK, MAX и OK в Bootstrap Icons нет — для них плашка
# с названием в фирменном цвете. Неизвестный сайт — значок ссылки.
_SOCIAL_ICONS = (
    (("t.me", "telegram.me", "telegram.org"), {"bi": "telegram", "color": "#229ED9"}),
    (("vk.com", "vk.ru", "vk.me"), {"text": "VK", "color": "#0077FF"}),
    (("max.ru",), {"text": "MAX", "color": "#7A3CF0"}),
    (("ok.ru",), {"text": "OK", "color": "#EE8208"}),
    (("wa.me", "whatsapp.com"), {"bi": "whatsapp", "color": "#25D366"}),
    (("youtube.com", "youtu.be"), {"bi": "youtube", "color": "#FF0000"}),
)
_DEFAULT_ICON = {"bi": "link-45deg", "color": "#6c757d"}


def _social_icon(href: str) -> dict:
    host = href.split("://", 1)[-1].split("/", 1)[0].split(":", 1)[0].lower()
    for domains, icon in _SOCIAL_ICONS:
        if any(host == d or host.endswith("." + d) for d in domains):
            return icon
    return _DEFAULT_ICON


def social_link_items(text: str | None) -> list[dict]:
    """Строки поля «Группы в соцсетях и мессенджерах» для показа: по строке
    «Telegram: https://t.me/…» — текст до адреса, сам адрес ссылкой (как
    написан), после него, и QR-код адреса (SVG data URI) — навести телефон
    и сразу открыть группу; по центру кода — значок мессенджера (_social_icon),
    поэтому коррекция ошибок максимальная (H — до 30 % площади). Строка без
    адреса — просто текст, без QR."""
    import segno
    from .chat_markup import find_url
    items = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        found = find_url(line)
        if found is None:
            items.append({"before": line, "url_text": None, "after": "", "href": None, "label": line, "qr": None, "icon": None})
            continue
        start, end, href, display = found
        before = line[:start]
        label = before.strip().rstrip(":—–-").strip() or display.split("://", 1)[-1]
        items.append({
            "before": before, "url_text": line[start:end], "after": line[end:], "href": href, "label": label,
            "qr": segno.make(href, error="h").svg_data_uri(scale=4, border=2, dark="black", light="white"),
            "icon": _social_icon(href),
        })
    return items


@bp.route("/")
def view():
    """Информация о кооперативе. Без входа — открытые сведения: наименование,
    ИНН/КПП/ОГРН, юридический адрес, контакты, сайт, группы и расчётный счёт;
    без баланса, комментария, площадей и кадастровых данных, документов.
    Почтовый адрес на странице не показывается никому — он нужен только
    для писем в госорганы."""
    coop = database.db_session.query(Cooperative).first()
    from .documents import public_templates
    public_blanks = public_templates()
    if g.user is None:
        # Гостю — только документы, отмеченные «виден без входа» (устав).
        public_docs = (
            database.db_session.query(Document)
            .filter(Document.is_public.is_(True), Document.is_internal.is_(False), Document.counterparty_id.is_(None))
            .order_by(Document.date.desc())
            .all()
        )
        return render_template("cooperative/view.html", coop=coop, public=True, docs=public_docs, chairman=None,
                               primary_account=get_primary_bank_account(), coop_balance=None, doc_types=DocumentType,
                               all_counterparties=[], public_blanks=public_blanks,
                               social_links=social_link_items(coop.social_links if coop else None))
    # Загружаем документы — рядовые участники видят только не-внутренние.
    # Документы, привязанные к контрагенту (Document.counterparty_id), сюда
    # не попадают — они показываются в карточке соответствующего контрагента
    # (см. counterparties.detail), чтобы не дублировать список в двух местах.
    # По той же причине нет и PDF сформированных заказных писем
    # (PostalDispatch.document_id) — они в разделе «Письма» (postal_letters).
    from .permissions import is_board
    letter_document_ids = (
        database.db_session.query(PostalDispatch.document_id).filter(PostalDispatch.document_id.is_not(None))
    )
    query = (
        database.db_session.query(Document)
        .filter(Document.counterparty_id.is_(None), Document.id.not_in(letter_document_ids))
        .order_by(Document.date.desc())
    )
    if not is_board():
        query = query.filter(Document.is_internal.is_(False))
    docs = query.all()
    chairman = database.db_session.query(Person).filter(Person.is_chairman.is_(True)).first()
    # Контрагент у документа — поле для правления в форме нового/редактируемого
    # документа (чтобы сразу привязать документ к контрагенту и убрать его
    # из этого списка); рядовым участникам эта справочная информация не показывается.
    all_counterparties = database.db_session.query(Counterparty).order_by(Counterparty.name).all() if is_board() else []
    return render_template(
        "cooperative/view.html", coop=coop, public=False, public_blanks=public_blanks,
        coop_balance=cooperative_balance() if is_board() else None,
        primary_account=get_primary_bank_account(),
        docs=docs, doc_types=DocumentType, chairman=chairman, all_counterparties=all_counterparties,
        social_links=social_link_items(coop.social_links if coop else None),
    )


@bp.route("/edit", methods=["GET", "POST"])
@roles_required(RoleEnum.CHAIRMAN)
def edit():
    coop = database.db_session.query(Cooperative).first()
    if coop is None:
        coop = Cooperative(full_name="", inn="", kpp="", ogrn="")
        database.db_session.add(coop)

    if request.method == "POST":
        f = request.form
        coop.full_name = f["full_name"]
        coop.short_name = f.get("short_name") or None
        coop.inn = compact_requisite(f.get("inn")) or ""
        coop.kpp = compact_requisite(f.get("kpp")) or ""
        coop.ogrn = compact_requisite(f.get("ogrn")) or ""
        coop.legal_address = f.get("legal_address") or None
        coop.postal_address = f.get("postal_address") or None
        coop.email = f.get("email") or None
        coop.website = f.get("website") or None
        coop.domain_alias = (f.get("domain_alias") or "").strip() or None
        coop.site_display = f.get("site_display") if f.get("site_display") in coop_contacts.DISPLAY_CHOICES else "main"
        coop.email_display = f.get("email_display") if f.get("email_display") in coop_contacts.DISPLAY_CHOICES else "main"
        coop.phone = (f.get("phone") or "").strip() or None
        coop.social_links = (f.get("social_links") or "").strip() or None
        reg_date = f.get("registration_date")
        coop.registration_date = dt.date.fromisoformat(reg_date) if reg_date else None
        coop.total_area = _parse_decimal(f.get("total_area"))
        coop.common_area = _parse_decimal(f.get("common_area"))
        coop.cadastral_area = _parse_decimal(f.get("cadastral_area"))
        coop.cadastral_value = _parse_decimal(f.get("cadastral_value"))
        coop.standard_garage_land_area = _parse_decimal(f.get("standard_garage_land_area")) or Decimal("30")
        coop.land_tax_rate_percent = _parse_decimal(f.get("land_tax_rate_percent")) or Decimal("1.5")
        coop.dues_due_day = int(f["dues_due_day"]) if f.get("dues_due_day") else None
        coop.dues_due_month = int(f["dues_due_month"]) if f.get("dues_due_month") else None
        coop.comment = f.get("comment") or None
        voting_mode_changed = coop.one_member_one_vote != bool(f.get("one_member_one_vote"))
        coop.one_member_one_vote = bool(f.get("one_member_one_vote"))
        payment_method = f.get("payment_method")
        payment_method_changed = payment_method in pay_to.PAYMENT_METHODS and payment_method != coop.payment_method
        if payment_method_changed:
            coop.payment_method = payment_method
        audit.record(
            "cooperative.settings_edit",
            f"Изменены реквизиты/настройки кооператива: ставка налога — {coop.land_tax_rate_percent}%"
            + ((", голосования: " + ("один член — один голос" if coop.one_member_one_vote else "по долям владения"))
               if voting_mode_changed else "")
            + (f", приём платежей: {pay_to.PAYMENT_METHODS[coop.payment_method]}" if payment_method_changed else ""),
        )
        database.db_session.commit()
        flash(_("Информация о кооперативе сохранена."), "success")
        return redirect(url_for("cooperative.view"))

    own_person = database.db_session.get(Person, g.user.person_id) if g.user.person_id else None
    return render_template("cooperative/form.html", coop=coop, own_person=own_person, today=dt.date.today(),
                           payment_methods=pay_to.PAYMENT_METHODS)


# ---------------------------------------------------------------------------
# Расчётные счета (может быть несколько, в одном или разных банках)
# ---------------------------------------------------------------------------

def _fee_percent_label(percent: Decimal | None) -> str:
    return f"{percent}%" if percent is not None else "—"


@bp.route("/bank-accounts/new", methods=["POST"])
@roles_required(RoleEnum.CHAIRMAN)
def create_bank_account():
    f = request.form
    is_primary = bool(f.get("is_primary"))
    if is_primary:
        database.db_session.query(BankAccount).update({"is_primary": False})

    try:
        api_provider = BankApiProvider(f.get("api_provider", "none"))
    except ValueError:
        abort(400)

    database.db_session.add(BankAccount(
        bank_name=f["bank_name"],
        bik=compact_requisite(f.get("bik")),
        checking_account=tidy_account_number(f["checking_account"]) or "",
        correspondent_account=tidy_account_number(f.get("correspondent_account")),
        is_primary=is_primary,
        comment=f.get("comment") or None,
        balance=_parse_decimal(f.get("balance")),
        balance_updated_at=dt.date.fromisoformat(f["balance_updated_at"]) if f.get("balance_updated_at") else None,
        api_provider=api_provider,
        bank_fee_percent=_parse_decimal(f.get("bank_fee_percent")),
    ))
    audit.record(
        "bank_account.create",
        f"Добавлен расчётный счёт: {f['bank_name']}, {f['checking_account']}, "
        f"комиссия банка — {_fee_percent_label(_parse_decimal(f.get('bank_fee_percent')))}",
    )
    database.db_session.commit()
    flash(_("Расчётный счёт добавлен."), "success")
    return redirect(url_for("finance.bank_accounts"))


@bp.route("/bank-accounts/<int:account_id>/edit", methods=["POST"])
@roles_required(RoleEnum.CHAIRMAN)
def edit_bank_account(account_id):
    account = database.db_session.get(BankAccount, account_id)
    if account is None:
        abort(404)

    f = request.form
    is_primary = bool(f.get("is_primary")) and not account.is_archived  # архивный — не основной
    if is_primary and not account.is_primary:
        database.db_session.query(BankAccount).filter(BankAccount.id != account.id).update({"is_primary": False})

    account.bank_name = f["bank_name"]
    account.bik = compact_requisite(f.get("bik"))
    account.checking_account = tidy_account_number(f["checking_account"]) or ""
    account.correspondent_account = tidy_account_number(f.get("correspondent_account"))
    account.is_primary = is_primary
    account.comment = f.get("comment") or None
    account.balance = _parse_decimal(f.get("balance"))
    account.balance_updated_at = dt.date.fromisoformat(f["balance_updated_at"]) if f.get("balance_updated_at") else None
    account.bank_fee_percent = _parse_decimal(f.get("bank_fee_percent"))
    try:
        account.api_provider = BankApiProvider(f.get("api_provider", "none"))
    except ValueError:
        abort(400)
    audit.record(
        "bank_account.edit",
        f"Изменён расчётный счёт: {account.bank_name}, {account.checking_account}, "
        f"комиссия банка — {_fee_percent_label(account.bank_fee_percent)}",
    )
    database.db_session.commit()
    flash(_("Расчётный счёт обновлён."), "success")
    return redirect(url_for("finance.bank_accounts"))


@bp.route("/bank-accounts/<int:account_id>/delete", methods=["POST"])
@roles_required(RoleEnum.CHAIRMAN)
def delete_bank_account(account_id):
    account = database.db_session.get(BankAccount, account_id)
    if account is None:
        abort(404)
    if account.id in bank_accounts_with_history():
        # Каскад (ondelete=CASCADE) стёр бы выписки и реестры счёта, а
        # платежи контрагентам и ПД-4 потеряли бы счёт — такой счёт
        # только в архив.
        flash(_("По счёту есть выписки, реестры или платежи — удалить его нельзя. Перенесите счёт в архив: история сохранится."), "danger")
        return redirect(url_for("finance.bank_accounts"))
    audit.record("bank_account.delete", f"Удалён расчётный счёт: {account.bank_name}, {account.checking_account}")
    database.db_session.delete(account)
    database.db_session.commit()
    flash(_("Расчётный счёт удалён."), "success")
    return redirect(url_for("finance.bank_accounts"))


@bp.route("/bank-accounts/<int:account_id>/archive", methods=["POST"])
@roles_required(RoleEnum.CHAIRMAN)
def archive_bank_account(account_id):
    """Закрытый счёт — в архив: история остаётся, но счёт пропадает из
    форм платежей, реквизитов/ПД-4, сводного баланса и синхронизации с
    банком (см. BankAccount.is_archived). Основным архивный счёт быть не
    может — основным становится первый из действующих (get_primary_bank_account)."""
    account = database.db_session.get(BankAccount, account_id)
    if account is None:
        abort(404)
    account.is_archived = True
    account.is_primary = False
    audit.record("bank_account.archive", f"Расчётный счёт перенесён в архив: {account.bank_name}, {account.checking_account}")
    database.db_session.commit()
    flash(_("Расчётный счёт перенесён в архив."), "success")
    return redirect(url_for("finance.bank_accounts"))


@bp.route("/bank-accounts/<int:account_id>/unarchive", methods=["POST"])
@roles_required(RoleEnum.CHAIRMAN)
def unarchive_bank_account(account_id):
    account = database.db_session.get(BankAccount, account_id)
    if account is None:
        abort(404)
    account.is_archived = False
    audit.record("bank_account.unarchive", f"Расчётный счёт возвращён из архива: {account.bank_name}, {account.checking_account}")
    database.db_session.commit()
    flash(_("Расчётный счёт возвращён из архива."), "success")
    return redirect(url_for("finance.bank_accounts"))


# ---------------------------------------------------------------------------
# Документы (перенесено из documents.py)
# ---------------------------------------------------------------------------

@bp.route("/documents")
@login_required
def list_documents():
    """Редирект на главную страницы кооператива с якорем на документы."""
    return redirect(url_for("cooperative.view") + "#documentsSection")


@bp.route("/documents/new", methods=["GET", "POST"])
@roles_required(RoleEnum.BOARD)
def create_document():
    if request.method == "POST":
        f = request.form
        file_storage = request.files.get("file")
        file_path = save_upload(file_storage, current_app.config["UPLOAD_FOLDER"])

        doc = Document(
            doc_type=DocumentType(f["doc_type"]),
            number=f.get("number") or None,
            date=dt.date.fromisoformat(f["date"]),
            title=f["title"],
            file_path=file_path,
            file_name=secure_filename(file_storage.filename) if file_storage and file_storage.filename else None,
            comment=f.get("comment") or None,
            is_internal=bool(f.get("is_internal")),
            is_public=bool(f.get("is_public")) and not f.get("is_internal"),
            counterparty_id=int(f["counterparty_id"]) if f.get("counterparty_id") else None,
        )
        database.db_session.add(doc)
        database.db_session.flush()
        audit.record("document.create", f"Добавлен документ: {doc.title}", entity_type="document", entity_id=doc.id)
        if not doc.is_internal:
            notifications.after_commit(
                notifications.notify_subscribers, "documents", f"Новый документ кооператива: {doc.title}",
                url_for("cooperative.view", _external=True) + "#documentsSection", g.user.id, "documents",
            )
        database.db_session.commit()
        flash(_("Документ сохранён."), "success")
        return redirect(url_for("cooperative.view") + "#documentsSection")

    return redirect(url_for("cooperative.view") + "#documentsSection")


def _document_list_redirect(counterparty_id):
    """Документ показывается либо в общем списке (/cooperative/), либо в
    карточке контрагента, к которому привязан (counterparty_id) — редирект
    после изменения/удаления ведёт туда, где документ теперь (или был) виден,
    независимо от того, с какой из двух страниц пришёл запрос."""
    if counterparty_id:
        return redirect(url_for("counterparties.detail", counterparty_id=counterparty_id) + "#documentsSection")
    return redirect(url_for("cooperative.view") + "#documentsSection")


@bp.route("/documents/<int:doc_id>/edit", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def edit_document(doc_id):
    doc = database.db_session.get(Document, doc_id)
    if doc is None:
        abort(404)

    f = request.form
    doc.doc_type = DocumentType(f["doc_type"])
    doc.number = f.get("number") or None
    doc.date = dt.date.fromisoformat(f["date"])
    doc.title = f["title"]
    doc.comment = f.get("comment") or None
    doc.is_internal = bool(f.get("is_internal"))
    if "counterparty_id" in f:  # форма страницы кооператива (с отметкой «без входа»)
        doc.is_public = bool(f.get("is_public")) and not doc.is_internal
    # Поле "Контрагент" есть в форме только на странице /cooperative/ (там,
    # где all_counterparties передан в шаблон) — на карточке контрагента его
    # нет вовсе, и отсутствие ключа в форме не должно отвязывать документ.
    if "counterparty_id" in f:
        doc.counterparty_id = int(f["counterparty_id"]) if f.get("counterparty_id") else None

    file_storage = request.files.get("file")
    if file_storage and file_storage.filename:
        # Удаляем старый файл
        if doc.file_path:
            old_path = os.path.join(current_app.config["UPLOAD_FOLDER"], doc.file_path)
            if os.path.exists(old_path):
                os.remove(old_path)
        doc.file_path = save_upload(file_storage, current_app.config["UPLOAD_FOLDER"])
        doc.file_name = secure_filename(file_storage.filename)

    audit.record("document.edit", f"Изменён документ: {doc.title}", entity_type="document", entity_id=doc.id)
    database.db_session.commit()
    flash(_("Документ обновлён."), "success")
    return _document_list_redirect(doc.counterparty_id)


@bp.route("/documents/<int:doc_id>/file")
def download_document(doc_id):
    doc = database.db_session.get(Document, doc_id)
    if g.user is None and not (doc is not None and doc.is_public and not doc.is_internal):
        flash(_("Пожалуйста, войдите в систему."), "warning")
        return redirect(url_for("auth.login", next=request.path))
    if doc is None:
        abort(404)
    if doc.is_internal and not is_board():
        abort(403)
    if not doc.file_path:
        abort(404)
    full_path = os.path.join(current_app.config["UPLOAD_FOLDER"], doc.file_path)
    if not os.path.exists(full_path):
        abort(404)
    # ?view=1 — «Просмотреть»: PDF и картинки открываются во вкладке браузера,
    # остальное (docx, xlsx…) всё равно скачивается.
    inline = bool(request.args.get("view")) and inline_viewable(doc.file_path)
    return send_file(full_path, as_attachment=not inline, download_name=doc.file_name or None)


@bp.route("/documents/<int:doc_id>/replace-file", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def replace_document_file(doc_id):
    """Заменить только файл документа (загрузили не тот) — название, тип,
    привязка к расходу/платежу/акту сверки остаются. Название, взятое из
    имени прежнего файла (несколько файлов к расходу), меняется на имя нового."""
    doc = database.db_session.get(Document, doc_id)
    if doc is None:
        abort(404)
    file_storage = request.files.get("file")
    new_path = save_upload(file_storage, current_app.config["UPLOAD_FOLDER"])
    if not new_path:
        flash(_("Выберите файл: PDF, картинку или документ Office."), "danger")
        return _document_list_redirect(doc.counterparty_id)
    old_path = doc.file_path
    if doc.file_name and secure_filename(doc.title or "") == doc.file_name:
        doc.title = file_storage.filename
    doc.file_path = new_path
    doc.file_name = secure_filename(file_storage.filename)
    audit.record("document.edit", f"Заменён файл документа: {doc.title}", entity_type="document", entity_id=doc.id)
    database.db_session.commit()
    if old_path:
        full_path = os.path.join(current_app.config["UPLOAD_FOLDER"], old_path)
        if os.path.exists(full_path):
            os.remove(full_path)
    flash(_("Файл заменён."), "success")
    return _document_list_redirect(doc.counterparty_id)


@bp.route("/documents/<int:doc_id>/delete", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def delete_document(doc_id):
    doc = database.db_session.get(Document, doc_id)
    if doc is None:
        abort(404)
    counterparty_id = doc.counterparty_id
    if doc.file_path:
        full_path = os.path.join(current_app.config["UPLOAD_FOLDER"], doc.file_path)
        if os.path.exists(full_path):
            os.remove(full_path)
    audit.record(
        "document.delete", f"Удалён документ: {doc.title}",
        entity_type="counterparty" if doc.counterparty_id else None, entity_id=doc.counterparty_id,
    )
    database.db_session.delete(doc)
    database.db_session.commit()
    flash(_("Документ удалён."), "success")
    return _document_list_redirect(counterparty_id)
