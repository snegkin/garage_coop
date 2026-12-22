"""
Мастер первого запуска — для председателя, единая точка входа в
первоначальное заполнение системы данными. Не отдельная параллельная
бизнес-логика: там, где уже есть полноценная страница (гараж с
собственниками — garages.create, состав правления — governance.term_detail
и т.д.), мастер только создаёт недостающую точку входа (например, самый
первый созыв правления без протокола общего собрания — на старте его
просто ещё не было) и ссылается на существующие страницы. Собственная
бизнес-логика в этом модуле — только там, где до сих пор не было вообще
никакой формы: импорт людей/гаражей из CSV.

Статус каждого шага (`wizard_status()`) считается на лету по данным в БД,
как и остальные агрегаты в проекте (см. accounting.cooperative_balance) —
отдельного «флага прохождения мастера» нет и не нужно: председатель может
открыть /setup/ в любой момент, не только при первом запуске, чтобы
дозаполнить то, что пропустил.
"""
import csv
import datetime as dt
import io
import json
from decimal import Decimal, InvalidOperation

from flask import Blueprint, render_template, request, redirect, url_for, flash, abort, Response, g
from werkzeug.security import generate_password_hash

from . import database
from . import audit
from .i18n import translate as _, parse_decimal, parse_optional_decimal as _parse_decimal
from . import pay_to
from .auth import admin_required, roles_required
from .permissions import sync_user_role
from .models import (
    Cooperative, BankAccount, Counterparty, ElectricitySettings, ElectricityTariff, ElectricityTariffKind,
    MasterMeterReading, Garage, GarageOwnership, Person, PersonalAccount, BoardTerm, RoleEnum,
    CsvImportProfile, User,
)
from .login_generation import default_login, generate_password, login_key
from .accounting import (
    get_electricity_settings, current_tariff, electricity_account_number, compact_requisite, tidy_account_number,
    ensure_personal_member_accounts,
)
from .garages import _ensure_member_accounts
from .governance import _current_term

bp = Blueprint("setup_wizard", __name__, url_prefix="/setup")


def wizard_status() -> dict:
    """Считает готовность каждого шага мастера по фактическим данным в БД."""
    coop = database.db_session.query(Cooperative).first()
    cooperative_done = bool(coop and coop.full_name)

    bank_account_done = pay_to.is_personal() or database.db_session.query(BankAccount).count() > 0

    settings = database.db_session.query(ElectricitySettings).first()
    counterparty_done = bool(settings and settings.supplier_id)

    tariff_done = database.db_session.query(ElectricityTariff).count() > 0
    meter_done = database.db_session.query(MasterMeterReading).count() > 0
    people_done = database.db_session.query(Person).count() > 0
    garages_done = database.db_session.query(Garage).count() > 0

    term = _current_term()
    board_done = bool(term and any(m.is_chairman for m in term.members))

    steps = [
        ("cooperative", _("Карточка кооператива"), cooperative_done),
        ("bank_account", _("Расчётный счёт"), bank_account_done),
        ("counterparty", _("Поставщик электроэнергии"), counterparty_done),
        ("tariff", _("Тариф на электроэнергию"), tariff_done),
        ("meter", _("Счётчик кооператива и начальные показания"), meter_done),
        ("people", _("Люди"), people_done),
        ("garages", _("Гаражи"), garages_done),
        ("board", _("Состав правления"), board_done),
    ]
    return {
        "steps": steps,
        "all_done": all(done for _key, _title, done in steps),
        "term": term,
    }


def connections_status() -> list[dict]:
    """Подключения — необязательная часть первоначальной настройки: вход
    через Яндекс/VK, мессенджеры, почта, банк, Почта России, обмен через
    Диск, резервные копии. Статус — по тем же признакам, что и на самих
    страницах настроек; done: True — настроено, False — нет, None —
    статуса нет (просто страница настроек). note — пояснение к статусу."""
    import os
    from flask import current_app
    from . import backup_status, disk_exchange, max_bot, max_router, telegram_bot
    from .external_login import enabled_providers
    from .models import BankApiCredential, MailboxSettings, MaxSettings, PostalApiSettings, SmsSettings, TelegramSettings

    db = database.db_session
    first = lambda model: db.query(model).first()  # noqa: E731
    mailbox = first(MailboxSettings)
    sms = first(SmsSettings)
    postal = first(PostalApiSettings)
    disk = disk_exchange.status()

    max_done = max_bot.is_configured(first(MaxSettings))
    max_note = None
    if not max_done and max_router.receives_forwarded():
        max_done, max_note = True, _("общий бот основного кооператива")

    log_dir = current_app.config["LOG_FOLDER"]
    backup_dir = os.environ.get("BACKUP_DIR") or os.path.join(os.path.dirname(log_dir), "backups")
    warnings = backup_status.backup_warnings(log_dir, backup_dir)
    offsite = backup_status._read_status(log_dir)
    backup_done = bool(offsite) and not warnings
    backup_note = warnings[0] if warnings else (None if offsite else _("внешних копий нет — только копии на сервере"))

    items = [
        dict(key="external_login", title=_("Вход через Яндекс и VK"), url=url_for("external_login.settings_page"),
             done=bool(enabled_providers()), desc=_("Вход на сайт без пароля, через аккаунт Яндекса или VK.")),
        dict(key="max", title=_("Бот MAX"), url=url_for("max_settings.view"), done=max_done, note=max_note,
             desc=_("Новости в канал, уведомления, команды правления и обмен с режимом белых списков.")),
        dict(key="telegram", title=_("Бот Telegram"), url=url_for("telegram_settings.view"),
             done=telegram_bot.is_configured(first(TelegramSettings)), desc=_("Новости и уведомления в Telegram.")),
        dict(key="sms", title=_("СМС"), url=url_for("sms_settings.view"), done=bool(sms and sms.counterparty_id),
             desc=_("Коды подтверждения и восстановление пароля по телефону.")),
        dict(key="mailbox", title=_("Почта правления"), url=url_for("mailbox.inbox"),
             done=bool(mailbox and (mailbox.incoming_host or mailbox.smtp_host)),
             desc=_("Почтовый ящик кооператива на сайте: письма, счета и документы из почты.")),
        dict(key="bank", title=_("Банк по API"), url=url_for("finance.bank_accounts"),
             done=db.query(BankApiCredential).count() > 0, desc=_("Выписки и остатки по расчётному счёту сами.")),
        dict(key="postal", title=_("Почта России (заказные письма)"), url=url_for("postal_letters.api_settings"),
             done=bool(postal and postal.sender_id), desc=_("Электронные заказные письма должникам.")),
        dict(key="disk", title=_("Обмен через Яндекс Диск"), url=url_for("yadisk_probe.logs"),
             done=disk["on"] and not disk["attention"],
             note=_("подключите заново") if disk["attention"] else None,
             desc=_("Режим белых списков: записи с территории, когда сайт с телефона не открывается.")),
        dict(key="backup", title=_("Резервные копии"), url=url_for("system_logs.index", section="server"),
             done=backup_done, note=backup_note,
             desc=_("Внешние копии базы (Яндекс Диск, компьютер председателя) — настраиваются при установке сервера, здесь — их состояние.")),
        dict(key="features", title=_("Разделы сайта"), url=url_for("features.page"), done=None,
             desc=_("Отключить ненужные кооперативу разделы.")),
    ]
    from .features import enabled as feature_on
    return [i for i in items if i["key"] != "disk" or feature_on("offline_disk")]


@bp.route("/")
@admin_required
def index():
    status = wizard_status()
    return render_template("setup/index.html", status=status, connections=connections_status())


# ---------------------------------------------------------------------------
# Кооператив
# ---------------------------------------------------------------------------

@bp.route("/cooperative", methods=["GET", "POST"])
@admin_required
def cooperative_step():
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
        reg_date = f.get("registration_date")
        coop.registration_date = dt.date.fromisoformat(reg_date) if reg_date else None
        coop.total_area = _parse_decimal(f.get("total_area"))
        coop.common_area = _parse_decimal(f.get("common_area"))
        dues_due_day = f.get("dues_due_day")
        dues_due_month = f.get("dues_due_month")
        coop.dues_due_day = int(dues_due_day) if dues_due_day else None
        coop.dues_due_month = int(dues_due_month) if dues_due_month else None
        database.db_session.commit()
        flash(_("Карточка кооператива сохранена."), "success")
        return redirect(url_for("setup_wizard.index"))

    return render_template("setup/cooperative.html", coop=coop)


# ---------------------------------------------------------------------------
# Расчётный счёт
# ---------------------------------------------------------------------------

@bp.route("/bank-account", methods=["GET", "POST"])
@admin_required
def bank_account_step():
    if request.method == "POST":
        f = request.form
        is_primary = bool(f.get("is_primary")) or database.db_session.query(BankAccount).count() == 0
        if is_primary:
            database.db_session.query(BankAccount).update({"is_primary": False})
        database.db_session.add(BankAccount(
            bank_name=f["bank_name"],
            bik=compact_requisite(f.get("bik")),
            checking_account=tidy_account_number(f["checking_account"]) or "",
            correspondent_account=tidy_account_number(f.get("correspondent_account")),
            is_primary=is_primary,
            comment=f.get("comment") or None,
            balance=_parse_decimal(f.get("balance")),
            balance_updated_at=dt.date.fromisoformat(f["balance_updated_at"]) if f.get("balance_updated_at") else None,
            bank_fee_percent=_parse_decimal(f.get("bank_fee_percent")),
        ))
        database.db_session.commit()
        flash(_("Расчётный счёт добавлен."), "success")
        return redirect(url_for("setup_wizard.index"))

    accounts = database.db_session.query(BankAccount).order_by(BankAccount.is_primary.desc()).all()
    return render_template("setup/bank_account.html", accounts=accounts, today=dt.date.today())


# ---------------------------------------------------------------------------
# Поставщик электроэнергии (контрагент)
# ---------------------------------------------------------------------------

@bp.route("/counterparty", methods=["GET", "POST"])
@admin_required
def counterparty_step():
    settings = get_electricity_settings()

    if request.method == "POST":
        f = request.form
        action = f.get("action")

        if action == "create":
            counterparty = Counterparty(
                name=f["name"],
                inn=compact_requisite(f.get("inn")),
                kpp=compact_requisite(f.get("kpp")),
                category=_("электрика"),
                phone=f.get("phone") or None,
                email=f.get("email") or None,
                address=f.get("address") or None,
            )
            database.db_session.add(counterparty)
            database.db_session.flush()
            settings.supplier_id = counterparty.id
            database.db_session.commit()
            flash(_("Контрагент-поставщик электроэнергии создан и привязан."), "success")
        elif action == "link":
            counterparty_id = f.get("counterparty_id")
            settings.supplier_id = int(counterparty_id) if counterparty_id else None
            database.db_session.commit()
            flash(_("Поставщик электроэнергии сохранён."), "success")
        return redirect(url_for("setup_wizard.index"))

    other_counterparties = database.db_session.query(Counterparty).order_by(Counterparty.name).all()
    return render_template("setup/counterparty.html", settings=settings, other_counterparties=other_counterparties)


# ---------------------------------------------------------------------------
# Тариф на электроэнергию
# ---------------------------------------------------------------------------

@bp.route("/tariff", methods=["GET", "POST"])
@admin_required
def tariff_step():
    """Тариф — сразу оба вида одной датой действия (см. ElectricityTariffKind):
    поставщик — по нему считается долг кооператива перед поставщиком,
    для членов — по нему считаются начисления за электричество на
    лицевые счета. Часто совпадают на старте (кооператив передаёт
    показания без наценки), но это два независимых значения, а не одно
    на двоих — можно сразу указать разные."""
    if request.method == "POST":
        f = request.form
        effective_date = dt.date.fromisoformat(f["effective_date"])
        comment = f.get("comment") or None
        database.db_session.add(ElectricityTariff(
            kind=ElectricityTariffKind.SUPPLIER, rate=parse_decimal(f["supplier_rate"]),
            effective_date=effective_date, comment=comment,
        ))
        database.db_session.add(ElectricityTariff(
            kind=ElectricityTariffKind.MEMBER, rate=parse_decimal(f["member_rate"]),
            effective_date=effective_date, comment=comment,
        ))
        database.db_session.commit()
        flash(_("Тариф добавлен."), "success")
        return redirect(url_for("setup_wizard.index"))

    supplier_tariffs = (
        database.db_session.query(ElectricityTariff)
        .filter_by(kind=ElectricityTariffKind.SUPPLIER)
        .order_by(ElectricityTariff.effective_date.desc()).all()
    )
    member_tariffs = (
        database.db_session.query(ElectricityTariff)
        .filter_by(kind=ElectricityTariffKind.MEMBER)
        .order_by(ElectricityTariff.effective_date.desc()).all()
    )
    return render_template(
        "setup/tariff.html", supplier_tariffs=supplier_tariffs, member_tariffs=member_tariffs, today=dt.date.today(),
    )


# ---------------------------------------------------------------------------
# Счётчик кооператива (общий/вводный) и начальные показания
# ---------------------------------------------------------------------------

@bp.route("/meter", methods=["GET", "POST"])
@admin_required
def meter_step():
    tariff = current_tariff(ElectricityTariffKind.SUPPLIER)

    if request.method == "POST":
        if tariff is None:
            flash(_("Сначала добавьте тариф поставщика на электроэнергию — без него нельзя рассчитать сумму по показаниям."), "danger")
            return redirect(url_for("setup_wizard.meter_step"))

        f = request.form
        year = int(f["year"])
        month = int(f["month"])
        existing = database.db_session.query(MasterMeterReading).filter_by(year=year, month=month).first()
        if existing:
            flash(_("Запись за {year}-{month:02d} уже существует.", year=year, month=month), "warning")
            return redirect(url_for("setup_wizard.meter_step"))

        # Начальные (первые в истории) показания — сумму считать не с чем
        # сравнивать, поэтому amount не заполняется; со следующего показания
        # (уже на обычной странице «Электроэнергия») сумма начнёт считаться
        # как обычно, от этой точки.
        database.db_session.add(MasterMeterReading(
            year=year,
            month=month,
            reading_date=dt.date(year, month, 1),
            reading=parse_decimal(f["reading"]),
            tariff_id=tariff.id,
            comment=f.get("comment") or _("Начальные показания (внесены через мастер первого запуска)"),
        ))
        database.db_session.commit()
        flash(_("Начальные показания общего счётчика внесены."), "success")
        return redirect(url_for("setup_wizard.index"))

    has_readings = database.db_session.query(MasterMeterReading).count() > 0
    today = dt.date.today()
    return render_template("setup/meter.html", tariff=tariff, has_readings=has_readings, today=today)


# ---------------------------------------------------------------------------
# Настраиваемый формат CSV — общая инфраструктура для шагов «Люди» и
# «Гаражи». Председатель сам решает, какие колонки и в каком порядке у
# него выгружены во внешнем файле (импорт из 1С/Excel/чего угодно редко
# совпадает по составу колонок с тем, что нужно системе) — вместо жёстко
# зашитого порядка колонок это настройка (CsvImportProfile), по одной
# записи на тип импорта, сохраняется и переиспользуется при повторных
# импортах.
# ---------------------------------------------------------------------------

# Каталог: (ключ поля, подпись для UI, обязательна ли колонка в формате)
PEOPLE_COLUMN_CATALOG = [
    ("full_name", "ФИО", True),
    ("phone", "Телефон", False),
    ("email", "Email", False),
    ("registration_address", "Адрес регистрации", False),
    ("residence_address", "Адрес проживания", False),
    ("comment", "Комментарий", False),
]
PEOPLE_EXAMPLE_VALUES = {
    "full_name": "Иванов Иван Иванович", "phone": "+7 900 123-45-67",
    "email": "ivanov@example.com", "registration_address": "", "residence_address": "", "comment": "",
}

GARAGES_COLUMN_CATALOG = [
    ("number", "Номер гаража", True),
    ("area_sqm", "Площадь, м²", True),
    ("coefficient", "Коэффициент", False),
    ("land_privatized", "Участок приватизирован (1/0)", False),
    ("cadastral_number", "Кадастровый номер гаража", False),
    ("land_cadastral_number", "Кадастровый номер участка", False),
    ("privatized_land_area", "Площадь участка, м²", False),
    ("owner_full_name", "ФИО собственника", True),
    ("owner_share", "Доля собственника", False),
]
GARAGES_EXAMPLE_ROWS = [
    {"number": "95", "area_sqm": "24.5", "coefficient": "1", "land_privatized": "0",
     "cadastral_number": "", "land_cadastral_number": "", "privatized_land_area": "",
     "owner_full_name": "Иванов Иван Иванович", "owner_share": "1"},
    {"number": "96", "area_sqm": "24.5", "coefficient": "1", "land_privatized": "1",
     "cadastral_number": "77:01:0001001:123", "land_cadastral_number": "77:01:0001001:124",
     "privatized_land_area": "18", "owner_full_name": "Петров Пётр Петрович", "owner_share": "0.5"},
    {"number": "96", "area_sqm": "24.5", "coefficient": "1", "land_privatized": "1",
     "cadastral_number": "77:01:0001001:123", "land_cadastral_number": "77:01:0001001:124",
     "privatized_land_area": "18", "owner_full_name": "Сидорова Анна Ильинична", "owner_share": "0.5"},
]


def _get_import_columns(import_type: str, catalog) -> list[str]:
    """Активный (сохранённый) формат — список ключей колонок в порядке файла.
    Если формат ещё не настраивался, по умолчанию — полный каталог в
    исходном порядке (это же и был жёсткий формат до появления настройки,
    так что старые инструкции/примеры остаются рабочими без изменений)."""
    valid_keys = {k for k, _l, _r in catalog}
    profile = database.db_session.query(CsvImportProfile).filter_by(import_type=import_type).first()
    if profile:
        try:
            cols = [c for c in json.loads(profile.columns) if c in valid_keys]
        except (ValueError, TypeError):
            cols = []
        if cols:
            return cols
    return [k for k, _l, _r in catalog]


def _save_import_columns(import_type: str, columns: list[str]) -> None:
    profile = database.db_session.query(CsvImportProfile).filter_by(import_type=import_type).first()
    payload = json.dumps(columns, ensure_ascii=False)
    if profile is None:
        database.db_session.add(CsvImportProfile(import_type=import_type, columns=payload))
    else:
        profile.columns = payload
    database.db_session.commit()


def _parse_import_format_form(catalog) -> list[str]:
    """Из полей вида col_<key> (чекбокс) / pos_<key> (номер позиции в файле)
    собирает итоговый порядок колонок. Позиция — просто число для сортировки,
    вводится в обычное текстовое/числовое поле, без drag-and-drop и JS."""
    catalog_index = {k: i for i, (k, _l, _r) in enumerate(catalog)}
    picked = []
    for key, _label, _required in catalog:
        if not request.form.get(f"col_{key}"):
            continue
        try:
            pos = int(request.form.get(f"pos_{key}") or 0)
        except ValueError:
            pos = 0
        picked.append((pos, catalog_index[key], key))
    picked.sort(key=lambda t: (t[0], t[1]))
    return [key for _pos, _idx, key in picked]


def _looks_like_header_row(row, catalog) -> bool:
    """Первая строка файла — заголовок, если хотя бы одна ячейка совпадает
    (без учёта регистра) с подписью какой-либо колонки из каталога. Раньше,
    при жёстком формате, проверялась только первая ячейка на конкретное имя
    («ФИО»/«Номер гаража») — с настраиваемым форматом это уже не работает,
    т.к. первая колонка может быть любой."""
    labels_lower = {lbl.strip().lower() for _k, lbl, _r in catalog}
    return any(cell.strip().lower() in labels_lower for cell in row)


def _build_template_csv(columns: list[str], catalog, example_rows: list[dict]) -> str:
    labels = dict((k, lbl) for k, lbl, _r in catalog)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([labels[k] for k in columns])
    for example in example_rows:
        writer.writerow([example.get(k, "") for k in columns])
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Люди — добавление по одному (переиспользует persons.create) или импорт из CSV
# ---------------------------------------------------------------------------

@bp.route("/people")
@admin_required
def people_step():
    persons = database.db_session.query(Person).order_by(Person.id.desc()).limit(50).all()
    total = database.db_session.query(Person).count()
    active_columns = _get_import_columns("people", PEOPLE_COLUMN_CATALOG)
    labels = dict((k, lbl) for k, lbl, _r in PEOPLE_COLUMN_CATALOG)
    return render_template(
        "setup/people.html", persons=persons, total=total,
        active_columns=[labels[k] for k in active_columns],
        catalog=PEOPLE_COLUMN_CATALOG, active_keys=set(active_columns),
        positions={k: i + 1 for i, k in enumerate(active_columns)},
        format_action=url_for("setup_wizard.people_import_format"),
        modal_id="peopleFormatModal",
    )


@bp.route("/people/format", methods=["POST"])
@admin_required
def people_import_format():
    columns = _parse_import_format_form(PEOPLE_COLUMN_CATALOG)
    required = {k for k, _l, r in PEOPLE_COLUMN_CATALOG if r}
    if not required.issubset(set(columns)):
        flash(_("В формате обязательно должна быть колонка «ФИО»."), "danger")
        return redirect(url_for("setup_wizard.people_step"))
    _save_import_columns("people", columns)
    flash(_("Формат CSV для импорта людей сохранён."), "success")
    return redirect(url_for("setup_wizard.people_step"))


@bp.route("/people/template.csv")
@admin_required
def people_template():
    columns = _get_import_columns("people", PEOPLE_COLUMN_CATALOG)
    content = _build_template_csv(columns, PEOPLE_COLUMN_CATALOG, [PEOPLE_EXAMPLE_VALUES])
    return Response(
        content, mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=people_template.csv"},
    )


@bp.route("/people/import", methods=["POST"])
@admin_required
def people_import():
    upload = request.files.get("csv_file")
    if not upload or not upload.filename:
        flash(_("Выберите CSV-файл."), "danger")
        return redirect(url_for("setup_wizard.people_step"))

    try:
        text = upload.stream.read().decode("utf-8-sig")
    except UnicodeDecodeError:
        flash(_("Не удалось прочитать файл — сохраните его в кодировке UTF-8."), "danger")
        return redirect(url_for("setup_wizard.people_step"))

    columns = _get_import_columns("people", PEOPLE_COLUMN_CATALOG)
    rows = list(csv.reader(io.StringIO(text), csv.Sniffer().sniff(text, ',\t;')))
    if rows and _looks_like_header_row(rows[0], PEOPLE_COLUMN_CATALOG):
        rows = rows[1:]  # первая строка — заголовок, пропускаем

    existing_names = {
        p.full_name.strip().lower()
        for p in database.db_session.query(Person).all()
    }
    seen_in_file: set[str] = set()

    created = 0
    skipped_duplicate = 0
    skipped_invalid = 0

    for row in rows:
        if not row or not any(cell.strip() for cell in row):
            continue
        cells = [c.strip() for c in row] + [""] * max(0, len(columns) - len(row))
        values = dict(zip(columns, cells))

        full_name = values.get("full_name", "")
        if not full_name:
            skipped_invalid += 1
            continue

        key = full_name.lower()
        if key in existing_names or key in seen_in_file:
            skipped_duplicate += 1
            continue
        seen_in_file.add(key)

        person = Person(
            full_name=full_name,
            email=values.get("email") or None,
            registration_address=values.get("registration_address") or None,
            residence_address=values.get("residence_address") or None,
            comment=values.get("comment") or None,
        )
        database.db_session.add(person)
        database.db_session.flush()
        phone = values.get("phone") or ""
        if phone:
            from .models import Phone
            for number in phone.split(";"):
                number = number.strip()
                if number:
                    database.db_session.add(Phone(person_id=person.id, number=number))
        created += 1

    database.db_session.commit()
    flash(_(
        "Импорт людей завершён: добавлено {created}, пропущено дублей {dup}, пропущено с ошибками {inv}.",
        created=created, dup=skipped_duplicate, inv=skipped_invalid,
    ), "success" if created else "warning")
    return redirect(url_for("setup_wizard.people_step"))


# ---------------------------------------------------------------------------
# Гаражи — добавление по одному (переиспользует garages.create) или импорт из CSV
# ---------------------------------------------------------------------------

@bp.route("/garages")
@admin_required
def garages_step():
    garages = database.db_session.query(Garage).order_by(Garage.id.desc()).limit(50).all()
    total = database.db_session.query(Garage).count()
    active_columns = _get_import_columns("garages", GARAGES_COLUMN_CATALOG)
    labels = dict((k, lbl) for k, lbl, _r in GARAGES_COLUMN_CATALOG)
    return render_template(
        "setup/garages.html", garages=garages, total=total,
        active_columns=[labels[k] for k in active_columns],
        catalog=GARAGES_COLUMN_CATALOG, active_keys=set(active_columns),
        positions={k: i + 1 for i, k in enumerate(active_columns)},
        format_action=url_for("setup_wizard.garages_import_format"),
        modal_id="garagesFormatModal",
    )


@bp.route("/garages/format", methods=["POST"])
@admin_required
def garages_import_format():
    columns = _parse_import_format_form(GARAGES_COLUMN_CATALOG)
    required = {k for k, _l, r in GARAGES_COLUMN_CATALOG if r}
    if not required.issubset(set(columns)):
        flash(_("В формате обязательно должны быть колонки «Номер гаража», «Площадь, м²» и «ФИО собственника»."), "danger")
        return redirect(url_for("setup_wizard.garages_step"))
    _save_import_columns("garages", columns)
    flash(_("Формат CSV для импорта гаражей сохранён."), "success")
    return redirect(url_for("setup_wizard.garages_step"))


@bp.route("/garages/template.csv")
@admin_required
def garages_template():
    columns = _get_import_columns("garages", GARAGES_COLUMN_CATALOG)
    content = _build_template_csv(columns, GARAGES_COLUMN_CATALOG, GARAGES_EXAMPLE_ROWS)
    return Response(
        content, mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=garages_template.csv"},
    )


def _find_or_create_person_by_name(full_name: str, cache: dict[str, Person]) -> Person:
    key = full_name.strip().lower()
    if key in cache:
        return cache[key]
    person = (
        database.db_session.query(Person)
        .filter(Person.full_name.ilike(full_name.strip()))
        .first()
    )
    if person is None:
        person = Person(full_name=full_name.strip())
        database.db_session.add(person)
        database.db_session.flush()
    cache[key] = person
    return person


@bp.route("/garages/import", methods=["POST"])
@admin_required
def garages_import():
    upload = request.files.get("csv_file")
    if not upload or not upload.filename:
        flash(_("Выберите CSV-файл."), "danger")
        return redirect(url_for("setup_wizard.garages_step"))

    try:
        text = upload.stream.read().decode("utf-8-sig")
    except UnicodeDecodeError:
        flash(_("Не удалось прочитать файл — сохраните его в кодировке UTF-8."), "danger")
        return redirect(url_for("setup_wizard.garages_step"))

    columns = _get_import_columns("garages", GARAGES_COLUMN_CATALOG)
    rows = list(csv.reader(io.StringIO(text), csv.Sniffer().sniff(text, ',\t;')))
    if rows and _looks_like_header_row(rows[0], GARAGES_COLUMN_CATALOG):
        rows = rows[1:]

    garages_by_number: dict[str, Garage] = {
        g.number: g for g in database.db_session.query(Garage).all()
    }
    person_cache: dict[str, Person] = {}

    garages_created = 0
    owners_added = 0
    skipped_invalid = 0

    for row in rows:
        if not row or not any(cell.strip() for cell in row):
            continue
        cells = [c.strip() for c in row] + [""] * max(0, len(columns) - len(row))
        values = dict(zip(columns, cells))

        number = values.get("number", "")
        area_raw = values.get("area_sqm", "")
        owner_full_name = values.get("owner_full_name", "")

        if not number or not area_raw:
            skipped_invalid += 1
            continue
        try:
            area_sqm = parse_decimal(area_raw)
        except InvalidOperation:
            skipped_invalid += 1
            continue
        coefficient = _parse_decimal(values.get("coefficient")) or Decimal("1")
        land_privatized = (values.get("land_privatized") or "").strip() in {"1", "true", "да", "yes"}
        privatized_land_area = _parse_decimal(values.get("privatized_land_area"))
        cadastral_number = values.get("cadastral_number") or None
        land_cadastral_number = values.get("land_cadastral_number") or None

        garage = garages_by_number.get(number)
        if garage is None:
            garage = Garage(
                number=number,
                area_sqm=area_sqm,
                coefficient=coefficient,
                land_privatized=land_privatized,
                cadastral_number=cadastral_number,
                land_cadastral_number=land_cadastral_number,
                privatized_land_area=privatized_land_area,
            )
            database.db_session.add(garage)
            database.db_session.flush()
            database.db_session.add(PersonalAccount(
                garage_id=garage.id, account_number=electricity_account_number(garage.id),
            ))
            garages_by_number[number] = garage
            garages_created += 1

        if owner_full_name:
            person = _find_or_create_person_by_name(owner_full_name, person_cache)
            owner_share_raw = values.get("owner_share") or ""
            try:
                share = parse_decimal(owner_share_raw) if owner_share_raw else Decimal("1")
            except InvalidOperation:
                share = Decimal("1")
            if not (0 < share <= 1):
                share = Decimal("1")

            existing_ownership = (
                database.db_session.query(GarageOwnership)
                .filter_by(garage_id=garage.id, person_id=person.id)
                .first()
            )
            if existing_ownership is None:
                owner_index = database.db_session.query(GarageOwnership).filter_by(garage_id=garage.id).count()
                database.db_session.add(GarageOwnership(garage_id=garage.id, person_id=person.id, share=share))
                database.db_session.flush()
                _ensure_member_accounts(garage, person.id, owner_index)
                ensure_personal_member_accounts(person.id)
                owners_added += 1
            else:
                existing_ownership.share = share

    database.db_session.commit()
    flash(_(
        "Импорт гаражей завершён: создано гаражей {garages}, записей о собственниках добавлено {owners}, пропущено строк с ошибками {inv}.",
        garages=garages_created, owners=owners_added, inv=skipped_invalid,
    ), "success" if garages_created or owners_added else "warning")
    return redirect(url_for("setup_wizard.garages_step"))


# ---------------------------------------------------------------------------
# Состав правления — самый первый созыв (без протокола общего собрания,
# см. governance.create_term(), где протокол обязателен для последующих
# созывов; на старте системы избирать пока было нечем — состав просто
# фиксируется как есть). Дальше — полностью существующий интерфейс
# governance.term_detail (добавление членов, применение состава к правам).
# ---------------------------------------------------------------------------

@bp.route("/board")
@admin_required
def board_step():
    term = _current_term()
    persons = database.db_session.query(Person).order_by(Person.full_name).all()
    return render_template(
        "setup/board.html", term=term, persons=persons,
        current_user_unlinked=(g.user.person_id is None),
    )


@bp.route("/board/init", methods=["POST"])
@admin_required
def board_init():
    if _current_term() is not None:
        flash(_("Действующий созыв правления уже есть."), "warning")
        return redirect(url_for("setup_wizard.board_step"))

    start_date_raw = request.form.get("start_date")
    start_date = dt.date.fromisoformat(start_date_raw) if start_date_raw else dt.date.today()
    term = BoardTerm(start_date=start_date, elected_by_meeting_id=None)
    database.db_session.add(term)
    database.db_session.commit()
    flash(_("Созыв правления создан. Теперь внесите его состав."), "success")
    return redirect(url_for("governance.term_detail", term_id=term.id))


@bp.route("/board/link-me", methods=["POST"])
@admin_required
def board_link_me():
    """
    Учётная запись первого председателя (см. seed.py) создаётся без связи
    с карточкой человека — её физически ещё не было. Без такой связи
    применение состава созыва (governance._apply_board_term_flags →
    sync_user_role) не повлияет на роль ЭТОЙ сессии входа, только на новые
    учётные записи. Быстрая привязка прямо из мастера — чтобы не уходить
    отдельно в «Учётные записи» на первом шаге настройки.
    """
    if g.user.person_id is not None:
        flash(_("К вашей учётной записи уже привязан человек."), "warning")
        return redirect(url_for("setup_wizard.board_step"))

    full_name = request.form.get("full_name", "").strip()
    if not full_name:
        flash(_("Укажите ФИО."), "danger")
        return redirect(url_for("setup_wizard.board_step"))

    person = Person(full_name=full_name, is_chairman=True)
    database.db_session.add(person)
    database.db_session.flush()
    g.user.person_id = person.id
    database.db_session.commit()
    flash(_("Карточка человека создана и привязана к вашей учётной записи."), "success")
    return redirect(url_for("setup_wizard.board_step"))


# ---------------------------------------------------------------------------
# Массовое создание учётных записей
# ---------------------------------------------------------------------------
# Логин по умолчанию — см. login_generation.default_login (первая буква
# имени + фамилия, транслитерация в латиницу). Коллизии (совпадение с уже
# существующим логином или с логином другого человека из этого же списка)
# не разрешаются автоматически — показываются человеку списком прямо в
# форме, редактирует логины он сам (в отличие от auth.login_by_phone, где
# разрешать коллизию некому, см. login_generation.generate_unique_login).
# Пароль генерируется случайно и никогда не сохраняется в БД в открытом
# виде — единственный шанс его увидеть/сохранить в файл — страница
# результата сразу после создания (setup/accounts_result.html), второй раз
# получить тот же пароль неоткуда (сбросить можно только через
# persons.reset_password).


def _unlinked_persons():
    """Люди без учётной записи (User.person_id) — «если у кого-то уже
    создан аккаунт, его не трогать» реализовано тем, что такие люди сюда
    вовсе не попадают, их нельзя ни выбрать, ни случайно пересоздать."""
    linked_ids = {
        pid for (pid,) in database.db_session.query(User.person_id).filter(User.person_id.isnot(None))
    }
    query = database.db_session.query(Person).order_by(Person.full_name)
    if linked_ids:
        query = query.filter(~Person.id.in_(linked_ids))
    return query.all()


def _build_account_rows(overrides: dict[int, str] | None = None):
    """rows — [(person, login, collision)] для всех людей без учётной
    записи. overrides — логины, отредактированные человеком при
    неудачной попытке создания (см. accounts_create), чтобы не терять
    правки при повторном показе формы; без overrides логин — просто
    вычисленное значение по умолчанию."""
    overrides = overrides or {}
    persons = _unlinked_persons()
    # Коллизии — с точностью до login_key(), как и при входе (см.
    # auth.find_user_by_login): «Ivanov» и «ivanov» неразличимы.
    existing_keys = {login_key(u) for (u,) in database.db_session.query(User.username)}

    logins = {p.id: (overrides.get(p.id) or default_login(p.full_name)) for p in persons}
    counts: dict[str, int] = {}
    for login in logins.values():
        counts[login_key(login)] = counts.get(login_key(login), 0) + 1

    rows = []
    for p in persons:
        login = logins[p.id]
        key = login_key(login)
        collision = (not login) or counts[key] > 1 or key in existing_keys
        rows.append({"person": p, "login": login, "collision": collision})
    return rows


@bp.route("/accounts")
@admin_required
def accounts_step():
    rows = _build_account_rows()
    return render_template("setup/accounts.html", rows=rows, has_collisions=any(r["collision"] for r in rows))


@bp.route("/accounts/create", methods=["POST"])
@admin_required
def accounts_create():
    selected_ids = {int(x) for x in request.form.getlist("person_id")}
    overrides = {}
    for p in _unlinked_persons():
        raw = request.form.get(f"login_{p.id}")
        if raw is not None:
            overrides[p.id] = raw.strip().lower()

    rows = _build_account_rows(overrides)
    if not selected_ids:
        flash(_("Выберите хотя бы одного человека."), "warning")
        return render_template("setup/accounts.html", rows=rows, has_collisions=any(r["collision"] for r in rows))

    selected_rows = [r for r in rows if r["person"].id in selected_ids]
    if any(r["collision"] for r in selected_rows):
        flash(_("У некоторых выбранных людей совпадающие или уже занятые логины — исправьте их (отмечены ниже) и повторите."), "danger")
        return render_template("setup/accounts.html", rows=rows, has_collisions=any(r["collision"] for r in rows))

    created = []
    for r in selected_rows:
        person = r["person"]
        password = generate_password()
        initial_role = RoleEnum.CHAIRMAN if person.is_chairman else (
            RoleEnum.ACCOUNTANT if person.is_accountant else (
                RoleEnum.BOARD if person.is_board_member else RoleEnum.MEMBER
            )
        )
        user = User(
            username=r["login"],
            password_hash=generate_password_hash(password),
            role=initial_role,
            person_id=person.id,
            is_active=True,
            must_change_password=True,
        )
        database.db_session.add(user)
        database.db_session.flush()
        audit.record(
            "account.create", entity_type="user", entity_id=user.id,
            summary=f"Массово создана учётная запись «{r['login']}» для {person.full_name}, роль — {initial_role.value}",
        )
        created.append({"person": person, "login": r["login"], "password": password})
    database.db_session.commit()

    flash(_("Создано учётных записей: {n}.", n=len(created)), "success")
    return render_template("setup/accounts_result.html", created=created)
