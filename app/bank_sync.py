"""
Синхронизация расчётного счёта с API банка — баланс, выписка (зачисления и
списания), реестр начислений, реестр платежей. Реально работает для
api_provider SBERBANK и MODULBANK (см. app/bank_api/), для остальных
get_client() вернёт None и роуты покажут понятное сообщение вместо ошибки.

Настройки подключения (client_id/client_secret и т.п.) хранятся отдельно
от самой формы счёта (app/cooperative.py) — см. BankApiCredential в
app/models.py и комментарий там же.
"""
import datetime as dt
import json
import os
import re
import uuid
import zipfile
from decimal import Decimal, InvalidOperation

from cryptography.hazmat.primitives.serialization import pkcs12, Encoding, PrivateFormat, NoEncryption
from flask import Blueprint, render_template, request, redirect, url_for, flash, abort, current_app, Response, g
from sqlalchemy import func
from sqlalchemy.orm import selectinload

from . import database, audit
from . import notifications
from . import progress as progress_ui
from .i18n import translate as _
from .auth import roles_required, grant_required
from .models import (
    RoleEnum, BankAccount, BankApiCredential, BankApiProvider, BankStatementLine,
    PaymentRegistryEntry, BankRegistryFormat, ChargeRegistryFile, Cooperative, Counterparty,
    CounterpartyPayment, Expense, MasterMeterReading,
    MemberAccount, PersonalAccount, Payment, Person, Garage, GarageOwnership, GarageContact, CORE_FEE_TYPE_CODES,
)
from .accounting import (
    balance as _balance, amount_with_bank_fee, amount_without_bank_fee, reallocate_garage_charges,
    reallocate_member_charges, reallocate_counterparty_expenses, reverse_counterparty_payment,
    delete_counterparty_payment_reversal,
)
from .bank_api import get_client, crypto, build_registry_format
from .bank_api.base import BankApiError, ChargeRegistryItem
from .bank_api import registry_file, statement_1c

bp = Blueprint("bank_sync", __name__, url_prefix="/cooperative/bank-accounts/<int:account_id>")


def _get_account(account_id: int) -> BankAccount:
    account = database.db_session.get(BankAccount, account_id)
    if account is None:
        abort(404)
    return account


@bp.before_request
def _registries_only_for_sberbank():
    """Реестры начислений/платежей (/registry/...) — формат СберБизнес
    Онлайн: у счёта в другом банке их нет — 404, а не страница, с которой
    нечего делать (ссылки на них скрыты, см. BankAccount.registries_available).
    Архивный счёт в Сбере по прямой ссылке открывается — там его история."""
    rule = request.url_rule.rule if request.url_rule else ""
    if "/registry/" in rule and not _get_account(request.view_args["account_id"]).is_sberbank:
        abort(404)


def _get_or_create_credential(account: BankAccount) -> BankApiCredential:
    if account.api_credential is None:
        account.api_credential = BankApiCredential(bank_account_id=account.id)
        database.db_session.add(account.api_credential)
        database.db_session.flush()
    return account.api_credential


def _persist_rotated_refresh_token(cred: BankApiCredential, client) -> None:
    """Sber API может при обновлении access_token выдать НОВЫЙ refresh_token
    взамен старого (см. SberbankClient.rotated_refresh_token) — если это
    произошло, старый refresh_token банк аннулирует, и следующая попытка
    обновить токен с ним провалится, если не сохранить новый. Вызывать
    после КАЖДОГО использования клиента, полученного через get_client(),
    до commit."""
    rotated = getattr(client, "rotated_refresh_token", None)
    if rotated:
        cred.refresh_token_encrypted = crypto.encrypt(rotated)


def _save_client_cert(cred: BankApiCredential, file_storage, passphrase: str) -> list[str]:
    """
    Принимает клиентский mTLS-сертификат в формате PKCS#12 (.pfx/.p12) —
    именно в этом формате его выдаёт личный кабинет Sber API — и пароль к
    нему; банк требует такой сертификат для самого TLS-соединения при ЛЮБОМ
    обращении к API (см. комментарий в app/bank_api/sberbank.py), это не
    альтернатива токенам, а дополнительное требование.

    Библиотека requests не умеет работать с PKCS#12 напрямую — только с
    парой PEM-файлов (сертификат + незашифрованный приватный ключ), поэтому
    конвертация здесь неизбежна. Сам .pfx-файл и пароль к нему нигде не
    сохраняются — используются только для этой конвертации и сразу
    отбрасываются; на диск (в BANK_CERTS_FOLDER, вне UPLOAD_FOLDER и вне
    досягаемости любого HTTP-роута) попадают уже готовые PEM cert/key.

    Контейнер .p12, сгенерированный в личном кабинете Sber API, обычно
    содержит не только клиентский сертификат, но и всю цепочку
    промежуточных сертификатов — сохраняем её ВСЮ в файл сертификата
    (лист + цепочка, конкатенацией PEM-блоков), а не только лист: mTLS-
    серверы нередко требуют полную цепочку от клиента для валидации, а не
    один листовой сертификат.
    """
    if not file_storage or not file_storage.filename:
        return []
    data = file_storage.read()
    try:
        private_key, certificate, extra_certs = pkcs12.load_key_and_certificates(
            data, passphrase.encode("utf-8") if passphrase else None,
        )
    except Exception as e:
        raise ValueError(
            _("Не удалось прочитать файл сертификата (.pfx/.p12) — проверьте пароль и формат файла.")
        ) from e
    if private_key is None or certificate is None:
        raise ValueError(_("Файл сертификата не содержит приватного ключа или самого сертификата."))

    certs_dir = current_app.config["BANK_CERTS_FOLDER"]
    old_cert, old_key = cred.tls_cert_filename, cred.tls_key_filename

    cert_name = f"{uuid.uuid4().hex}.cert.pem"
    key_name = f"{uuid.uuid4().hex}.key.pem"
    with open(os.path.join(certs_dir, cert_name), "wb") as fh:
        fh.write(certificate.public_bytes(Encoding.PEM))
        for extra in (extra_certs or []):
            fh.write(extra.public_bytes(Encoding.PEM))
    key_path = os.path.join(certs_dir, key_name)
    with open(key_path, "wb") as fh:
        fh.write(private_key.private_bytes(Encoding.PEM, PrivateFormat.TraditionalOpenSSL, NoEncryption()))
    os.chmod(key_path, 0o600)  # приватный ключ — читаемый только процессом приложения

    cred.tls_cert_filename = cert_name
    cred.tls_key_filename = key_name

    # Старые файлы этого счёта удаляет вызывающий — только ПОСЛЕ commit
    # (_remove_cert_files): удали мы их здесь, а commit упади, в БД остались
    # бы имена уже стёртых файлов, и API банка встал бы до новой загрузки.
    # Новые файлы при упавшем commit — сироты, их убирает
    # scripts/cleanup_orphan_attachments.py.
    return [os.path.join(certs_dir, name) for name in (old_cert, old_key) if name]


def _remove_cert_files(paths: list[str]) -> None:
    for path in paths:
        if os.path.exists(path):
            os.remove(path)


# ---------------------------------------------------------------------------
# Формат файлов реестра начислений/платежей — настраиваемый по счёту (см.
# BankRegistryFormat в models.py), тот же принцип UI, что и настраиваемый
# формат CSV-импорта в мастере первого запуска (app/setup_wizard.py):
# каталог полей, чекбокс «есть в файле» + номер позиции, без drag-and-drop.
# ---------------------------------------------------------------------------

def _parse_registry_format_form(catalog) -> list[str]:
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


def _get_or_create_registry_format_row(account: BankAccount) -> BankRegistryFormat:
    if account.registry_format is None:
        account.registry_format = BankRegistryFormat(
            bank_account_id=account.id,
            charge_columns=json.dumps(registry_file.DEFAULT_CHARGE_COLUMNS, ensure_ascii=False),
            payment_columns=json.dumps(registry_file.DEFAULT_PAYMENT_COLUMNS, ensure_ascii=False),
        )
        database.db_session.add(account.registry_format)
        database.db_session.flush()
    return account.registry_format



def _allocation_target(payment):
    """Куда разнесён платёж — (адрес карточки, подпись) для ссылки на номере
    лицевого счёта в выписке: по одному номеру не видно, чей это счёт, когда
    плательщик не указал ФИО. Счёт члена — карточка человека, платёж на гараж
    без счёта — карточка гаража."""
    if payment is None:
        return None
    if payment.account is not None and payment.account.person is not None:
        person = payment.account.person
        return url_for("persons.detail", person_id=person.id), person.full_name
    if payment.garage is not None:
        return url_for("garages.detail", garage_id=payment.garage.id), _("Гараж {number}").format(number=payment.garage.number)
    return None


@bp.route("/registry/format")
@roles_required(RoleEnum.BOARD)
def registry_format_settings(account_id):
    account = _get_account(account_id)
    row = account.registry_format
    active_charge = json.loads(row.charge_columns) if row else registry_file.DEFAULT_CHARGE_COLUMNS
    active_payment = json.loads(row.payment_columns) if row else registry_file.DEFAULT_PAYMENT_COLUMNS
    return render_template(
        "cooperative/registry_format.html", account=account, row=row,
        charge_catalog=registry_file.CHARGE_FIELD_CATALOG, payment_catalog=registry_file.PAYMENT_FIELD_CATALOG,
        active_charge_keys=set(active_charge), charge_positions={k: i + 1 for i, k in enumerate(active_charge)},
        active_payment_keys=set(active_payment), payment_positions={k: i + 1 for i, k in enumerate(active_payment)},
    )


@bp.route("/registry/format/charges", methods=["POST"])
@grant_required("accounts_bank")
def save_charge_registry_format(account_id):
    account = _get_account(account_id)
    columns = _parse_registry_format_form(registry_file.CHARGE_FIELD_CATALOG)
    required = {k for k, _l, r in registry_file.CHARGE_FIELD_CATALOG if r}
    if not required.issubset(set(columns)):
        flash(_("В формате реестра начислений обязательны поля «Лицевой счёт», «ФИО плательщика», "
                 "«Назначение платежа» и «Сумма»."), "danger")
        return redirect(url_for("bank_sync.registry_format_settings", account_id=account.id))

    row = _get_or_create_registry_format_row(account)
    row.charge_columns = json.dumps(columns, ensure_ascii=False)
    row.charge_decimal_separator = (request.form.get("charge_decimal_separator") or ".")[:1]
    row.service_code = request.form.get("service_code") or ""
    row.delimiter = (request.form.get("delimiter") or ";")[:1]
    row.encoding = request.form.get("encoding") or "cp1251"
    database.db_session.commit()
    flash(_("Формат файла реестра начислений сохранён."), "success")
    return redirect(url_for("bank_sync.registry_format_settings", account_id=account.id))


@bp.route("/registry/format/payments", methods=["POST"])
@grant_required("accounts_bank")
def save_payment_registry_format(account_id):
    account = _get_account(account_id)
    columns = _parse_registry_format_form(registry_file.PAYMENT_FIELD_CATALOG)
    required = {k for k, _l, r in registry_file.PAYMENT_FIELD_CATALOG if r}
    if not required.issubset(set(columns)):
        flash(_("В формате реестра платежей обязательны поля «Дата», «Лицевой счёт» и «Сумма начисления»."), "danger")
        return redirect(url_for("bank_sync.registry_format_settings", account_id=account.id))

    row = _get_or_create_registry_format_row(account)
    row.payment_columns = json.dumps(columns, ensure_ascii=False)
    row.payment_decimal_separator = (request.form.get("payment_decimal_separator") or ",")[:1]
    row.trailer_prefix = request.form.get("trailer_prefix") or None
    # delimiter/encoding — общие для обоих файлов (см. модель), управляются
    # только формой реестра начислений выше, здесь не трогаем, чтобы
    # сохранение этой формы не затирало то, что задано на другой.
    database.db_session.commit()
    flash(_("Формат файла реестра платежей сохранён."), "success")
    return redirect(url_for("bank_sync.registry_format_settings", account_id=account.id))


# ---------------------------------------------------------------------------
# Настройки подключения к API
# ---------------------------------------------------------------------------

@bp.route("/api-settings", methods=["POST"])
@grant_required("accounts_bank")
def save_api_settings(account_id):
    account = _get_account(account_id)
    f = request.form

    provider_raw = f.get("api_provider", BankApiProvider.NONE.value)
    try:
        account.api_provider = BankApiProvider(provider_raw)
    except ValueError:
        abort(400)

    if account.api_provider == BankApiProvider.NONE:
        database.db_session.commit()
        flash(_("API банка отключён для этого счёта."), "success")
        return redirect(url_for("finance.bank_accounts"))

    cred = _get_or_create_credential(account)
    cred.sandbox = bool(f.get("sandbox"))
    cred.client_id = f.get("client_id") or None
    cred.organization_id = f.get("organization_id") or None
    cred.account_number = f.get("account_number") or None
    # Пустое поле секрета в форме = «оставить прежний» (мы никогда не
    # показываем сохранённый секрет обратно в форме — только факт, что он
    # задан), непустое = заменить. То же для refresh_token.
    new_secret = f.get("client_secret")
    if new_secret:
        cred.client_secret_encrypted = crypto.encrypt(new_secret)
    new_refresh_token = f.get("refresh_token")
    if new_refresh_token:
        cred.refresh_token_encrypted = crypto.encrypt(new_refresh_token.strip())
    # Токен Модульбанка — тот же принцип «пусто = не менять».
    new_api_token = (f.get("api_token") or "").strip()
    if new_api_token:
        cred.api_token_encrypted = crypto.encrypt(new_api_token)

    replaced_cert_files: list[str] = []
    cert_file = request.files.get("tls_cert_p12")
    if cert_file and cert_file.filename:
        try:
            replaced_cert_files = _save_client_cert(cred, cert_file, f.get("tls_cert_passphrase") or "")
        except ValueError as e:
            database.db_session.rollback()
            flash(str(e), "danger")
            return redirect(url_for("finance.bank_accounts"))

    cred.last_error = None

    audit.record(
        "bank_api.settings_save", entity_type="bank_account", entity_id=account.id,
        summary=f"Настройки API банка обновлены для счёта {account.bank_name} {account.checking_account} "
                f"(провайдер: {account.api_provider.value})",
    )
    database.db_session.commit()
    _remove_cert_files(replaced_cert_files)
    flash(_("Настройки API банка сохранены."), "success")
    return redirect(url_for("finance.bank_accounts"))


# ---------------------------------------------------------------------------
# Баланс
# ---------------------------------------------------------------------------

def sync_account_balance(account: BankAccount, progress=progress_ui.NULL) -> tuple[str, str]:
    """
    Общая логика обновления баланса счёта из API банка — вызывается и роутом
    sync_balance ниже (кнопка «Обновить баланс»), и cron-скриптом
    scripts/sync_bank_accounts.py (обновление всех настроенных счетов по
    расписанию, см. его докстринг), поэтому ничего не знает про
    flash/redirect и работает с любым account, полученным вызывающим кодом.

    Возвращает (status, message): status — "unsupported" (для этого счёта
    нет рабочей интеграции, см. get_client), "error" (запрос к банку не
    удался) или "success".
    """
    client = get_client(account)
    if client is None:
        return "unsupported", _("Для этого счёта не настроено или не поддерживается автоматическое обновление баланса.")

    cred = _get_or_create_credential(account)
    with progress.step(_("Остаток по счёту {account} в банке", account=account.checking_account)) as step:
        try:
            info = client.get_balance()
        except BankApiError as e:
            step.fail(str(e))
            _persist_rotated_refresh_token(cred, client)  # обновление токена могло пройти, даже если сам запрос — нет
            cred.last_error = str(e)
            database.db_session.commit()
            return "error", _("Не удалось получить баланс из банка: {error}").format(error=str(e))
        step.ok(f"{info.amount} ₽")

    # В журнал — только если баланс реально изменился (см. тот же приём в
    # counterparty_sync.sync_counterparty_balance): этот прогон обычно
    # ничего не находит (запускается и по cron, см. докстринг выше), писать
    # запись на каждый такой "пустой" синк только шумело бы в журнале.
    balance_changed = account.balance != info.amount
    account.balance = info.amount
    account.balance_updated_at = info.as_of
    cred.last_balance_sync_at = dt.datetime.utcnow()
    cred.last_error = None
    _persist_rotated_refresh_token(cred, client)
    if balance_changed:
        audit.record(
            "bank_api.balance_sync", entity_type="bank_account", entity_id=account.id,
            summary=f"Баланс счёта {account.bank_name} {account.checking_account} обновлён из банка: "
                    f"{audit.format_amount(info.amount)}",
        )
    database.db_session.commit()
    return "success", _("Баланс обновлён из банка: {amount} ₽").format(amount=info.amount)


@bp.route("/sync-balance", methods=["POST"])
@grant_required("accounts_bank")
def sync_balance(account_id):
    _get_account(account_id)  # 404 — сразу, а не в окне
    back = url_for("finance.bank_accounts")

    def task(progress):
        status, message = sync_account_balance(_get_account(account_id), progress)
        return progress_ui.Result(status == "success", message, back, _STATUS_CATEGORY[status])

    return progress_ui.respond(task)


_STATUS_CATEGORY = {"success": "success", "unsupported": "warning", "error": "danger"}


# ---------------------------------------------------------------------------
# Выписка (зачисления/списания)
# ---------------------------------------------------------------------------

@bp.route("/statement")
@roles_required(RoleEnum.BOARD)
def statement(account_id):
    account = _get_account(account_id)
    date_to = dt.date.today()
    date_from = date_to - dt.timedelta(days=30)
    if request.args.get("date_from"):
        date_from = dt.date.fromisoformat(request.args["date_from"])
    if request.args.get("date_to"):
        date_to = dt.date.fromisoformat(request.args["date_to"])

    lines = (
        database.db_session.query(BankStatementLine)
        .filter(
            BankStatementLine.bank_account_id == account.id,
            BankStatementLine.operation_date >= date_from,
            BankStatementLine.operation_date <= date_to,
        )
        .order_by(BankStatementLine.operation_date.desc(), BankStatementLine.id.desc())
        .all()
    )

    # Предполагаемый номер счёта для ещё не разнесённых зачислений — тот же
    # поиск (номер из текста → имя/лица для связи → сужение по виду взноса
    # и по голому числу в конце), что и при реальном разнесении, но БЕЗ
    # записи в БД — только чтобы подсказать в плейсхолдере поля ввода, что
    # система предложит, если нажать «Разнести». Без этого предпросмотра
    # плейсхолдер показывал номер, только если его поймал явный regex
    # («ЛС»/«Л/С»/«ЛСИ») при синхронизации — для строк, которые распознаются
    # только по имени (см. _resolve_account_by_name), поле всегда было
    # пустой подсказкой «Лицевой счёт», даже когда угадать уже можно.
    refunds = _credit_refunds(lines)
    open_credits = [
        line for line in lines
        if line.direction == "credit" and not line.matched_payment_id and not line.not_expense
        and line.id not in refunds and not is_aggregate_registry_payment(line.payment_purpose)
    ]
    suggested_numbers = {}
    for line in open_credits:
        if line.account_number:
            continue
        _kind, _target, account_number = _resolve_target(
            extract_account_number(line.payment_purpose), line.counterparty_name, line.payment_purpose,
            payer_account=line.counterparty_account,
        )
        if account_number:
            suggested_numbers[line.id] = account_number

    # Контрагент из справочника по ИНН — показываем его название ссылкой на
    # карточку вместо написания банка (у банка оно бывает в разном регистре
    # и с полной ОПФ, а в справочнике — как привыкли в кооперативе).
    inns = {line.counterparty_inn for line in lines if line.counterparty_inn}
    counterparties_by_inn = {
        c.inn: c for c in database.db_session.query(Counterparty).filter(Counterparty.inn.in_(inns)).all()
    } if inns else {}

    allocation_targets = {
        line.id: target for line in lines
        if line.matched_payment_id and (target := _allocation_target(line.matched_payment))
    }

    return render_template(
        "cooperative/bank_statement.html", account=account, lines=lines, date_from=date_from, date_to=date_to,
        is_aggregate_registry_payment=is_aggregate_registry_payment, suggested_numbers=suggested_numbers,
        counterparties_by_inn=counterparties_by_inn, allocation_targets=allocation_targets,
        pending_credits=len(open_credits), refunds=refunds, refund_options=refund_candidates(open_credits),
    )


def refund_exists():
    """SQL-условие: зачисление привязано как возврат платежа контрагенту."""
    return (database.db_session.query(CounterpartyPayment.id)
            .filter(CounterpartyPayment.bank_statement_line_id == BankStatementLine.id).exists())


def _credit_refunds(lines) -> dict[int, CounterpartyPayment]:
    """{id зачисления: сторно, которым оно привязано к контрагенту}."""
    ids = [line.id for line in lines if line.direction == "credit"]
    if not ids:
        return {}
    return {p.bank_statement_line_id: p for p in database.db_session.query(CounterpartyPayment)
            .filter(CounterpartyPayment.bank_statement_line_id.in_(ids))}


def refund_candidates(lines) -> dict[int, list[CounterpartyPayment]]:
    """{id зачисления: платежи контрагентам, возвратом которых оно может
    быть} — та же сумма, не позже зачисления, ещё не сторнированы. Если у
    контрагента платежа тот же ИНН, что и у плательщика, — только такие;
    иначе все (банк возвращает платёж с неверными реквизитами от своего
    имени). Новые — первыми: возвращают обычно последний, повторный."""
    from . import gifts, offsets
    if not lines:
        return {}
    payments = [
        p for p in database.db_session.query(CounterpartyPayment)
        .options(selectinload(CounterpartyPayment.counterparty), selectinload(CounterpartyPayment.reversed_by))
        .filter(CounterpartyPayment.amount.in_({line.amount for line in lines}),
                CounterpartyPayment.reverses_payment_id.is_(None))
        .order_by(CounterpartyPayment.date.desc(), CounterpartyPayment.id.desc())
        if not p.reversed_by and not gifts.is_gift_settlement(p) and not offsets.is_offset_settlement(p)
    ]
    result = {}
    for line in lines:
        found = [p for p in payments if p.amount == line.amount and p.date <= line.operation_date]
        same_inn = [p for p in found if line.counterparty_inn and p.counterparty.inn == line.counterparty_inn]
        if same_inn or found:
            result[line.id] = same_inn or found
    return result


def sync_account_statement(account: BankAccount, date_from: dt.date, date_to: dt.date,
                           progress=progress_ui.NULL) -> tuple[str, str, dict]:
    """
    Общая логика загрузки выписки из API банка за период — вызывается и
    роутом sync_statement ниже (кнопка «Загрузить из банка»), и
    cron-скриптом scripts/sync_bank_accounts.py, поэтому ничего не знает
    про flash/redirect/request.form.

    Возвращает (status, message, stats): status — "unsupported"/"error"/
    "success" (см. sync_account_balance выше); stats заполнен только при
    "success" — {"added", "auto_allocated"}.
    """
    client = get_client(account)
    if client is None:
        return "unsupported", _("Для этого счёта не настроено или не поддерживается автоматическая выписка."), {}

    cred = _get_or_create_credential(account)
    period = f"{date_from.strftime('%d.%m.%Y')} — {date_to.strftime('%d.%m.%Y')}"
    with progress.step(_("Выписка из банка за {period}", period=period)) as step:
        try:
            fetched = client.get_statement(date_from, date_to)
        except Exception as e:
            # Не только BankApiError: при любом сбое разбора ответа банк уже мог
            # выдать новый refresh_token — без коммита он потерялся бы вместе с
            # доступом к API, а пользователь увидел бы «проверьте форму».
            if not isinstance(e, BankApiError):
                current_app.logger.exception("Сбой загрузки выписки счёта %s", account.id)
            error = str(e) if isinstance(e, BankApiError) else repr(e)
            step.fail(error)
            _persist_rotated_refresh_token(cred, client)
            cred.last_error = error
            database.db_session.commit()
            return "error", _("Не удалось получить выписку из банка: {error}").format(error=error), {}
        step.ok(_("операций в выписке: {n}", n=len(fetched)))

    try:
        with progress.step(_("Сохранение и разнесение по лицевым счетам")) as step:
            added, auto_allocated = _save_fetched_statement(account, fetched, date_from, date_to)
            # Списания, закрывающие уже заведённые счета (в т.ч. из почты —
            # app/mail_invoices.py), — платежом сразу, без «Завести».
            database.db_session.flush()
            from .year_report import auto_settle_statement_lines
            settled = auto_settle_statement_lines()
            message = _("новых операций: {n}, разнесено автоматически: {m}", n=added, m=auto_allocated)
            if settled:
                message += ", " + _("оплачено счетов: {n}", n=settled)
            step.ok(message)
    except Exception as e:
        # Выписка получена, но упала обработка (разнесение, уведомление…) — откатываем её целиком, но новый
        # refresh_token, который банк выдаёт при каждом обновлении токена,
        # и текст ошибки сохраняем, иначе потеряли бы доступ к API, а
        # пользователь увидел бы «проверьте правильность заполнения формы».
        current_app.logger.exception("Сбой обработки выписки счёта %s", account.id)
        database.db_session.rollback()
        cred = _get_or_create_credential(account)
        _persist_rotated_refresh_token(cred, client)
        cred.last_error = f"Выписка получена, но не обработана: {e!r}"
        database.db_session.commit()
        return "error", _("Выписка получена из банка, но не обработана: {error}").format(error=repr(e)), {}

    cred.last_statement_sync_at = dt.datetime.utcnow()
    cred.last_error = None
    _persist_rotated_refresh_token(cred, client)
    database.db_session.commit()
    stats = {"added": added, "auto_allocated": auto_allocated}
    return "success", _("Выписка обновлена: {n} новых операций.").format(n=added), stats


def _save_fetched_statement(account: BankAccount, fetched, date_from: dt.date, date_to: dt.date) -> tuple[int, int]:
    """Сохраняет новые строки выписки и автоматически разносит зачисления —
    без commit, его делает sync_account_statement.
    Возвращает (added, auto_allocated)."""
    existing_by_uid = {
        row.external_uid: row for row in database.db_session.query(BankStatementLine)
        .filter(BankStatementLine.bank_account_id == account.id, BankStatementLine.external_uid.isnot(None))
        .all()
    }
    added = 0
    auto_allocated = 0
    for line in fetched:
        existing = existing_by_uid.get(line.external_uid) if line.external_uid else None
        if existing is not None:
            # Уже загружена раньше — не дублируем, но дозаполняем контрагента:
            # до исправления разбора у списаний он не сохранялся (см.
            # sberbank._parse_transaction: payee*, а не receiver*).
            if not existing.counterparty_name and line.counterparty_name:
                existing.counterparty_name = line.counterparty_name
            if not existing.counterparty_inn and line.counterparty_inn:
                existing.counterparty_inn = line.counterparty_inn
            if not existing.counterparty_account and line.counterparty_account:
                existing.counterparty_account = line.counterparty_account
            continue
        account_number = extract_account_number(line.payment_purpose)
        row = BankStatementLine(
            bank_account_id=account.id,
            external_uid=line.external_uid,
            operation_date=line.operation_date,
            direction=line.direction,
            amount=line.amount,
            counterparty_name=line.counterparty_name,
            counterparty_inn=line.counterparty_inn,
            counterparty_account=line.counterparty_account,
            payment_purpose=line.payment_purpose,
            document_number=line.document_number,
            account_number=account_number,
        )
        database.db_session.add(row)
        added += 1

        # Автоматическое погашение — только для зачислений (деньги пришли
        # кооперативу). Сначала по номеру лицевого счёта, если распознан в
        # тексте; если не распознан или счёт с таким номером не найден —
        # по имени плательщика/того, за кого платят, включая лиц для связи
        # (см. _allocate_payment_to_account). Списания и то, что не
        # разрешилось ни одним способом, остаются непогашенными — не
        # гадаем, кому их отнести.
        if line.direction == "credit":
            database.db_session.flush()  # row.id нужен для комментария платежа
            comment = _("Автоматически разнесено по выписке банка, операция {uid}").format(
                uid=line.external_uid or row.id,
            )
            payment, resolved_number = _allocate_payment_to_account(
                line.operation_date, line.amount, comment,
                account_number=account_number, payer_name=line.counterparty_name, purpose=line.payment_purpose,
                payer_account=line.counterparty_account,
                garage_amount=amount_without_bank_fee(line.amount, account),
            )
            if payment is not None:
                row.matched_payment_id = payment.id
                row.account_number = resolved_number
                auto_allocated += 1
                # Следующая строка этой же выгрузки с того же счёта плательщика
                # должна видеть это разнесение (см. _resolve_account_by_payer_account).
                database.db_session.flush()

    # В журнал — только если что-то реально произошло: выписка за период
    # часто пустая или целиком уже загружена раньше (added=0) — такой
    # "пустой" синк, что при ручном нажатии кнопки, что по cron, только
    # шумел бы в журнале.
    if added or auto_allocated:
        audit.record(
            "bank_api.statement_sync", entity_type="bank_account", entity_id=account.id,
            summary=f"Загружена выписка счёта {account.bank_name} {account.checking_account} за "
                    f"{audit.format_date(date_from)}—{audit.format_date(date_to)}: {added} новых операций, "
                    f"{auto_allocated} разнесено автоматически",
        )
    return added, auto_allocated


def _same_operation_exists(account: BankAccount, line) -> bool:
    """Строка из файла уже есть в выписке, загруженной через API (у неё
    другой external_uid): та же дата, направление, сумма и номер документа
    или назначение."""
    candidates = (database.db_session.query(BankStatementLine)
                  .filter(BankStatementLine.bank_account_id == account.id,
                          BankStatementLine.operation_date == line.operation_date,
                          BankStatementLine.direction == line.direction,
                          BankStatementLine.amount == line.amount)
                  .all())
    norm = lambda t: re.sub(r"\s+", " ", (t or "")).strip().lower()  # noqa: E731
    for row in candidates:
        if row.external_uid == line.external_uid:
            return True
        if line.document_number and row.document_number and row.document_number.strip() == line.document_number:
            return True
        if line.payment_purpose and norm(row.payment_purpose)[:60] == norm(line.payment_purpose)[:60]:
            return True
    return False


@bp.route("/statement/upload", methods=["POST"])
@grant_required("accounts_bank")
def upload_statement_file(account_id):
    """Выписка файлом 1С (statement_1c) — для закрытого счёта, истёкшего
    токена API или банка без API. Дальше — как выписка из API: зачисления
    разносятся по лицевым счетам, списания закрывают заведённые счета."""
    account = _get_account(account_id)
    file_storage = request.files.get("file")
    back = redirect(url_for("bank_sync.statement", account_id=account.id))
    if not file_storage or not file_storage.filename:
        flash(_("Выберите файл выписки."), "danger")
        return back
    try:
        statements = statement_1c.parse_upload(file_storage.read(), account.checking_account)
    except (statement_1c.Statement1CError, zipfile.BadZipFile) as exc:
        flash(str(exc), "danger")
        return back
    all_lines = [line for st in statements for line in st.lines]
    fresh = []
    for line in all_lines:
        if not _same_operation_exists(account, line) and all(line.external_uid != f.external_uid for f in fresh):
            fresh.append(line)
    dates = [line.operation_date for line in all_lines]
    starts = [st.date_from for st in statements if st.date_from] + dates
    ends = [st.date_to for st in statements if st.date_to] + dates
    date_from = min(starts) if starts else dt.date.today()
    date_to = max(ends) if ends else dt.date.today()
    added, auto_allocated = _save_fetched_statement(account, fresh, date_from, date_to)
    database.db_session.flush()
    from .year_report import auto_settle_statement_lines
    settled = auto_settle_statement_lines()
    # Остаток на конец самой поздней выписки — если она не старее уже известного.
    latest = max((st for st in statements if st.closing_balance is not None and st.date_to),
                 key=lambda st: st.date_to, default=None)
    if latest is not None and (account.balance_updated_at is None or latest.date_to >= account.balance_updated_at):
        account.balance = latest.closing_balance
        account.balance_updated_at = latest.date_to
    database.db_session.commit()
    flash(_("Из файла: операций {total}, новых {added}, разнесено зачислений {allocated}, оплачено счетов {settled}.",
            total=len(all_lines), added=added, allocated=auto_allocated, settled=settled), "success")
    return redirect(url_for("bank_sync.statement", account_id=account.id,
                            date_from=date_from.isoformat(), date_to=date_to.isoformat()))


@bp.route("/sync-statement", methods=["POST"])
@grant_required("accounts_bank")
def sync_statement(account_id):
    _get_account(account_id)  # 404 — сразу, а не в окне
    f = request.form
    date_from = dt.date.fromisoformat(f["date_from"])
    date_to = dt.date.fromisoformat(f["date_to"])
    # Показываем только что загруженный период, а не сбрасываем на дефолт.
    period_url = url_for("bank_sync.statement", account_id=account_id,
                         date_from=date_from.isoformat(), date_to=date_to.isoformat())

    def task(progress):
        status, message, stats = sync_account_statement(_get_account(account_id), date_from, date_to, progress)
        if status == "unsupported":
            return progress_ui.Result(False, message, url_for("finance.bank_accounts"), "warning")
        if status == "error":
            return progress_ui.Result(False, message, url_for("bank_sync.statement", account_id=account_id))
        if stats["auto_allocated"]:
            message = _("Выписка обновлена: {n} новых операций, из них {m} автоматически разнесено по "
                        "лицевым счетам.").format(n=stats["added"], m=stats["auto_allocated"])
        return progress_ui.Result(True, message, period_url)

    return progress_ui.respond(task)


@bp.route("/statement/<int:line_id>/allocate", methods=["POST"])
@roles_required(RoleEnum.CHAIRMAN)
def allocate_statement_line(account_id, line_id):
    """
    Ручное погашение для строк выписки, которые не разнеслись сами при
    синхронизации. Если в форме явно указан номер лицевого счёта —
    используется он (это позволяет председателю переопределить
    автоматическое распознавание, если оно ошиблось или ничего не нашло);
    если поле пустое — повторяется тот же поиск, что и при автоматическом
    разнесении (по номеру из текста, затем по имени/лицам для связи) — на
    случай, если лицевой счёт завели уже ПОСЛЕ синхронизации выписки.

    Вызывается через AJAX со страницы выписки (см. bank_statement.html) —
    обычный POST+redirect сбрасывал бы фильтры периода в адресной строке
    (дата с/по — GET-параметры, отдельные от этой формы), председателю
    приходилось выбирать период заново после каждого разнесения. Если
    запрос помечен заголовком `X-Requested-With: XMLHttpRequest` — отвечаем
    JSON вместо редиректа; обычная форма (JS отключён) по-прежнему
    работает через redirect+flash, как раньше.
    """
    is_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest"

    def respond(success: bool, message: str, **extra):
        """И для AJAX, и для обычной формы (JS отключён) — общая точка
        выхода. Для AJAX всегда отвечаем 200 с полем success в теле —
        HTTP-код здесь не несёт бизнес-смысла (сама операция обработана
        корректно, даже если результат — «не нашли счёт»), фронтенд
        разбирает success, а не статус ответа."""
        if is_ajax:
            return {"success": success, "message": message, **extra}
        flash(message, "success" if success else "danger")
        return redirect(url_for("bank_sync.statement", account_id=account_id))

    account = _get_account(account_id)
    line = database.db_session.get(BankStatementLine, line_id)
    if line is None or line.bank_account_id != account.id:
        abort(404)
    if line.matched_payment_id is not None:
        return respond(False, _("Эта операция уже разнесена."))
    if line.direction != "credit":
        return respond(False, _("Разносить можно только зачисления, не списания."))
    if line.not_expense or _credit_refunds([line]):
        return respond(False, _("Операция отмечена как прочитанная или привязана к контрагенту — сначала отмените это."))

    override = (request.form.get("account_number") or "").strip()
    if override:
        # Явное переопределение из формы — председатель указал номер сам,
        # значит имел в виду именно его; если такого счёта нет, это ошибка
        # ввода, а не повод тихо угадывать счёт по имени плательщика (см.
        # strict_account_number в _allocate_payment_to_account).
        account_number = override
        strict = True
    else:
        # Тот же порядок, что и при автоматическом разнесении
        # (sync_statement) и в предпросмотре подсказки (statement()):
        # уже сохранённый номер → повторный разбор текста, с откатом на
        # поиск по имени, если и это не совпало. Раньше здесь не было
        # последнего шага (extract_account_number) — из-за этого подсказка
        # «Предполагаемый счёт» могла показать номер, а сама кнопка
        # «Разнести» с пустым полем — ничего не найти, хотя номер буквально
        # виден в тексте назначения платежа.
        account_number = line.account_number or extract_account_number(line.payment_purpose)
        strict = False

    comment = _("Разнесено вручную по выписке банка, операция {uid}").format(uid=line.external_uid or line.id)
    payment, resolved_number = _allocate_payment_to_account(
        line.operation_date, line.amount, comment,
        account_number=account_number, payer_name=line.counterparty_name, purpose=line.payment_purpose,
        payer_account=line.counterparty_account,
        strict_account_number=strict, garage_amount=amount_without_bank_fee(line.amount, account),
    )
    if payment is None:
        if strict:
            msg = _("Лицевой счёт «{number}» не найден.").format(number=account_number)
        elif account_number:
            msg = _("Лицевой счёт «{number}» не найден, и по имени плательщика однозначно определить его тоже не удалось.").format(number=account_number)
        else:
            msg = _("Не удалось определить лицевой счёт по имени плательщика — укажите номер лицевого счёта вручную.")
        return respond(False, msg)

    line.account_number = resolved_number
    line.matched_payment_id = payment.id
    audit.record(
        "bank_api.statement_line_allocate", entity_type="bank_account", entity_id=account.id,
        summary=f"Операция выписки ({resolved_number}, {audit.format_amount(line.amount)} "
                f"от {audit.format_date(line.operation_date)}) разнесена платежом вручную",
    )
    database.db_session.commit()
    target = _allocation_target(payment)
    return respond(
        True, _("Платёж разнесён."), account_number=resolved_number,
        target_url=target[0] if target else None, target_title=target[1] if target else None,
    )


@bp.route("/statement/<int:line_id>/unallocate", methods=["POST"])
@roles_required(RoleEnum.CHAIRMAN)
def unallocate_statement_line(account_id, line_id):
    """
    Отмена разнесения строки выписки — на случай, если платёж ушёл не на
    тот лицевой счёт (см. _unallocate_payment). Форма отправляется общим
    AJAX-обработчиком confirm()-форм (base.html), который подменяет
    #mainContent только если редирект вернул на тот же адрес — поэтому
    возвращаем с тем же периодом date_from/date_to, что был на странице.
    """
    account = _get_account(account_id)
    line = database.db_session.get(BankStatementLine, line_id)
    if line is None or line.bank_account_id != account.id:
        abort(404)
    back = redirect(url_for(
        "bank_sync.statement", account_id=account.id,
        date_from=request.form.get("date_from") or None, date_to=request.form.get("date_to") or None,
    ))
    payment = line.matched_payment
    if payment is None:
        flash(_("Эта операция не разнесена."), "warning")
        return back

    member_account = payment.account
    target_label = _unallocate_payment(payment)
    audit.record(
        "bank_api.statement_line_unallocate", entity_type="bank_account", entity_id=account.id,
        summary=f"Отменено разнесение операции выписки ({audit.format_amount(line.amount)} "
                f"от {audit.format_date(line.operation_date)}) на {target_label}",
    )
    database.db_session.commit()
    _notify_unallocated(member_account, line.amount, line.operation_date)
    flash(_("Разнесение отменено — операцию можно разнести заново."), "success")
    return back


def _statement_back(account: BankAccount):
    """На выписку с тем же периодом, что был на странице."""
    return redirect(url_for(
        "bank_sync.statement", account_id=account.id,
        date_from=request.form.get("date_from") or None, date_to=request.form.get("date_to") or None,
    ))


def _credit_line_or_404(account: BankAccount, line_id: int) -> BankStatementLine:
    line = database.db_session.get(BankStatementLine, line_id)
    if line is None or line.bank_account_id != account.id or line.direction != "credit":
        abort(404)
    return line


@bp.route("/statement/<int:line_id>/read", methods=["POST"])
@roles_required(RoleEnum.CHAIRMAN)
def mark_credit_read(account_id, line_id):
    """«Прочитано»: зачисление не от члена кооператива (проценты банка,
    возврат, который не к чему привязать) — не числится неразнесённым и
    пропускается автоматическим разнесением. Повторно — снять отметку
    (undo). Деньги и расчёты не меняются, поэтому без записи в аудит."""
    account = _get_account(account_id)
    line = _credit_line_or_404(account, line_id)
    if line.matched_payment_id is not None or _credit_refunds([line]):
        flash(_("Эта операция уже разнесена."), "warning")
        return _statement_back(account)
    line.not_expense = not request.form.get("undo")
    database.db_session.commit()
    return _statement_back(account)


@bp.route("/statement/<int:line_id>/refund", methods=["POST"])
@roles_required(RoleEnum.CHAIRMAN)
def link_refund(account_id, line_id):
    """
    Зачисление — возврат платежа контрагенту: платёж сторнируется датой
    зачисления, сторно ссылается на эту строку выписки, а списание по
    исходному платежу отмечается «не трата» (сторно освобождает его, и
    иначе оно всплыло бы в «Списаниях без расхода»). drop_expense — удалить
    и расходы, заведённые по этому платежу разнесением выписки; с
    документами или показанием счётчика — остаются.
    """
    account = _get_account(account_id)
    line = _credit_line_or_404(account, line_id)
    if line.matched_payment_id is not None or line.not_expense or _credit_refunds([line]):
        flash(_("Эта операция уже разнесена."), "warning")
        return _statement_back(account)
    payment_id = request.form.get("payment_id", type=int)
    payment = next((p for p in refund_candidates([line]).get(line.id, []) if p.id == payment_id), None)
    if payment is None:
        flash(_("Платёж для возврата не найден — возможно, он уже сторнирован."), "danger")
        return _statement_back(account)

    counterparty = payment.counterparty
    reversal = reverse_counterparty_payment(
        payment=payment, date=line.operation_date, comment=line.payment_purpose or _("Возврат по выписке банка"),
    )
    reversal.bank_statement_line_id = line.id
    if payment.bank_statement_line is not None:
        payment.bank_statement_line.not_expense = True
    audit.record(
        "counterparty_payment.reverse", entity_type="counterparty_payment", entity_id=payment.id,
        summary=f"Возврат по выписке: {counterparty.name} вернул платёж {audit.format_amount(payment.amount)} "
                f"от {audit.format_date(payment.date)}, зачислено {audit.format_date(line.operation_date)}",
    )
    if request.form.get("drop_expense"):
        for expense in refundable_expenses(payment):
            audit.record(
                "expense.delete", entity_type="counterparty", entity_id=counterparty.id,
                summary=f"Удалён: Расход {audit.format_amount(expense.amount)} от "
                        f"{audit.format_date(expense.date)} — {counterparty.name} (деньги возвращены)",
            )
            database.db_session.delete(expense)
        database.db_session.flush()
        reallocate_counterparty_expenses(counterparty)
    database.db_session.commit()
    flash(_("Возврат привязан к платежу контрагенту."), "success")
    return _statement_back(account)


def refundable_expenses(payment: CounterpartyPayment) -> list[Expense]:
    """Расходы, заведённые по платежу из выписки, которые можно удалить
    вместе с возвратом: без документов и показаний общего счётчика."""
    metered = database.db_session.query(MasterMeterReading.expense_id).filter(MasterMeterReading.expense_id.isnot(None))
    return [e for e in database.db_session.query(Expense)
            .filter(Expense.booked_payment_id == payment.id, Expense.id.notin_(metered)) if not e.documents]


@bp.route("/statement/<int:line_id>/unlink-refund", methods=["POST"])
@roles_required(RoleEnum.CHAIRMAN)
def unlink_refund(account_id, line_id):
    """Отменить привязку возврата: сторно удаляется, платёж снова действует.
    Удалённый при привязке расход не восстанавливается."""
    account = _get_account(account_id)
    line = _credit_line_or_404(account, line_id)
    reversal = _credit_refunds([line]).get(line.id)
    if reversal is None:
        flash(_("Эта операция не разнесена."), "warning")
        return _statement_back(account)
    audit.record(
        "counterparty_payment.delete_reversal", entity_type="counterparty", entity_id=reversal.counterparty_id,
        summary=f"Удалено сторно платежа #{reversal.reverses_payment_id} — {reversal.counterparty.name}, "
                f"{audit.format_amount(-reversal.amount)}",
    )
    delete_counterparty_payment_reversal(reversal)
    database.db_session.commit()
    flash(_("Сторно удалено — исходный платёж снова действует."), "success")
    return _statement_back(account)


@bp.route("/statement/allocate-all", methods=["POST"])
@roles_required(RoleEnum.CHAIRMAN)
def allocate_all_statement_lines(account_id):
    """
    «Разнести всё возможное одной кнопкой» — повторяет автоматическое
    погашение (номер лицевого счёта → имя плательщика/лица для связи, см.
    _allocate_payment_to_account) для ВСЕХ ещё не разнесённых зачислений
    счёта разом, а не по одному через ручную кнопку на каждой строке.
    Полезно после того, как в справочник добавили новый лицевой счёт или
    поправили формат распознавания номера — старые строки выписки сами
    не пересчитываются, а тут пересчитываются все за один клик, ЗАНОВО
    разбирая номер из текста (а не только используя то, что уже было
    сохранено в line.account_number при первой синхронизации) — иначе
    улучшение регэкспа не помогло бы уже загруженным старым операциям.
    Пропускает агрегированные проводки по реестру платежей (см.
    is_aggregate_registry_payment) — их в принципе нельзя отнести на один
    счёт, это не «не получилось», а «не должно пытаться».
    """
    account = _get_account(account_id)
    lines = (
        database.db_session.query(BankStatementLine)
        .filter(
            BankStatementLine.bank_account_id == account.id,
            BankStatementLine.direction == "credit",
            BankStatementLine.matched_payment_id.is_(None),
            BankStatementLine.not_expense.is_(False), ~refund_exists(),
        )
        .all()
    )
    allocated = 0
    skipped_aggregate = 0
    for line in lines:
        if is_aggregate_registry_payment(line.payment_purpose):
            skipped_aggregate += 1
            continue
        comment = _("Автоматически разнесено по выписке банка, операция {uid}").format(
            uid=line.external_uid or line.id,
        )
        account_number = line.account_number or extract_account_number(line.payment_purpose)
        payment, resolved_number = _allocate_payment_to_account(
            line.operation_date, line.amount, comment,
            account_number=account_number, payer_name=line.counterparty_name, purpose=line.payment_purpose,
            payer_account=line.counterparty_account,
            garage_amount=amount_without_bank_fee(line.amount, account),
        )
        if payment is not None:
            line.matched_payment_id = payment.id
            line.account_number = resolved_number
            allocated += 1
            database.db_session.flush()  # см. то же в _save_fetched_statement

    if allocated:
        audit.record(
            "bank_api.statement_bulk_allocate", entity_type="bank_account", entity_id=account.id,
            summary=f"Массовое разнесение выписки счёта {account.bank_name} {account.checking_account}: "
                    f"{allocated} операций",
        )
    database.db_session.commit()
    remaining = len(lines) - allocated - skipped_aggregate
    if allocated:
        flash(_("Разнесено: {n} операций.").format(n=allocated), "success")
    else:
        flash(_("Не удалось разнести ни одной операции — для оставшихся нужен ручной ввод номера счёта."), "warning")
    if remaining:
        flash(
            _("Осталось неразнесённых (нужен ручной ввод номера счёта): {n}.").format(n=remaining),
            "warning",
        )
    # Сохраняем текущий отображаемый период (даты «показать» на странице,
    # они отдельны от диапазона синхронизации) — иначе редирект на голый
    # URL без query-параметров сбрасывает фильтр на дефолтные последние
    # 30 дней, и председателю приходится выбирать период заново.
    return redirect(url_for(
        "bank_sync.statement", account_id=account.id,
        date_from=request.form.get("date_from") or None, date_to=request.form.get("date_to") or None,
    ))


# ---------------------------------------------------------------------------
# Реестр начислений — все действующие лицевые счета с текущей суммой к
# оплате, файлом для загрузки в СберБизнес Онлайн: плательщик видит свой
# лицевой счёт в приложении банка и платит по нему.
# ---------------------------------------------------------------------------

def _charge_registry_items(account: BankAccount) -> list[ChargeRegistryItem]:
    """Все ДЕЙСТВУЮЩИЕ лицевые счета (гаражные и членские), отсортированные
    по номеру. Сумма — текущий долг (см. accounting.balance()), у счетов
    без долга или с переплатой — 0: такие строки тоже нужны, иначе лицевой
    счёт без долга не виден в приложении банка и заплатить по нему вперёд
    нельзя. Нулевые строки — только у основных взносов (CORE_FEE_TYPE_CODES:
    членский, целевой, земельный налог) и электричества; пеня и прочие виды
    (напр. «Телекоммуникационные услуги») — только при долге: платить по
    ним вперёд незачем, а в приложении банка они были бы лишними счетами
    (тот же принцип, что у чекбокса «Актуальные» на странице счетов).
    Плательщик — «Фамилия И.О.» (Person.short_name), не полное ФИО.

    Архивные MemberAccount (is_archived) не попадают совсем: их номер
    переходит новому счёту следующего собственника (см. докстринг
    MemberAccount), и строка архивного счёта задвоила бы номер в файле, а
    новому собственнику показала бы долг прежнего.

    Электричество — как в ПД-4 (pd4.py): долг за него считается по факту
    потребления, без комиссии банка, поэтому к оплате — долг / (1 − % банка)
    (accounting.amount_with_bank_fee), с той же пометкой в назначении; иначе
    после удержания банком комиссии на счёт кооператива поступит меньше
    долга. У взносов комиссия уже в самом начислении (compute_land_tax) —
    их сумма не меняется. Процент комиссии — того счёта account, для
    которого формируется реестр: плательщик заплатит именно на него."""
    fee_note = ""
    if account.bank_fee_percent:
        percent = f"{account.bank_fee_percent.quantize(Decimal('0.01'))}".replace(".", ",")
        fee_note = f" ({percent}% - комиссия банка)"
    items = []
    # Начисления/платежи/владельцы — пакетами (selectinload), а не по
    # запросу на каждый счёт: ~400 счетов давали ~1900 запросов и 2+ секунды,
    # а список собирается и на странице реестра, и для напоминания об
    # устаревшем реестре на дашборде председателя (charge_registry_staleness).
    personal_accounts = database.db_session.query(PersonalAccount).options(
        selectinload(PersonalAccount.garage).selectinload(Garage.charges),
        selectinload(PersonalAccount.garage).selectinload(Garage.payments),
        selectinload(PersonalAccount.garage).selectinload(Garage.ownerships).selectinload(GarageOwnership.person),
    ).all()
    member_accounts = database.db_session.query(MemberAccount).filter_by(is_archived=False).options(
        selectinload(MemberAccount.charges), selectinload(MemberAccount.payments),
        selectinload(MemberAccount.person), selectinload(MemberAccount.garage), selectinload(MemberAccount.fee_type),
    ).all()
    for personal_account in personal_accounts:
        garage = personal_account.garage
        if garage is None:
            # Счёт от гаража, удалённого в обход приложения (garage_id без
            # ondelete) — ни начислений, ни собственников у него нет.
            continue
        owners = ", ".join(o.person.short_name for o in garage.ownerships) or f"гараж №{garage.number}"
        debt = max(-_balance(garage), Decimal("0"))
        items.append(ChargeRegistryItem(
            account_number=personal_account.account_number,
            payer_name=owners,
            amount=amount_with_bank_fee(debt, account),
            purpose=f"Электричество, гараж №{garage.number}{fee_note}",
        ))
    # Реестр — только собственникам: лицевые счета есть у людей с гаражом,
    # а лицо для связи (GarageContact) — не плательщик. Неархивный счёт
    # бывает и у того, кто уже не собственник: выбывший совладелец
    # (_remove_owner_and_redistribute обнуляет, но не архивирует), смена
    # собственника без переноса остатка, личный счёт (per_garage=False)
    # бывшего собственника — часто этого же человека оставляют лицом для
    # связи. Такие строки не берём. Исключение — гараж вовсе без
    # собственников: счета выбывшего единственного собственника намеренно
    # остаются активными до появления нового (наследство и т.п., см.
    # garages._archive_owner_accounts_and_reuse), долг по ним ещё взыскивается.
    owned = {
        (garage_id, person_id)
        for garage_id, person_id in database.db_session.query(GarageOwnership.garage_id, GarageOwnership.person_id)
    }
    owner_ids = {person_id for _garage_id, person_id in owned}
    garages_with_owners = {garage_id for garage_id, _person_id in owned}
    for member_account in member_accounts:
        # garage — None у счетов видов взноса без привязки к гаражу
        # (FeeType.per_garage=False, см. MemberAccount.garage_id)
        if member_account.garage_id is None:
            if member_account.person_id not in owner_ids:
                continue
        elif (
            member_account.garage_id in garages_with_owners
            and (member_account.garage_id, member_account.person_id) not in owned
        ):
            continue
        amount = max(-_balance(member_account), Decimal("0"))
        if not amount and member_account.fee_type.code not in CORE_FEE_TYPE_CODES:
            continue
        purpose = member_account.fee_type.name
        if member_account.garage is not None:
            purpose += f", гараж №{member_account.garage.number}"
        items.append(ChargeRegistryItem(
            account_number=member_account.account_number,
            payer_name=member_account.person.short_name,
            amount=amount,
            purpose=purpose,
        ))
    return sorted(items, key=lambda item: item.account_number)


def charge_registry_staleness(account: BankAccount, items: list[ChargeRegistryItem] | None = None) -> dict | None:
    """Устарел ли последний сформированный реестр начислений этого счёта —
    для напоминания председателю перезалить его в СберБизнес Онлайн (на
    странице реестра и на дашборде). Пока реестр не перезалит, приложение
    банка показывает плательщику сумму из старого реестра (или пустое поле
    при 0.00), а не из QR на квитанции — см. докстринг ChargeRegistryFile.

    None — реестр по этому счёту ещё ни разу не формировали (им не
    пользуются, напоминать не о чем). Иначе {"last": ChargeRegistryFile,
    "changed": N, "changes": [...]} — у скольких лицевых счетов строка в
    файле, сформированном сейчас, отличается от последнего сохранённого
    (изменилась сумма, плательщик, счёт появился/пропал); 0 — реестр
    актуален. changes — сами отличия для таблицы на странице реестра
    (по одному dict на счёт: account_number, payer_name, before/after —
    сумма в старом/новом файле или None, если строки там нет, и
    other_fields — названия прочих изменившихся полей), чтобы было видно,
    ЧТО именно устарело, а не только сколько. Сравнение построчно по
    номеру лицевого счёта в том же формате, что и сам файл
    (разделитель/кодировка/позиция поля — из настроек формата счёта).
    items — уже собранные _charge_registry_items(account), чтобы не
    собирать дважды."""
    last = (
        database.db_session.query(ChargeRegistryFile)
        .filter_by(bank_account_id=account.id)
        .order_by(ChargeRegistryFile.created_at.desc(), ChargeRegistryFile.id.desc())
        .first()
    )
    if last is None:
        return None
    fmt = build_registry_format(account)
    if items is None:
        items = _charge_registry_items(account)
    current = registry_file.build_charge_registry_file(items, fmt)
    if current == last.content:
        return {"last": last, "changed": 0, "changes": []}
    columns = fmt.charge_columns
    key = "account_number" if "account_number" in columns else columns[0]

    def rows_by_account(content: bytes) -> dict[str, dict[str, str]]:
        result = {}
        for line in content.decode(fmt.encoding, errors="replace").splitlines():
            if line.strip():
                row = dict(zip(columns, line.split(fmt.delimiter)))
                result[row.get(key, line)] = row
        return result

    def amount(row: dict | None) -> Decimal | None:
        if row is None or not row.get("amount"):
            return None
        try:
            return Decimal(row["amount"].replace(fmt.charge_decimal_separator, "."))
        except InvalidOperation:
            return None

    before, now = rows_by_account(last.content), rows_by_account(current)
    changes = []
    for number in sorted(before.keys() | now.keys()):
        old_row, new_row = before.get(number), now.get(number)
        if old_row == new_row:
            continue
        other_fields = [
            column for column in columns
            if column not in (key, "amount") and old_row and new_row and old_row.get(column) != new_row.get(column)
        ]
        changes.append({
            "account_number": number,
            "payer_name": (new_row or old_row).get("payer_name", ""),
            "before": amount(old_row) if old_row else None,
            "after": amount(new_row) if new_row else None,
            "in_before": old_row is not None,
            "in_after": new_row is not None,
            "other_fields": other_fields,
        })
    return {"last": last, "changed": len(changes), "changes": changes}


@bp.route("/registry/charges")
@roles_required(RoleEnum.BOARD)
def charge_registry(account_id):
    """
    Реестр начислений — только файл: API Сбера для обычной организации
    реестр начислений не принимает (методы /v1/debt-registries — только в
    интеграции для холдингов, см. app/bank_api/sberbank.py), поэтому
    председатель формирует CP1251-файл здесь и загружает его в СберБизнес
    Онлайн вручную. Сформированные файлы хранятся (ChargeRegistryFile) —
    таблица с ними, ниже — предпросмотр строк, которые попадут в новый файл
    (все действующие лицевые счета, включая нулевые, см.
    _charge_registry_items).
    """
    account = _get_account(account_id)
    items = _charge_registry_items(account)
    fmt = build_registry_format(account)
    labels = {key: label for key, label, _required in registry_file.CHARGE_FIELD_CATALOG}
    files = (
        database.db_session.query(ChargeRegistryFile)
        .filter_by(bank_account_id=account.id)
        .order_by(ChargeRegistryFile.created_at.desc(), ChargeRegistryFile.id.desc())
        .all()
    )
    return render_template(
        "cooperative/charge_registry.html", account=account, items=items, files=files,
        staleness=charge_registry_staleness(account, items),
        debtors_count=sum(1 for i in items if i.amount > 0),
        pending_total=sum((i.amount for i in items), Decimal("0")),
        file_columns=[labels.get(key, key) for key in fmt.charge_columns],
        column_labels=labels,
        file_delimiter=fmt.delimiter,
    )


@bp.route("/registry/charges/generate", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def generate_charge_registry(account_id):
    """Формирует файл реестра начислений из текущего состояния лицевых
    счетов и сохраняет его (с содержимым — см. ChargeRegistryFile).
    **Кодировка — Windows-1251 (cp1251)**, порядок полей — настраиваемый
    формат счёта (см. app/bank_api/registry_file.py)."""
    account = _get_account(account_id)
    items = _charge_registry_items(account)
    if not items:
        flash(_("Действующих лицевых счетов нет — реестр пуст."), "warning")
        return redirect(url_for("bank_sync.charge_registry", account_id=account.id))
    coop = database.db_session.query(Cooperative).first()
    inn = re.sub(r"\D", "", coop.inn or "") if coop else ""
    if not inn:
        flash(_("Не задан ИНН кооператива — он нужен для имени файла реестра. Заполните реквизиты кооператива."), "danger")
        return redirect(url_for("bank_sync.charge_registry", account_id=account.id))
    today = dt.date.today()
    day_seq = _next_charge_registry_day_seq(account, today)
    registry = ChargeRegistryFile(
        bank_account_id=account.id,
        created_by_user_id=g.user.id if g.get("user") else None,
        filename=_charge_registry_filename(inn, account.checking_account, day_seq, today),
        file_date=today,
        day_seq=day_seq,
        content=registry_file.build_charge_registry_file(items, build_registry_format(account)),
        rows_count=len(items),
        debtors_count=sum(1 for i in items if i.amount > 0),
        total_amount=sum((i.amount for i in items), Decimal("0")),
    )
    database.db_session.add(registry)
    database.db_session.flush()
    audit.record(
        "bank_api.charge_registry_generate", entity_type="bank_account", entity_id=account.id,
        summary=f"Сформирован реестр начислений {registry.filename}: {registry.rows_count} лицевых счетов, "
                f"из них с долгом {registry.debtors_count} на {audit.format_amount(registry.total_amount)}",
    )
    database.db_session.commit()
    flash(_("Реестр сформирован — скачайте его в таблице ниже и загрузите в СберБизнес Онлайн."), "success")
    return redirect(url_for("bank_sync.charge_registry", account_id=account.id))


def _charge_registry_filename(inn: str, checking_account: str, day_seq: int, day: dt.date) -> str:
    """Имя файла по требованию банка:
    ИНН_расчётный-счёт_порядковый-номер-за-день_дд.мм.гггг.TXT —
    расчётный счёт только цифрами (в справочнике он хранится с пробелами
    для читаемости: «40703 810 7 7703 0002079»)."""
    account_digits = re.sub(r"\D", "", checking_account)
    return f"{inn}_{account_digits}_{day_seq}_{day:%d.%m.%Y}.TXT"


def _next_charge_registry_day_seq(account: BankAccount, day: dt.date) -> int:
    """Следующий номер файла за день day по этому счёту — максимальный из
    сохранённых за этот день + 1, а не их количество + 1: после удаления
    реестра из середины дня подсчёт выдал бы уже занятый номер. Удаление
    последнего реестра дня освобождает его номер — это нужно, чтобы
    лишний, не загруженный в банк файл не оставлял дыру в нумерации."""
    last = (
        database.db_session.query(func.max(ChargeRegistryFile.day_seq))
        .filter(
            ChargeRegistryFile.bank_account_id == account.id,
            ChargeRegistryFile.file_date == day,
        )
        .scalar()
    )
    return (last or 0) + 1


def _get_charge_registry_file(account: BankAccount, file_id: int) -> ChargeRegistryFile:
    registry = database.db_session.get(ChargeRegistryFile, file_id)
    if registry is None or registry.bank_account_id != account.id:
        abort(404)
    return registry


@bp.route("/registry/charges/<int:file_id>/download")
@roles_required(RoleEnum.BOARD)
def download_charge_registry_file(account_id, file_id):
    """Ровно тот файл, что был сформирован (content), — не пересборка по
    текущим долгам."""
    registry = _get_charge_registry_file(_get_account(account_id), file_id)
    return Response(
        registry.content,
        headers={
            "Content-Type": "text/plain; charset=windows-1251",
            "Content-Disposition": f"attachment; filename={registry.filename}",
        },
    )


@bp.route("/registry/charges/<int:file_id>/delete", methods=["POST"])
@roles_required(RoleEnum.CHAIRMAN)
def delete_charge_registry_file(account_id, file_id):
    account = _get_account(account_id)
    registry = _get_charge_registry_file(account, file_id)
    audit.record(
        "bank_api.charge_registry_delete", entity_type="bank_account", entity_id=account.id,
        summary=f"Удалён сформированный реестр начислений {registry.filename}",
    )
    database.db_session.delete(registry)
    database.db_session.commit()
    flash(_("Реестр удалён."), "success")
    return redirect(url_for("bank_sync.charge_registry", account_id=account.id))


# ---------------------------------------------------------------------------
# Реестр платежей — платежи, поступившие в банк по реестру начислений
# ---------------------------------------------------------------------------

def _find_account_by_number(account_number: str):
    """Возвращает (kind, объект) — ("member", MemberAccount) или ("garage", Garage),
    либо (None, None), если лицевой счёт с таким номером не найден ни там, ни там.

    is_archived=False обязателен: при смене собственника гаража номер
    счёта переходит новому владельцу, а старый (архивный) счёт остаётся в
    базе с тем же account_number (см. MemberAccount.is_archived и
    garages._archive_owner_accounts_and_reuse) — без этого фильтра платёж
    от текущего собственника мог молча уйти на счёт предыдущего."""
    member_account = (
        database.db_session.query(MemberAccount)
        .filter_by(account_number=account_number, is_archived=False)
        .first()
    )
    if member_account is not None:
        return "member", member_account
    personal_account = database.db_session.query(PersonalAccount).filter_by(account_number=account_number).first()
    if personal_account is not None:
        return "garage", personal_account.garage
    return None, None


# Банк нередко вписывает номер лицевого счёта прямо в свободный текст
# назначения платежа, например: «ЛС 10640; ЧЛЕНСКИЕ ВЗНОСЫ (ФАМИЛИЯ И.О.);
# 0126;ФАМИЛИЯ ИМЯ» — «ЛС» (лицевой счёт), затем опционально «:»/«№»/пробелы,
# затем сам номер. Регистронезависимо — некоторые банки шлют «лс» строчными.
#
# **Проверено на реальной выписке (81 зачисление,
# tests/fixtures/statement_sample.csv — структура и форматы подлинные,
# все ФИО/ИНН/адреса/номера счетов в файле вымышленные, см. context.md)**:
# более узкий вариант без «ЛСИ» ловил заметно меньше — тот же банк/
# подключение вперемешку с обычным «ЛС» присылает ещё «Л/С» (слэш между
# буквами) и «ЛСИ» (третья буква, иногда с пробелом перед двоеточием —
# «ЛСИ :20780»). Регэксп ниже покрывает все три варианта одним выражением: «л» + необязательный «/» +
# «с» + необязательное «и» + необязательные пробелы/«:»/«№» + номер. С
# «ЛСИ» распознаётся 29 из 81 зачисления вместо 10 без него — остальные
# 52 не баг регэкспа: 22 из них — агрегированные проводки по реестру
# платежей (см. is_aggregate_registry_payment ниже, туда номер счёта в
# принципе не подставить), оставшиеся не содержат номера в тексте вовсе и
# рассчитаны на разбор по имени (см. _resolve_account_by_name). Если при
# доработке регэкспа доля распознавания на этом образце упадёт — это
# регрессия, см. tests/test_bank_sync.py:
# test_account_number_extraction_against_statement_sample.
# Сам номер — по формату из настроек (AccountNumberSettings, страница
# «Формат номеров счетов»): у счёта пени впереди penalty_prefix (по
# умолчанию «П»: П10370 — так его пишет и наша же квитанция ПД-4 в QR),
# а код вида взноса (FeeType.type_code) и код электричества обычно цифры,
# но могут быть и буквами. Поэтому шаблон собирается из настроек при
# разборе (_account_number_re), а не задан раз и навсегда.
_ACCOUNT_LABEL_RE = r"л\s*/?\s*с\s*и?\s*[:№]?\s*"

# Банки и плательщики порой пишут латиницей буквы, внешне неотличимые от
# кириллицы: префикс «Р»/«С» и т.п. принимаем в обоих написаниях.
_HOMOGLYPHS = dict(zip("АВЕКМНОРСТХ", "ABEKMHOPCTX"))
_HOMOGLYPHS.update({v: k for k, v in _HOMOGLYPHS.items()})


def _letters_re(text: str) -> str:
    parts = []
    for ch in text:
        alt = _HOMOGLYPHS.get(ch.upper())  # регистр — через re.IGNORECASE
        parts.append(f"[{re.escape(ch)}{re.escape(alt)}]" if alt else re.escape(ch))
    return "".join(parts)


def _account_number_format() -> tuple[str, tuple[str, ...]]:
    """(префикс пени, буквенные коды видов) из настроек кооператива. Без
    базы (разбор вне приложения) — формат по умолчанию: «П», коды цифрами."""
    from .models import AccountNumberSettings, FeeType
    if database.db_session is None:
        return "П", ()
    settings = database.db_session.query(AccountNumberSettings).first()
    codes = [ft.type_code for ft in database.db_session.query(FeeType).filter(FeeType.type_code.isnot(None))]
    prefix = settings.penalty_prefix if settings is not None and settings.penalty_prefix is not None else "П"
    if settings is not None and settings.type_code:
        codes.append(settings.type_code)
    letter_codes = sorted({c.strip() for c in codes if c and c.strip() and not c.strip().isdigit()}, key=len, reverse=True)
    return prefix.strip(), tuple(letter_codes)


_account_number_re_cache: dict[tuple, re.Pattern] = {}


def _account_number_re(prefix: str, letter_codes: tuple[str, ...]) -> re.Pattern:
    key = (prefix, letter_codes)
    pattern = _account_number_re_cache.get(key)
    if pattern is None:
        prefix_part = rf"(?P<prefix>{_letters_re(prefix)})?\s*" if prefix else ""
        code_part = "(?:" + "|".join(_letters_re(c) for c in letter_codes) + ")?" if letter_codes else ""
        pattern = re.compile(rf"{_ACCOUNT_LABEL_RE}{prefix_part}(?P<number>{code_part}\d+)", re.IGNORECASE)
        _account_number_re_cache[key] = pattern
    return pattern


def _canonical_code(number: str, letter_codes: tuple[str, ...]) -> str:
    """Буквенный код вида — в написании из настроек (регистр, кириллица)."""
    if number[:1].isdigit():
        return number
    for code in letter_codes:
        if re.match(_letters_re(code), number, re.IGNORECASE):
            return code + number[len(code):]
    return number

# Агрегированное зачисление по реестру платежей — банк одной проводкой
# переводит сумму сразу за НЕСКОЛЬКО платежей физлиц, принятых через
# реестр начислений (см. app/bank_api/registry_file.py), одной строкой
# вида «ПО ПРИНЯТЫМ ПЛАТЕЖАМ С 12/02/2026 ПО 12/02/2026 НА ОБЩУЮ СУММУ
# 5120.00,...,СОГЛАСНО ЭЛ.РЕЕСТРУ EPS..._051.txt» — узнаваема по этой
# фразе независимо от банка/подключения (на реальной выписке — 22 из 81
# зачисления, самая частая причина «не разнесено» из всех). Разносить
# такую операцию на ОДИН лицевой счёт в принципе неверно — сумма
# покрывает нескольких плательщиков сразу; реальное разнесение делается
# через реестр платежей (см. bank_sync.py: payment_registry), не через
# выписку. extract_account_number() и автоматическое погашение такие
# строки не трогают вообще — is_aggregate_registry_payment() ниже
# используется только для того, чтобы показать в UI понятную пометку
# вместо «не разнесён», как будто это можно разнести вручную.
_AGGREGATE_REGISTRY_PAYMENT_RE = re.compile(r"по\s+прин[ая]тым\s+платежам", re.IGNORECASE)


def is_aggregate_registry_payment(text: str | None) -> bool:
    return bool(text) and bool(_AGGREGATE_REGISTRY_PAYMENT_RE.search(text))

# «Фамилия И.О.» — банк нередко указывает в назначении платежа не самого
# плательщика, а того, за кого платят (типичный пример из реальных файлов
# реестра: "ЧЛЕНСКИЕ ВЗНОСЫ (ЛИКСАНОВ Г.Н.)", где плательщик по факту —
# другой человек, например супруг(а) или доверенное лицо). Заглавные и
# строчные буквы фамилии — банки шлют по-разному (то Title Case, то ВСЕ
# ЗАГЛАВНЫЕ), поэтому в обеих группах допускаем оба регистра.
_INITIALS_NAME_RE = re.compile(r"([А-ЯЁ][А-ЯЁа-яё]+)\s+([А-ЯЁ])\s*\.\s*([А-ЯЁ])\s*\.")


def extract_account_number(text: str | None) -> str | None:
    """None, если номер лицевого счёта в тексте не распознан — это НЕ
    ошибка, обычная ситуация для многих операций по счёту (переводы,
    расходные операции, платежи не по начислению) — вызывающий код должен
    воспринимать это как «не удалось сопоставить автоматически», не как
    сбой."""
    if not text:
        return None
    # Сначала ищем «ЛС 12345» в тексте
    prefix, letter_codes = _account_number_format()
    m = _account_number_re(prefix, letter_codes).search(text)
    if m:
        number = _canonical_code(m.group("number"), letter_codes)
        return prefix + number if prefix and m.group("prefix") else number
    return None


def _normalize_full_name(text: str) -> str:
    return " ".join(text.upper().replace("Ё", "Е").split())


# Плательщик-физлицо у банков нередко приходит с хвостом через «//»:
# «ИВАНОВ ИВАН ИВАНОВИЧ//Г. ЯРОСЛАВЛЬ, УЛ. ...//» — адрес по требованиям к
# переводам. Для сравнения с ФИО в справочнике берём часть до первого «//».
def _clean_payer_name(payer_name: str | None) -> str | None:
    if not payer_name:
        return None
    return payer_name.split("//", 1)[0].strip() or None


# Счета, с которых человек платит сам: 40817/40820 — текущие и карточные
# счета физлиц, 423 — вклады, 40802 — ИП. Транзитные и корреспондентские
# счета банков (30…, 47…, 40911 …) общие для тысяч клиентов банка: «плательщиком»
# там значится сам банк, а настоящее ФИО — в назначении платежа.
_PERSONAL_ACCOUNT_PREFIXES = ("40817", "40820", "423", "40802")
_ORGANIZATION_NAME_RE = re.compile(r"(?<![А-ЯЁA-Z])(?:ПАО|АО|ООО|ЗАО|ОАО|НКО|АКБ|КБ|БАНК|BANK)(?![А-ЯЁA-Z])", re.IGNORECASE)


def _is_personal_payer_account(payer_account: str | None) -> bool:
    return bool(payer_account) and len(payer_account) == 20 and payer_account.startswith(_PERSONAL_ACCOUNT_PREFIXES)


def _payer_is_not_a_person(payer_name: str | None, payer_account: str | None) -> bool:
    """Плательщиком значится банк или организация, а не сам человек — тогда
    его «ФИО» сравнивать бессмысленно, а человека ищем в назначении."""
    if payer_account and not _is_personal_payer_account(payer_account):
        return True
    return bool(payer_name) and bool(_ORGANIZATION_NAME_RE.search(payer_name))


def _persons_named_in_text(text: str | None) -> list[Person]:
    """Люди, чьё полное ФИО (не меньше двух слов) целиком встречается в
    тексте как отдельные слова — для случая, когда плательщиком значится
    банк, а ФИО вписано в назначение («Перевод от ИВАНОВ ИВАН ИВАНОВИЧ ...»)."""
    if not text:
        return []
    normalized_text = _normalize_full_name(text)
    found = []
    for person in database.db_session.query(Person).all():
        name = _normalize_full_name(person.full_name)
        if len(name.split()) < 2:
            continue
        if re.search(r"(?<![А-ЯA-Z])" + re.escape(name) + r"(?![А-ЯA-Z])", normalized_text):
            found.append(person)
    return found


def _initials_key(full_name: str) -> str | None:
    """«Иванов Иван Иванович» -> «ИВАНОВ И.И.» — сокращённая форма для
    сравнения с тем, что банк обычно пишет в свободном тексте. None, если
    в ФИО меньше двух слов — сокращать нечего."""
    parts = full_name.split()
    if len(parts) < 2:
        return None
    surname = parts[0].upper()
    initials = "".join(f"{p[0].upper()}." for p in parts[1:3])
    return f"{surname} {initials}"


def _extract_initials_candidates(text: str | None) -> set[str]:
    if not text:
        return set()
    return {
        f"{m.group(1).upper()} {m.group(2).upper()}.{m.group(3).upper()}."
        for m in _INITIALS_NAME_RE.finditer(text)
    }


def _find_persons_by_name(payer_name: str | None, purpose: str | None, payer_account: str | None = None) -> list[Person]:
    """Ищет людей по тому, что банк прислал текстом — как полное ФИО
    (обычно поле «плательщик»), так и по форме «Фамилия И.О.», которую
    банк нередко указывает в САМОМ назначении платежа для того, за кого
    платят (не обязательно совпадает с плательщиком — см. комментарий у
    _INITIALS_NAME_RE). Ищет среди ВСЕХ Person, не только собственников —
    совпадение с лицом для связи (GarageContact) тоже валидно, дальше
    _accounts_for_person() поднимает от него счета владельцев гаража.

    Полный перебор Person в Python (не SQL ILIKE) — приемлемо для размера
    обычного ГСК (десятки-сотни человек, не тысячи); сравнение по
    сокращённой форме ФИО в любом случае требует вычисления на стороне
    Python, единым проходом заодно делаем и точное сравнение.

    Если плательщиком значится банк или организация (транзитный счёт,
    «ПАО …») — его название не сравниваем, а ищем полное ФИО человека в
    назначении платежа (_persons_named_in_text)."""
    if _payer_is_not_a_person(payer_name, payer_account):
        named = _persons_named_in_text(purpose)
        if named:
            return named
        payer_name = None
    payer_name = _clean_payer_name(payer_name)
    full_candidates = {_normalize_full_name(payer_name)} if payer_name else set()
    initials_candidates = _extract_initials_candidates(purpose) | _extract_initials_candidates(payer_name)
    if not full_candidates and not initials_candidates:
        return []

    matched = []
    for person in database.db_session.query(Person).all():
        normalized = _normalize_full_name(person.full_name)
        if normalized in full_candidates:
            matched.append(person)
            continue
        key = _initials_key(person.full_name)
        if key and key in initials_candidates:
            matched.append(person)
    return matched


def _accounts_for_person(person: Person) -> list[tuple[str, object]]:
    """(kind, target) для всех лицевых счетов, к которым можно отнести
    платёж от этого человека — как непосредственно его собственные
    MemberAccount, так и (если он собственник ИЛИ лицо для связи по
    гаражу) счета всех собственников этого гаража и гаражный
    PersonalAccount на электричество. Лицо для связи само по себе
    лицевого счёта не имеет — предполагается, что оно платит ЗА
    собственника, поэтому от него поднимаются именно счета владельцев."""
    results: list[tuple[str, object]] = []
    seen: set[tuple[str, int]] = set()

    def add(kind: str, obj) -> None:
        key = (kind, obj.id)
        if key not in seen:
            seen.add(key)
            results.append((kind, obj))

    for ma in database.db_session.query(MemberAccount).filter_by(person_id=person.id).all():
        add("member", ma)

    owned = {r[0] for r in database.db_session.query(GarageOwnership.garage_id).filter_by(person_id=person.id).all()}
    contact_for = {r[0] for r in database.db_session.query(GarageContact.garage_id).filter_by(person_id=person.id).all()}
    for garage_id in owned | contact_for:
        personal_account = database.db_session.query(PersonalAccount).filter_by(garage_id=garage_id).first()
        if personal_account is not None:
            add("garage", personal_account.garage)
        for ma in database.db_session.query(MemberAccount).filter_by(garage_id=garage_id).all():
            add("member", ma)

    return results


# Служебные слова, не несущие смысла для сравнения вида взноса — не
# участвуют в сопоставлении (предлоги в «Пеня ПО членскому взносу» и т.п.).
_FEE_TYPE_STOP_WORDS = {"по", "на", "за", "и", "в", "к", "с", "от", "для"}


def _word_stem(word: str) -> str:
    """Грубый «стемминг» для сравнения вида взноса с текстом банка —
    отбрасывает последние 1-2 буквы слова (обычно это и есть окончание —
    падеж/число/род различаются именно ими: членскИЙ/членскИЕ,
    взнос/взносЫ). Короткие слова (≤3 букв) не обрезаем — риск срезать
    значащую часть короткого слова выше пользы."""
    if len(word) <= 3:
        return word
    cut = 2 if len(word) >= 6 else 1
    return word[:-cut]


def _fee_type_matches_purpose(fee_type_name: str, purpose_upper: str) -> bool:
    """Сравнение вида взноса с текстом назначения платежа устойчиво к
    падежным/числовым окончаниям — банк почти всегда пишет во
    множественном числе («ЧЛЕНСКИЕ ВЗНОСЫ»), а в справочнике вид взноса
    обычно назван в единственном («Членский взнос»); точное совпадение
    подстроки эту разницу не переживает. Реальный случай, найденный
    Sne: «Земельный налог» совпадал всегда (это словосочетание в данном
    контексте не меняется по числу), «Членский взнос» — никогда, из-за
    чего членские взносы вообще переставали автоматически разноситься
    для ВСЕХ членов, а не только для конкретного человека — расхождение
    формы слова, не что-то специфичное для одного счёта. Требуем совпадения
    ВСЕХ значащих слов вида взноса (без предлогов) — это и отличает
    «Земельный налог» от «Пеня по земельному налогу» (слово «пеня»
    обязано присутствовать), не позволяя пене случайно сойти за
    основной налог."""
    words = [w for w in re.findall(r"[А-ЯЁа-яё]+", fee_type_name.upper()) if w not in _FEE_TYPE_STOP_WORDS and len(w) > 2]
    if not words:
        return False
    return all(_word_stem(w) in purpose_upper for w in words)


def _fee_type_word_count(fee_type_name: str) -> int:
    return len([w for w in re.findall(r"[А-ЯЁа-яё]+", fee_type_name.upper()) if w not in _FEE_TYPE_STOP_WORDS and len(w) > 2])


def _narrow_by_fee_type(candidates: list[tuple[str, object]], purpose: str | None) -> list[tuple[str, object]]:
    """Если после поиска по имени осталось несколько лицевых счетов —
    сужаем по виду взноса, если он назван в назначении платежа текстом
    («ЧЛЕНСКИЕ ВЗНОСЫ» / «ЗЕМЕЛЬНЫЙ НАЛОГ» и т.п. — обычная практика
    банковских выписок и реестров, см. FeeType.name и
    _fee_type_matches_purpose выше про устойчивость к окончаниям).

    Среди подошедших видов взноса выбираем САМЫЙ КОНКРЕТНЫЙ — с
    наибольшим числом совпавших значащих слов. Это важно для пары
    «Земельный налог» / «Пеня по земельному налогу»: у пени слова
    основного налога — подмножество (она содержит их же плюс «пеня»), то
    есть текст пени формально подходит под оба вида взноса — без выбора
    самого длинного совпадения оба оставались бы кандидатами и платёж
    считался бы неоднозначным даже тогда, когда на самом деле понятно,
    что это именно пеня. Если после этого сужение оставляет 0 — возвращаем
    исходный список (не уверены, что название вида взноса в справочнике
    совпадает с тем, что написал банк), если оставляет ровно 1 — used как
    окончательный ответ вызывающим кодом."""
    if len(candidates) <= 1 or not purpose:
        return candidates
    purpose_upper = purpose.upper()
    matched = [
        (kind, obj) for kind, obj in candidates
        if kind == "member" and _fee_type_matches_purpose(obj.fee_type.name, purpose_upper)
    ]
    if not matched:
        # Электричество — гаражный счёт, не вид членского взноса: узнаём по
        # слову в назначении («ЭЛЕКТРОЭНЕРГИЯ», «за электричество»).
        if "ЭЛЕКТР" in purpose_upper:
            garages = [(kind, obj) for kind, obj in candidates if kind == "garage"]
            if garages:
                return garages
        return candidates
    best_score = max(_fee_type_word_count(obj.fee_type.name) for _kind, obj in matched)
    return [(kind, obj) for kind, obj in matched if _fee_type_word_count(obj.fee_type.name) == best_score]


# Иногда банк (или сам плательщик через QR/шаблон) добавляет голый номер
# лицевого счёта СРАЗУ после «(Фамилия И.О.)», без метки «ЛС»/«Л/С»/«ЛСИ»:
# «ЗЕМЕЛЬНЫЙ НАЛОГ (Тишинов И.М.);20850». Отдельно от extract_account_number
# (там — доверенная метка) этот голый номер сам по себе НЕ используется как
# источник лицевого счёта — слишком легко перепутать с датой/номером
# документа/периодом («;0126» — тоже 4 цифры в конце похожего места). Он
# годится только для СУЖЕНИЯ уже найденных по имени кандидатов (см.
# _resolve_account_by_name ниже) — то есть подтверждает выбор среди счетов
# уже опознанного человека, а не может сам по себе привести к чужому
# счёту: если совпадений с реальными счетами кандидатов нет — просто
# ничего не сужаем, риска неверного разнесения это не создаёт.
_TRAILING_ACCOUNT_NUMBER_RE = re.compile(r"\)\s*;?\s*(\d{3,8})\s*$")


def _narrow_by_trailing_number(candidates: list[tuple[str, object]], purpose: str | None) -> list[tuple[str, object]]:
    if len(candidates) <= 1 or not purpose:
        return candidates
    m = _TRAILING_ACCOUNT_NUMBER_RE.search(purpose)
    if not m:
        return candidates
    number = m.group(1)
    narrowed = [
        (kind, obj) for kind, obj in candidates
        if (kind == "member" and obj.account_number == number)
        or (kind == "garage" and obj.account and obj.account.account_number == number)
    ]
    return narrowed or candidates


def _target_account_number(kind: str, target) -> str | None:
    if kind == "member":
        return target.account_number
    return target.account.account_number if target.account else None


def _resolve_account_by_payer_account(payer_account: str | None, purpose: str | None):
    """«Память» плательщика: (kind, target, номер_счёта) по счёту, с которого
    уже приходили разнесённые платежи, иначе (None, None, None).

    Отдельной таблицы связей нет — связь берётся из истории: строки выписки
    с тем же counterparty_account, у которых есть платёж. Отменили ошибочное
    разнесение — связь пропала сама.

    История говорит, ЧЕЙ это счёт (за кого платят), но не за ЧТО: тот же
    человек сегодня платит членский взнос, завтра — земельный налог. Поэтому
    кандидаты — все лицевые счета людей, за которых с этого счёта уже
    платили (как в поиске по имени, включая гаражи), и выбор среди них — тем
    же сужением по виду взноса в назначении. Автоматически — только при
    однозначном результате, как везде.

    Только для счетов физлиц/ИП (_is_personal_payer_account): с транзитного
    счёта банка платят тысячи людей."""
    if not _is_personal_payer_account(payer_account):
        return None, None, None
    payments = (
        database.db_session.query(Payment)
        .join(BankStatementLine, BankStatementLine.matched_payment_id == Payment.id)
        .filter(BankStatementLine.counterparty_account == payer_account)
        .all()
    )
    persons: dict[int, Person] = {}
    for payment in payments:
        if payment.account_id is not None:
            if not payment.account.is_archived:  # гараж сменил хозяина — старая связь не в счёт
                persons[payment.account.person_id] = payment.account.person
        elif payment.garage is not None:
            for ownership in payment.garage.ownerships:
                persons[ownership.person_id] = ownership.person
    if not persons:
        return None, None, None

    candidates: list[tuple[str, object]] = []
    seen: set[tuple[str, int]] = set()
    for person in persons.values():
        for kind, obj in _accounts_for_person(person):
            if kind == "member" and obj.is_archived:
                continue
            if (kind, obj.id) not in seen:
                seen.add((kind, obj.id))
                candidates.append((kind, obj))
    candidates = _narrow_by_fee_type(candidates, purpose)
    candidates = _narrow_by_trailing_number(candidates, purpose)
    if len(candidates) != 1:
        return None, None, None
    kind, target = candidates[0]
    return kind, target, _target_account_number(kind, target)


def _resolve_target(
    account_number: str | None, payer_name: str | None, purpose: str | None,
    payer_account: str | None = None, strict_account_number: bool = False,
):
    """Кому отнести зачисление: (kind, target, номер_счёта) или (None, None, None).
    Порядок — от надёжного к менее надёжному:
    1) номер лицевого счёта (из назначения или введённый председателем);
    2) память плательщика по его счёту (_resolve_account_by_payer_account);
    3) имя плательщика / того, за кого платят (_resolve_account_by_name).
    strict_account_number — номер ввёл председатель: не нашли — не угадываем."""
    if account_number:
        kind, target = _find_account_by_number(account_number)
        if kind is not None:
            return kind, target, account_number
        if strict_account_number:
            return None, None, None
    kind, target, number = _resolve_account_by_payer_account(payer_account, purpose)
    if kind is not None:
        return kind, target, number
    return _resolve_account_by_name(payer_name, purpose, payer_account)


def _resolve_account_by_name(payer_name: str | None, purpose: str | None, payer_account: str | None = None):
    """Возвращает (kind, target, номер_счёта) при ОДНОЗНАЧНОМ совпадении
    по имени, иначе (None, None, None) — в том числе если найдено
    НЕСКОЛЬКО кандидатов даже после сужения по виду взноса и голому номеру
    в конце текста (см. _narrow_by_trailing_number — это подтверждение
    среди уже найденных по имени счетов, не самостоятельный источник
    номера). Разносить платёж по имени, когда неоднозначно, чей это счёт
    (у человека несколько гаражей/видов взносов, или совпало несколько
    людей с похожим ФИО) — риск отнести чужой платёж не туда, поэтому в
    неоднозначных случаях платёж остаётся неразнесённым для решения
    председателем вручную, как и при отсутствии совпадений вовсе."""
    persons = _find_persons_by_name(payer_name, purpose, payer_account)
    if not persons:
        return None, None, None

    candidates: list[tuple[str, object]] = []
    seen: set[tuple[str, int]] = set()
    for person in persons:
        for kind, obj in _accounts_for_person(person):
            key = (kind, obj.id)
            if key not in seen:
                seen.add(key)
                candidates.append((kind, obj))

    candidates = _narrow_by_fee_type(candidates, purpose)
    candidates = _narrow_by_trailing_number(candidates, purpose)
    if len(candidates) != 1:
        return None, None, None

    kind, target = candidates[0]
    if kind == "member":
        account_number = target.account_number
    else:
        account_number = target.account.account_number if target.account else None
    return kind, target, account_number


def _allocate_payment_to_account(
    date: dt.date, amount: Decimal, comment: str,
    account_number: str | None = None, payer_name: str | None = None, purpose: str | None = None,
    strict_account_number: bool = False, garage_amount: Decimal | None = None, payer_account: str | None = None,
) -> tuple[Payment | None, str | None]:
    """Общая точка для «нашли лицевой счёт — завести Payment на полную
    сумму и разнести по FIFO» — используется и для реестра платежей
    (allocate_payment_registry_entry), и для автоматического/ручного
    разнесения строк выписки (см. ниже).

    Поиск — _resolve_target: номер лицевого счёта (самый надёжный источник),
    затем память по счёту плательщика (payer_account, см.
    _resolve_account_by_payer_account), затем имя плательщика/того, за
    кого платят (см. _resolve_account_by_name), включая лиц для связи.
    Исключение — strict_account_number=True: это явное переопределение
    номера счёта председателем через поле ввода (см. allocate_statement_line/
    allocate_payment_registry_entry), а не подсказка из текста/файла —
    если ТАКОГО номера не нашлось, ошибочно тихо подставлять счёт,
    найденный по имени плательщика, который председатель мог не иметь в
    виду вовсе; в этом случае считаем, что счёт не найден, вместо
    отката ко второму шагу.

    Возвращает (Payment, распознанный_номер_счёта) — второй элемент
    полезен даже при поиске по имени, чтобы сохранить фактический номер
    счёта на BankStatementLine для наглядности; (None, None), если ни
    один способ не дал ОДНОЗНАЧНОГО совпадения — вызывающий код решает,
    что делать (для выписки — оставить как «не разнесено», для реестра —
    показать ошибку и предложить разнести вручную).

    Разносится ПОЛНАЯ сумма, поступившая по банку (amount) — не за вычетом
    комиссии банка, если банк её удерживает: комиссия — расход кооператива,
    а не недоплата члена (тот же принцип, что у PaymentRegistryEntry.amount
    vs .credited_amount/.fee_amount).

    Исключение — garage_amount: сумма для гаражного счёта (электричество),
    если она своя. Реестр платежей передаёт сюда сумму ЗАЧИСЛЕНИЯ (за
    вычетом комиссии банка), строки выписки — полную сумму за вычетом %
    комиссии своего расчётного счёта (accounting.amount_without_bank_fee):
    к оплате за электричество выставляется долг уже с надбавкой на
    комиссию (реестр начислений и ПД-4, см. accounting.amount_with_bank_fee),
    и полная сумма дала бы гаражу переплату на размер этой надбавки."""
    kind, target, resolved_account_number = _resolve_target(
        account_number, payer_name, purpose, payer_account=payer_account,
        strict_account_number=strict_account_number,
    )
    if kind is None:
        return None, None

    if kind == "garage" and garage_amount is not None:
        amount = garage_amount
    payment = (
        Payment(account_id=target.id, date=date, amount=amount, comment=comment) if kind == "member"
        else Payment(garage_id=target.id, date=date, amount=amount, comment=comment)
    )
    database.db_session.add(payment)
    database.db_session.flush()
    if kind == "member":
        reallocate_member_charges(target)
        notifications.notify(
            notifications.user_for_person(target.person_id), "payment",
            "Платёж зачтён на ваш счёт",
            f"На счёт {target.account_number} зачтён платёж {audit.format_amount(amount)} ₽ "
            f"от {audit.format_date(date)} (банковская выписка).",
            url=notifications.path_for("finance.member_account_detail", account_id=target.id),
        )
    else:
        reallocate_garage_charges(target)
    return payment, resolved_account_number


def _unallocate_payment(payment: Payment) -> str:
    """Обратное к _allocate_payment_to_account: удаляет платёж, созданный
    разнесением строки выписки/записи реестра, и пересчитывает FIFO-зачёт
    на его счёте/гараже. Ссылка matched_payment_id у строки выписки или
    записи реестра обнуляется сама (ondelete="SET NULL", как и при удалении
    платежа с карточки счёта, см. finance.delete_member_payment) — строка
    возвращается в «не разнесён» и её можно разнести заново.

    Возвращает описание получателя платежа для аудита. Уведомление члену
    кооператива шлёт вызывающий код ПОСЛЕ commit — при разнесении ему
    сообщили «Платёж зачтён на ваш счёт», без парного сообщения деньги
    просто пропали бы из его кабинета без объяснения."""
    if payment.account_id is not None:
        member_account = payment.account
        target_label = f"счёт {member_account.account_number} ({member_account.person.short_name})"
        database.db_session.delete(payment)
        database.db_session.flush()
        reallocate_member_charges(member_account)
    else:
        garage = payment.garage
        target_label = f"гараж №{garage.number}"
        database.db_session.delete(payment)
        database.db_session.flush()
        reallocate_garage_charges(garage)
    return target_label


def _notify_unallocated(member_account: MemberAccount | None, amount: Decimal, date: dt.date) -> None:
    """member_account — None для платежа на гараж (там и при разнесении
    никого не уведомляли, см. _allocate_payment_to_account)."""
    if member_account is None:
        return
    notifications.notify(
        notifications.user_for_person(member_account.person_id), "payment",
        "Зачёт платежа отменён",
        f"Зачёт платежа {audit.format_amount(amount)} ₽ от {audit.format_date(date)} "
        f"на счёт {member_account.account_number} отменён правлением кооператива.",
        url=notifications.path_for("finance.member_account_detail", account_id=member_account.id),
    )


def _store_payment_registry_items(account: BankAccount, items: list) -> int:
    """Общая дедупликация по external_id для обоих источников реестра
    платежей — автоматического (fetch_payment_registry, через API) и
    ручного (upload_payment_registry_file, файл, скачанный из СберБизнес
    Онлайн вручную) — чтобы правило «не завести запись дважды» не
    расходилось между путями."""
    existing_ids = {
        row[0] for row in database.db_session.query(PaymentRegistryEntry.external_id)
        .filter_by(bank_account_id=account.id).all()
    }
    added = 0
    for item in items:
        if item.external_id in existing_ids:
            continue
        database.db_session.add(PaymentRegistryEntry(
            bank_account_id=account.id,
            external_id=item.external_id,
            payer_name=item.payer_name,
            account_number=item.account_number,
            amount=item.amount,
            operation_date=item.operation_date,
            payment_purpose=item.payment_purpose,
            credited_amount=getattr(item, "credited_amount", None),
            fee_amount=getattr(item, "fee_amount", None),
        ))
        added += 1
    return added


@bp.route("/registry/payments")
@roles_required(RoleEnum.BOARD)
def payment_registry(account_id):
    """
    Без date_from/date_to — весь реестр (обычный вход через «Реестр
    платежей» на странице банковских счетов); с ними — только записи за
    период.
    """
    account = _get_account(account_id)
    date_from = date_to = None
    if request.args.get("date_from"):
        date_from = dt.date.fromisoformat(request.args["date_from"])
    if request.args.get("date_to"):
        date_to = dt.date.fromisoformat(request.args["date_to"])

    query = database.db_session.query(PaymentRegistryEntry).filter_by(bank_account_id=account.id)
    if date_from:
        query = query.filter(PaymentRegistryEntry.operation_date >= date_from)
    if date_to:
        query = query.filter(PaymentRegistryEntry.operation_date <= date_to)
    entries = query.order_by(PaymentRegistryEntry.operation_date.desc(), PaymentRegistryEntry.id.desc()).all()

    allocation_targets = {
        entry.id: target for entry in entries
        if entry.matched_payment_id and (target := _allocation_target(entry.matched_payment))
    }

    return render_template(
        "cooperative/payment_registry.html", account=account, entries=entries,
        date_from=date_from, date_to=date_to, allocation_targets=allocation_targets,
        pending_entries=sum(1 for entry in entries if not entry.matched_payment_id),
    )


@bp.route("/registry/payments/upload", methods=["POST"])
@roles_required(RoleEnum.CHAIRMAN)
def upload_payment_registry_file(account_id):
    """
    Ручной путь для реестра платежей — на случай, если автоматический
    запрос через API недоступен для конкретного подключения (см.
    комментарий в app/bank_api/sberbank.py). Председатель скачивает файл(ы)
    реестра платежей в веб-интерфейсе СберБизнес Онлайн и загружает их
    здесь — можно выбрать сразу НЕСКОЛЬКО файлов (банк обычно отдаёт один
    файл на реестр/день, а разнести хочется весь накопленный период за
    один раз, не по одному файлу). **Файлы должны быть в кодировке
    Windows-1251 (cp1251)** — как их и отдаёт банк для этого канала (см.
    app/bank_api/registry_file.py); UTF-8-файл будет прочитан некорректно
    (кириллица превратится в «кракозябры»).

    Один плохой файл в пачке (пустой/не в том формате) не должен обрывать
    загрузку остальных — обрабатываем каждый независимо и считаем итоги
    по всем файлам сразу.
    """
    account = _get_account(account_id)
    file_storages = [f for f in request.files.getlist("registry_file") if f and f.filename]
    if not file_storages:
        flash(_("Файл реестра не выбран."), "danger")
        return redirect(url_for("bank_sync.payment_registry", account_id=account.id))

    fmt = build_registry_format(account)
    added = 0
    empty_files = []
    for file_storage in file_storages:
        content = file_storage.read()
        items = registry_file.parse_payment_registry_file(content, fmt)
        if not items:
            empty_files.append(file_storage.filename)
            continue
        added += _store_payment_registry_items(account, items)

    if added == 0:
        flash(
            _("Ни в одном из {n} файлов не найдено ни одной корректной строки — "
              "проверьте, что файлы в кодировке Windows-1251.").format(n=len(file_storages)),
            "warning",
        )
        return redirect(url_for("bank_sync.payment_registry", account_id=account.id))

    audit.record(
        "bank_api.payment_registry_upload", entity_type="bank_account", entity_id=account.id,
        summary=f"Загружено файлов реестра платежей вручную для счёта {account.bank_name} "
                f"{account.checking_account}: {len(file_storages)} (успешно разобрано "
                f"{len(file_storages) - len(empty_files)}), {added} новых записей",
    )
    database.db_session.commit()
    extra = ""
    if empty_files:
        extra += " " + _("Пропущено файлов без корректных строк: {n} ({files}).").format(
            n=len(empty_files), files=", ".join(empty_files),
        )
    flash(
        _("Реестр платежей обновлён из {n} файл(ов): {added} новых записей.")
        .format(n=len(file_storages), added=added) + extra,
        "success",
    )
    return redirect(url_for("bank_sync.payment_registry", account_id=account.id))


@bp.route("/registry/payments/<int:entry_id>/allocate", methods=["POST"])
@roles_required(RoleEnum.CHAIRMAN)
def allocate_payment_registry_entry(account_id, entry_id):
    """
    Вызывается через AJAX со страницы реестра платежей (см.
    payment_registry.html) — тот же приём, что и на странице выписки
    (allocate_statement_line): обычный POST+redirect возвращал бы на
    верх страницы, а не туда, где была запись, — при длинном списке
    записей председателю приходилось заново прокручивать страницу после
    каждого разнесения. Роут отдаёт JSON при заголовке
    X-Requested-With; обычная форма (JS отключён) по-прежнему работает
    через redirect+flash.

    Поле формы account_number — та же ручная подсказка/переопределение,
    что и на странице выписки (см. allocate_statement_line): если
    председатель указал номер сам — используется строго он, без отката на
    поиск по имени плательщика при ошибке (см. strict_account_number в
    _allocate_payment_to_account); если поле пустое — берём номер,
    сохранённый при импорте записи (уже структурное поле файла реестра,
    не разбор текста), с откатом на поиск по имени, как раньше.
    """
    is_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest"

    def respond(success: bool, message: str, **extra):
        if is_ajax:
            return {"success": success, "message": message, **extra}
        flash(message, "success" if success else "danger")
        return redirect(url_for("bank_sync.payment_registry", account_id=account_id))

    account = _get_account(account_id)
    entry = database.db_session.get(PaymentRegistryEntry, entry_id)
    if entry is None or entry.bank_account_id != account.id:
        abort(404)
    if entry.matched_payment_id is not None:
        return respond(False, _("Эта запись уже разнесена."))

    override = (request.form.get("account_number") or "").strip()
    if override:
        account_number = override
        strict = True
    else:
        account_number = entry.account_number
        strict = False

    comment = _("Импорт из реестра платежей банка (id {id})").format(id=entry.external_id)
    payment, resolved_number = _allocate_payment_to_account(
        entry.operation_date, entry.amount, comment,
        account_number=account_number, payer_name=entry.payer_name, purpose=entry.payment_purpose,
        strict_account_number=strict, garage_amount=entry.credited_amount,
    )
    if payment is None:
        if strict:
            return respond(False, _("Лицевой счёт «{number}» не найден.").format(number=account_number))
        return respond(
            False,
            _("Не удалось найти лицевой счёт ни по номеру, ни по имени плательщика для этой записи реестра."),
        )

    entry.account_number = resolved_number
    entry.matched_payment_id = payment.id
    audit.record(
        "bank_api.payment_registry_allocate", entity_type="bank_account", entity_id=account.id,
        summary=f"Запись реестра платежей ({resolved_number}, {audit.format_amount(entry.amount)}) разнесена платежом",
    )
    database.db_session.commit()
    target = _allocation_target(payment)
    return respond(
        True, _("Платёж разнесён."), account_number=resolved_number,
        target_url=target[0] if target else None, target_title=target[1] if target else None,
    )


@bp.route("/registry/payments/<int:entry_id>/unallocate", methods=["POST"])
@roles_required(RoleEnum.CHAIRMAN)
def unallocate_payment_registry_entry(account_id, entry_id):
    """То же, что unallocate_statement_line, но для записи реестра платежей."""
    account = _get_account(account_id)
    entry = database.db_session.get(PaymentRegistryEntry, entry_id)
    if entry is None or entry.bank_account_id != account.id:
        abort(404)
    back = redirect(url_for(
        "bank_sync.payment_registry", account_id=account.id,
        date_from=request.form.get("date_from") or None, date_to=request.form.get("date_to") or None,
    ))
    payment = entry.matched_payment
    if payment is None:
        flash(_("Эта запись не разнесена."), "warning")
        return back

    member_account = payment.account
    target_label = _unallocate_payment(payment)
    audit.record(
        "bank_api.payment_registry_unallocate", entity_type="bank_account", entity_id=account.id,
        summary=f"Отменено разнесение записи реестра платежей ({audit.format_amount(entry.amount)} "
                f"от {audit.format_date(entry.operation_date)}) на {target_label}",
    )
    database.db_session.commit()
    _notify_unallocated(member_account, entry.amount, entry.operation_date)
    flash(_("Разнесение отменено — запись можно разнести заново."), "success")
    return back


@bp.route("/registry/payments/allocate-all", methods=["POST"])
@roles_required(RoleEnum.CHAIRMAN)
def allocate_all_payment_registry_entries(account_id):
    """
    «Разнести всё возможное одной кнопкой» — тот же приём, что для выписки
    (см. allocate_all_statement_lines), но для записей реестра платежей.
    Здесь проще: номер лицевого счёта уже сохранён при импорте самим
    форматом реестра (см. PaymentRegistryEntry.account_number), не нужно
    заново вытаскивать его регэкспом из свободного текста назначения —
    просто повторяем автоматическое разнесение (номер счёта → имя
    плательщика/лица для связи, см. _allocate_payment_to_account) для
    всех ещё не разнесённых записей разом.
    """
    account = _get_account(account_id)
    date_from = request.form.get("date_from") or None
    date_to = request.form.get("date_to") or None

    query = database.db_session.query(PaymentRegistryEntry).filter(
        PaymentRegistryEntry.bank_account_id == account.id,
        PaymentRegistryEntry.matched_payment_id.is_(None),
    )
    if date_from:
        query = query.filter(PaymentRegistryEntry.operation_date >= dt.date.fromisoformat(date_from))
    if date_to:
        query = query.filter(PaymentRegistryEntry.operation_date <= dt.date.fromisoformat(date_to))
    entries = query.all()

    allocated = 0
    for entry in entries:
        comment = _("Импорт из реестра платежей банка (id {id})").format(id=entry.external_id)
        payment, resolved_number = _allocate_payment_to_account(
            entry.operation_date, entry.amount, comment,
            account_number=entry.account_number, payer_name=entry.payer_name, purpose=entry.payment_purpose,
            garage_amount=entry.credited_amount,
        )
        if payment is not None:
            entry.matched_payment_id = payment.id
            allocated += 1

    if allocated:
        audit.record(
            "bank_api.payment_registry_bulk_allocate", entity_type="bank_account", entity_id=account.id,
            summary=f"Массовое разнесение реестра платежей счёта {account.bank_name} {account.checking_account}: "
                    f"{allocated} записей",
        )
    database.db_session.commit()
    remaining = len(entries) - allocated
    if allocated:
        flash(_("Разнесено: {n} записей.").format(n=allocated), "success")
    else:
        flash(_("Не удалось разнести ни одной записи — для оставшихся нужен ручной ввод номера счёта."), "warning")
    if remaining:
        flash(
            _("Осталось неразнесённых (нужен ручной ввод номера счёта): {n}.").format(n=remaining),
            "warning",
        )
    # Сохраняем активный фильтр по дате (см. payment_registry()) — иначе
    # редирект на голый URL сбросил бы его и показал весь реестр.
    return redirect(url_for(
        "bank_sync.payment_registry", account_id=account.id, date_from=date_from, date_to=date_to,
    ))


