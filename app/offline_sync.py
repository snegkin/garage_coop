"""
Записи правления, сделанные без сети (оффлайн-страница /offline/, см.
app/offline.py), — приём с телефона и внесение в учёт.

Телефон копит записи в IndexedDB и, как только сайт снова доступен,
отправляет их пачкой (POST /offline/sync) в том порядке, в каком их
делали; при белых списках — файлом через Яндекс Диск (app/disk_exchange.py)
или бота MAX (app/offline_transfer.py), внесение то же (receive_entries). Каждая запись — FieldEntry с uuid от телефона: повтор той же
записи (связь оборвалась на середине) возвращает её прежний итог, а не
вносит второй раз.

Внесение — теми же функциями, что и формы сайта, с теми же проверками:
  reading          показания счётчика гаража (garages.record_electricity_reading;
                   дата — дата снятия на телефоне, по ней и тариф) + фото
  control_reading  показания контрольного счётчика
  meter            новый (заменённый) счётчик гаража
  payment          принятая оплата: электричество гаража или лицевой счёт.
                   Председатель и бухгалтер проводят её сразу, рядовой член
                   правления — «ждёт подтверждения» (на сайте платежи
                   вносят только они), по номеру квитанции
  person_create    новый человек (+ сразу собственник, совладелец или
                   лицо для связи гаража)
  person_edit      правка карточки: телефон присылает и старые значения
                   полей — если на сайте поле успели изменить, запись
                   ждёт разбора, чужая правка не затирается
  link             привязать человека к гаражу (собственник / контакт)
  unlink           снять собственника (как «удалить» на карточке гаража:
                   доли оставшихся пересчитываются, остаток счетов — за
                   выбывшим) или лицо для связи
  share            доля совладельца (со сверкой прежней, как person_edit)
  person_archive   человек в архив (те же права, что на сайте)
  garage_create    новый гараж (номер, площадь, приватизация, комментарий)
  garage_edit      правка гаража (со сверкой прежних значений)

Новый гараж или человек, созданный записью без сети, в следующих записях
указывается как «new:<uuid записи>» — сервер находит, что создала та
запись (_ref), даже если записи пришли разными пачками. Удаления нет —
человек уходит в архив; гараж из поля не удаляется.

Не прошедшее проверку не теряется: статус review, правление решает на
странице /offline/entries (повторить, отклонить, отметить сделанным на
сайте). Смену собственника при продаже (с архивом счетов прежнего и
переносом баланса) из поля не проводим — человек создаётся, а запись
ждёт, пока председатель оформит смену на сайте.
"""
import datetime as dt
import json
import os
import uuid as uuid_mod
from decimal import Decimal, InvalidOperation

from flask import Blueprint, abort, current_app, flash, g, jsonify, redirect, render_template, request, send_from_directory, url_for
from flask_wtf.csrf import generate_csrf

from . import audit, database
from .accounting import reallocate_garage_charges, reallocate_member_charges
from .auth import access_role, roles_required
from .i18n import translate as _, parse_decimal
from .images import shrink_image
from .person_names import same_name_persons
from .models import (
    ControlMeter, ControlMeterReading, ElectricityMeter, FieldEntry, Garage, GarageContact, GarageOwnership,
    MemberAccount, MeterPhoto, Payment, Person, Phone, RoleEnum,
)
from .permissions import is_board, is_privileged

bp = Blueprint("offline_sync", __name__, url_prefix="/offline")

KINDS = ("reading", "control_reading", "meter", "payment", "person_create", "person_edit", "link",
         "unlink", "share", "person_archive", "garage_create", "garage_edit")
PHOTO_EXT = {".jpg", ".jpeg", ".png", ".webp"}
MAX_ENTRIES = 200

KIND_LABELS = {
    "reading": "Показания счётчика", "control_reading": "Показания контрольного счётчика",
    "meter": "Новый счётчик", "payment": "Оплата", "person_create": "Новый человек",
    "person_edit": "Правка карточки", "link": "Привязка к гаражу", "unlink": "Снять с гаража",
    "share": "Доля совладельца", "person_archive": "В архив", "garage_create": "Новый гараж",
    "garage_edit": "Правка гаража",
}
STATUS_LABELS = {
    "applied": "внесено", "pending": "ждёт подтверждения", "review": "требует разбора",
    "rejected": "отклонено", "done": "сделано на сайте", "queued": "распознаётся по фото",
}
# Показания только фото, без числа (сфотографировали на обходе): сайт
# принимает запись сразу со статусом queued, распознаёт её задача cron
# (scripts/field_exchange.py, recognize_queued ниже). Уверенный
# результат вносится сам, сомнительный — на разбор с фото и вариантами.
SURE_METER = ("matched", "similar")
# Поля карточки, которые можно задать без сети. При правке — только те, что
# есть в слепке (у телефона есть их старое значение для сверки).
PERSON_FIELDS = ("full_name", "email", "telegram", "max_messenger", "comment")
PERSON_CREATE_EXTRA = (
    "registration_address", "residence_address", "birth_date", "passport_series", "passport_number",
    "passport_issue_date", "membership_start_date",
)
DATE_FIELDS = {"birth_date", "passport_issue_date", "membership_start_date"}


class EntryProblem(Exception):
    """Запись не внесена — текст для правления; status — review или pending."""

    def __init__(self, message: str, status: str = "review", keep: bool = False):
        super().__init__(message)
        self.status = status
        self.keep = keep  # то, что уже сделано до проблемы, оставить (новый человек без привязки)


# ---------------------------------------------------------------------------
# Разбор значений из payload
# ---------------------------------------------------------------------------

def _decimal(value, what: str) -> Decimal:
    try:
        return parse_decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise EntryProblem(f"Некорректное значение: {what}.")


def _date(value, what: str) -> dt.date:
    try:
        return dt.date.fromisoformat(str(value))
    except (ValueError, TypeError):
        raise EntryProblem(f"Некорректная дата: {what}.")


NEW_PREFIX = "new:"


def _ref(value, entity_type: str, what: str) -> int:
    """id из записи: число или «new:<uuid>» — то, что создала запись без
    сети с этим uuid (новый гараж, новый человек)."""
    if isinstance(value, str) and value.startswith(NEW_PREFIX):
        source = database.db_session.query(FieldEntry).filter_by(uuid=value[len(NEW_PREFIX):][:36]).first()
        if source is None or source.entity_type != entity_type or not source.entity_id:
            raise EntryProblem(f"{what} из записи без сети ещё не внесён — сначала разберите ту запись, потом повторите эту.")
        return source.entity_id
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _created_offline(value) -> bool:
    """Ссылка «new:<uuid>» — объект создан с этого же телефона, его
    серверной версии (с пометкой «внесено без сети» в комментарии) телефон
    не видел: сверять прежние значения не с чем."""
    return isinstance(value, str) and value.startswith(NEW_PREFIX)


def _garage(payload) -> Garage:
    garage = database.db_session.get(Garage, _ref(payload.get("garage_id"), "garage", "Новый гараж"))
    if garage is None:
        raise EntryProblem("Гараж не найден (удалён на сайте?).")
    return garage


def _person(person_id) -> Person:
    person = database.db_session.get(Person, _ref(person_id, "person", "Новый человек"))
    if person is None:
        raise EntryProblem("Человек не найден (удалён на сайте?).")
    return person


def _who(entry: FieldEntry) -> str:
    """Кто принял/записал. Телефон кладёт в запись имя того, кто её сделал:
    если отправил другой (первый вышел из учётной записи, не отправив) —
    видно обоих."""
    sender = entry.user.username if entry.user else "?"
    try:
        captured = json.loads(entry.payload).get("captured_by")
    except ValueError:
        captured = None
    if captured and captured != sender:
        return f"{captured} (отправил {sender})"
    return sender


def _upper_first(text: str) -> str:
    return text[:1].upper() + text[1:]


# payload.source: max — командой боту MAX, disk — файлом через Яндекс Диск
# (app/disk_exchange.py); нет — с сайта или файлом в MAX.
SOURCE_NOTES = {"max": "через MAX", "disk": "через Диск"}


def _source(entry: FieldEntry) -> str | None:
    try:
        return json.loads(entry.payload).get("source")
    except ValueError:
        return None


def _field_note(entry: FieldEntry, day: dt.date | None = None) -> str:
    """Пометка в комментарии: откуда запись и когда сделана."""
    when = (day or entry.captured_at.date()).strftime("%d.%m.%Y")
    how = SOURCE_NOTES.get(_source(entry), "без сети")
    return f"внесено {how} ({_who(entry)}, {when})"


# ---------------------------------------------------------------------------
# Внесение по видам
# ---------------------------------------------------------------------------

def _apply_reading(entry: FieldEntry, p: dict) -> tuple[str, int, str]:
    from .garages import ReadingError, _current_meter, find_same_reading, record_electricity_reading

    garage = _garage(p)
    meter = _current_meter(garage)
    if meter is None:
        raise EntryProblem(f"У гаража №{garage.number} нет счётчика — сначала внесите счётчик.")
    if p.get("meter_number") and str(p["meter_number"]).strip() != meter.meter_number.strip():
        raise EntryProblem(
            f"Показания сняты со счётчика {p['meter_number']}, а у гаража №{garage.number} сейчас счётчик "
            f"{meter.meter_number}. Если счётчик заменили — внесите новый счётчик и повторите."
        )
    if not str(p.get("value") or "").strip() and entry.photo_path:
        raise EntryProblem("Впишите показания по фото.")
    value = _decimal(p.get("value"), "показания")
    day = _date(p.get("date"), "дата снятия")
    note = _field_note(entry, day) + (", распознано по фото" if p.get("recognized") else "")
    comment = (p.get("comment") or "").strip()
    comment = f"{comment} ({note})" if comment else _upper_first(note)
    photo = database.db_session.get(MeterPhoto, p["meter_photo_id"]) if p.get("meter_photo_id") else None
    # Те же показания ещё раз: фото — к уже внесённым, без фото — нечего вносить.
    with_photo = bool(photo is not None or entry.photo_path or p.get("with_photo"))
    reading = find_same_reading(meter, value, day, with_photo)
    same, amount = reading is not None, None
    if not same:
        try:
            reading, amount = record_electricity_reading(garage, meter, value, day, comment)
        except ReadingError as e:
            raise EntryProblem(str(e))
    if photo is not None:  # уже заведено распознаванием (recognize_photo_entry)
        photo.garage_id, photo.meter_id, photo.reading_id, photo.taken_date = garage.id, meter.id, reading.id, day
    elif entry.photo_path:
        database.db_session.add(MeterPhoto(
            uploaded_by_user_id=entry.user_id, file_path=entry.photo_path, garage_id=garage.id,
            meter_id=meter.id, reading_id=reading.id, taken_date=day,
        ))
    message = f"Гараж №{garage.number}: {value}" + (f", начислено {amount} ₽" if amount else "")
    if same:
        message += f" — показания от {reading.reading_date.strftime('%d.%m.%Y')} уже были" + (", фото приложено" if with_photo else "")
    return "electricity_reading", reading.id, message


def _apply_control_reading(entry: FieldEntry, p: dict) -> tuple[str, int, str]:
    node = database.db_session.get(ControlMeter, p.get("control_meter_id") or 0)
    if node is None:
        raise EntryProblem("Контрольный счётчик не найден (удалён на сайте?).")
    value = _decimal(p.get("value"), "показания")
    day = _date(p.get("date"), "дата снятия")
    if day > dt.date.today():
        raise EntryProblem("Дата снятия показаний не может быть в будущем.")
    previous = (
        database.db_session.query(ControlMeterReading)
        .filter_by(control_meter_id=node.id)
        .order_by(ControlMeterReading.reading_date.desc(), ControlMeterReading.id.desc())
        .first()
    )
    if previous is not None and value < previous.reading:
        raise EntryProblem(
            f"Показания не могут быть меньше предыдущих ({previous.reading.quantize(Decimal('0.01'))} "
            f"от {previous.reading_date.strftime('%d.%m.%Y')})."
        )
    comment = (p.get("comment") or "").strip()
    reading = ControlMeterReading(
        control_meter_id=node.id, reading=value, reading_date=day,
        comment=f"{comment} ({_field_note(entry, day)})" if comment else _upper_first(_field_note(entry, day)),
    )
    database.db_session.add(reading)
    database.db_session.flush()
    audit.record(
        "control_meter.reading_add", f"Внесены показания узла «{node.name}»: {value} (без сети)",
        entity_type="control_meter", entity_id=node.id,
    )
    return "control_meter_reading", reading.id, f"«{node.name}»: {value}"


def _apply_meter(entry: FieldEntry, p: dict) -> tuple[str, int, str]:
    from .garages import _current_meter

    garage = _garage(p)
    number = (p.get("meter_number") or "").strip()
    if not number:
        raise EntryProblem("Не указан номер счётчика.")
    current = _current_meter(garage)
    if current is not None and current.meter_number.strip() == number:
        return "electricity_meter", current.id, f"Гараж №{garage.number}: счётчик {number} уже внесён"
    installed = _date(p["installed_date"], "дата установки") if p.get("installed_date") else entry.captured_at.date()
    if current is not None and current.installed_date and installed < current.installed_date:
        raise EntryProblem(
            f"Дата установки раньше установки нынешнего счётчика {current.meter_number} "
            f"({current.installed_date.strftime('%d.%m.%Y')})."
        )
    comment = (p.get("comment") or "").strip()
    meter = ElectricityMeter(
        garage_id=garage.id, meter_number=number, installed_date=installed,
        sealed_date=_date(p["sealed_date"], "дата опломбировки") if p.get("sealed_date") else None,
        initial_reading=_decimal(p["initial_reading"], "начальные показания") if p.get("initial_reading") not in (None, "") else None,
        meter_seal_number=(p.get("meter_seal_number") or "").strip() or None,
        breaker_seal_number=(p.get("breaker_seal_number") or "").strip() or None,
        comment=f"{comment} ({_field_note(entry)})" if comment else _upper_first(_field_note(entry)),
    )
    database.db_session.add(meter)
    database.db_session.flush()
    audit.record(
        "electricity_meter.add", f"Добавлен счётчик гаража №{garage.number}: {number} (без сети)",
        entity_type="garage", entity_id=garage.id,
    )
    return "electricity_meter", meter.id, f"Гараж №{garage.number}: счётчик {number}"


def _payment_comment(entry: FieldEntry, p: dict) -> str:
    parts = [f"Наличные, квитанция №{entry.receipt_number}" if entry.receipt_number else "Наличные"]
    parts.append(f"принял {_who(entry)} " + SOURCE_NOTES.get(_source(entry), "без сети"))
    if p.get("payer_name"):
        parts.append(f"плательщик {p['payer_name']}")
    text = ", ".join(parts)
    if (p.get("comment") or "").strip():
        text += f": {p['comment'].strip()}"
    return text


def _apply_payment(entry: FieldEntry, p: dict, confirm: bool = False) -> tuple[str, int, str]:
    from . import notifications
    from .i18n import fmt2, format_date

    amount = _decimal(p.get("amount"), "сумма")
    if amount <= 0:
        raise EntryProblem("Сумма оплаты должна быть больше нуля.")
    day = _date(p.get("date"), "дата оплаты")
    target = p.get("target")
    allowed = entry.user is not None and access_role(entry.user) in (RoleEnum.CHAIRMAN, RoleEnum.ACCOUNTANT)
    if not (allowed or confirm):
        raise EntryProblem(
            f"Принято {amount} ₽ (квитанция №{entry.receipt_number}). Проводит председатель или бухгалтер.",
            status="pending",
        )
    comment = _payment_comment(entry, p)
    if target == "electricity":
        garage = _garage(p)
        try:
            payer = _ref(p.get("payer_person_id"), "person", "Плательщик") if p.get("payer_person_id") else None
        except EntryProblem:
            payer = None
        payment = Payment(
            garage_id=garage.id, date=day, amount=amount, comment=comment,
            payer_person_id=payer if payer and database.db_session.get(Person, payer) else None,
        )
        database.db_session.add(payment)
        database.db_session.flush()
        reallocate_garage_charges(garage)
        audit.record(
            "payment.create", entity_type="garage", entity_id=garage.id,
            summary=f"Платёж {audit.format_amount(amount)} на гараж №{garage.number} от {audit.format_date(day)}"
                    f" (наличные без сети, квитанция №{entry.receipt_number})",
        )
        return "payment", payment.id, f"Электричество, гараж №{garage.number}: {amount} ₽"
    if target == "account":
        account = database.db_session.get(MemberAccount, p.get("account_id") or 0)
        if account is None or account.is_archived:
            raise EntryProblem("Лицевой счёт не найден или закрыт — внесите оплату на сайте на нужный счёт.")
        payment = Payment(account_id=account.id, date=day, amount=amount,
                          comment=f"Л/С {account.account_number}: {comment}")
        database.db_session.add(payment)
        database.db_session.flush()
        reallocate_member_charges(account)
        audit.record(
            "payment.create", entity_type="member_account", entity_id=account.id,
            summary=f"Платёж {audit.format_amount(amount)} на счёт {account.account_number} "
                    f"({account.person.short_name}) от {audit.format_date(day)}"
                    f" (наличные без сети, квитанция №{entry.receipt_number})",
        )
        try:
            notifications.notify(
                notifications.user_for_person(account.person_id), "payment", "Платёж зачтён на ваш счёт",
                f"На счёт {account.account_number} зачтён платёж {fmt2(amount)} ₽ от {format_date(day)}.",
                url=notifications.path_for("finance.member_account_detail", account_id=account.id),
            )
        except Exception:  # уведомление — не повод не провести платёж
            current_app.logger.exception("field entry %s: payment notification failed", entry.uuid)
        return "payment", payment.id, f"{account.fee_type.name}, счёт {account.account_number}: {amount} ₽"
    raise EntryProblem("Не указано, за что оплата.")


def _link(entry: FieldEntry, person: Person, link: dict | None) -> str:
    """Привязка человека к гаражу из записи (новый человек или «link»).
    Возвращает текст итога; смена собственника — EntryProblem."""
    from .garages import add_garage_contact, add_garage_owner

    if not link or not link.get("garage_id"):
        return ""
    garage = _garage(link)
    role = link.get("role")
    if role == "contact":
        exists = database.db_session.query(GarageContact).filter_by(garage_id=garage.id, person_id=person.id).first()
        if exists is None:
            add_garage_contact(garage, person.id, (link.get("relation") or "").strip() or None, bool(link.get("tenant")))
        return f"лицо для связи гаража №{garage.number}"
    if role in ("owner", "coowner"):
        owners = database.db_session.query(GarageOwnership).filter_by(garage_id=garage.id).all()
        if role == "owner" and any(o.person_id != person.id for o in owners):
            raise EntryProblem(
                f"У гаража №{garage.number} уже есть собственник. Если гараж продан — оформите смену "
                f"собственника на сайте; если это совладелец — повторите, указав долю."
            )
        share = _decimal(link.get("share") or "1", "доля")
        if not (0 < share <= 1):
            raise EntryProblem("Доля должна быть больше 0 и не больше 1.")
        add_garage_owner(garage, person.id, share, _field_note(entry), entry.user_id)
        return f"собственник гаража №{garage.number}" + (f", доля {share}" if share != 1 else "")
    if role == "replace":
        raise EntryProblem(
            f"Смена собственника гаража №{garage.number} (продажа): оформите её на сайте на карточке гаража "
            f"— там же архив счетов прежнего собственника и перенос баланса."
        )
    raise EntryProblem("Не указано, кем человек приходится гаражу.")


def _same_name(name: str) -> Person | None:
    """Человек с тем же ФИО — без учёта регистра и «ё»/«е»."""
    same = same_name_persons(name)
    return same[0] if same else None


def _apply_person_create(entry: FieldEntry, p: dict) -> tuple[str, int, str]:
    fields = p.get("fields") or {}
    name = " ".join((fields.get("full_name") or "").split())
    if not name:
        raise EntryProblem("Не указаны фамилия, имя и отчество.")
    person = None
    if entry.entity_type == "person" and entry.entity_id:  # человек уже создан прошлой попыткой
        person = database.db_session.get(Person, entry.entity_id)
    if person is None:
        same = _same_name(name)
        if same is not None and not p.get("allow_duplicate"):
            raise EntryProblem(
                f"Человек «{name}» уже есть в реестре — проверьте, не он ли это. Если это другой человек "
                f"с тем же именем — «Повторить всё равно»."
            )
        person = Person(full_name=name)
        for key in PERSON_FIELDS[1:] + PERSON_CREATE_EXTRA:
            value = fields.get(key)
            if isinstance(value, str):
                value = value.strip()
            if not value:
                continue
            setattr(person, key, _date(value, key) if key in DATE_FIELDS else value)
        note = _upper_first(_field_note(entry))
        person.comment = f"{person.comment}\n{note}" if person.comment else note
        database.db_session.add(person)
        database.db_session.flush()
        for number in p.get("phones") or []:
            if str(number).strip():
                database.db_session.add(Phone(person_id=person.id, number=str(number).strip()))
        audit.record("person.create", entity_type="person", entity_id=person.id,
                     summary=f"Добавлен человек: {person.full_name} (без сети)")
        # Человек остаётся, даже если привязка ниже уйдёт на разбор.
        entry.entity_type, entry.entity_id = "person", person.id
    link_point = database.db_session.begin_nested()
    try:
        linked = _link(entry, person, p.get("link"))
    except EntryProblem as problem:
        link_point.rollback()
        raise EntryProblem(f"Человек «{person.full_name}» внесён в реестр, но не привязан к гаражу. {problem}", keep=True)
    link_point.commit()
    return "person", person.id, person.full_name + (f": {linked}" if linked else "")


def _phones_value(person: Person) -> list[str]:
    return [ph.number for ph in person.phones]


def _apply_person_edit(entry: FieldEntry, p: dict, force: bool = False) -> tuple[str, int, str]:
    person = _person(p.get("person_id"))
    changes = p.get("changes") or {}
    conflicts = []
    for key, pair in changes.items():
        if key not in PERSON_FIELDS + ("phones",):
            continue
        old, new = pair
        current = _phones_value(person) if key == "phones" else getattr(person, key)
        norm = (lambda v: [str(x).strip() for x in v or []]) if key == "phones" else (lambda v: (v or "").strip())
        if norm(current) not in (norm(old), norm(new)):
            conflicts.append((key, current, new))
    if conflicts and not force and not _created_offline(p.get("person_id")):
        raise EntryProblem("Пока вы были без сети, на сайте изменили: " + "; ".join(
            f"{k}: на сайте «{', '.join(c) if isinstance(c, list) else c or '—'}», у вас «{', '.join(n) if isinstance(n, list) else n or '—'}»"
            for k, c, n in conflicts
        ) + ". «Применить мои» — записать ваши значения.")
    changed = []
    for key, (old, new) in changes.items():
        if key == "phones":
            for phone in list(person.phones):
                database.db_session.delete(phone)
            for number in new or []:
                if str(number).strip():
                    database.db_session.add(Phone(person_id=person.id, number=str(number).strip()))
            changed.append(key)
        elif key in PERSON_FIELDS:
            value = (new or "").strip() or None
            if key == "full_name" and not value:
                continue
            setattr(person, key, value)
            changed.append(key)
    audit.record("person.edit", entity_type="person", entity_id=person.id,
                 summary=f"Изменена карточка человека: {person.full_name} (без сети)")
    return "person", person.id, person.full_name


def _apply_link(entry: FieldEntry, p: dict) -> tuple[str, int, str]:
    person = _person(p.get("person_id"))
    return "person", person.id, f"{person.full_name}: {_link(entry, person, p.get('link'))}"


def _apply_unlink(entry: FieldEntry, p: dict) -> tuple[str, int, str]:
    from .garages import _remove_owner_and_redistribute

    garage = _garage(p)
    person = _person(p.get("person_id"))
    reason = (p.get("reason") or "").strip()
    note = _field_note(entry)
    if p.get("role") == "contact":
        contacts = database.db_session.query(GarageContact).filter_by(garage_id=garage.id, person_id=person.id).all()
        for contact in contacts:
            database.db_session.delete(contact)
        if contacts:
            database.db_session.expire(garage, ["contacts"])
            audit.record("garage_contact.remove", entity_type="garage", entity_id=garage.id,
                         summary=f"Гараж №{garage.number}: удалено лицо для связи {person.full_name} ({note})")
            return "garage", garage.id, f"{person.full_name} больше не лицо для связи гаража №{garage.number}"
        return "garage", garage.id, f"{person.full_name} уже не лицо для связи гаража №{garage.number}"
    if p.get("role") != "owner":
        raise EntryProblem("Не указано, кого снять: собственника или лицо для связи.")
    ownership = database.db_session.query(GarageOwnership).filter_by(garage_id=garage.id, person_id=person.id).first()
    if ownership is None:
        return "garage", garage.id, f"{person.full_name} уже не собственник гаража №{garage.number}"
    _remove_owner_and_redistribute(garage, ownership, f"{reason} ({note})" if reason else _upper_first(note),
                                   entry.user_id)
    database.db_session.flush()
    database.db_session.expire(garage, ["ownerships", "contacts"])
    return "garage", garage.id, f"{person.full_name} снят(а) с собственников гаража №{garage.number}"


def _apply_share(entry: FieldEntry, p: dict, force: bool = False) -> tuple[str, int, str]:
    from .models import GarageOwnershipEvent, GarageOwnershipEventType

    garage = _garage(p)
    person = _person(p.get("person_id"))
    ownership = database.db_session.query(GarageOwnership).filter_by(garage_id=garage.id, person_id=person.id).first()
    if ownership is None:
        raise EntryProblem(f"{person.full_name} уже не собственник гаража №{garage.number}.")
    share = _decimal(p.get("share"), "доля")
    if not (0 < share <= 1):
        raise EntryProblem("Доля должна быть больше 0 и не больше 1.")
    if ownership.share == share:
        return "garage", garage.id, f"Гараж №{garage.number}: доля {person.full_name} уже {share.normalize()}"
    old = p.get("old_share")
    if old not in (None, "") and _decimal(old, "прежняя доля") != ownership.share and not force:
        raise EntryProblem(f"Пока вы были без сети, долю {person.full_name} на сайте изменили: сейчас "
                           f"{ownership.share.normalize()}, у вас {share.normalize()}. «Применить мои» — записать вашу.")
    ownership.share = share
    database.db_session.add(GarageOwnershipEvent(
        garage_id=garage.id, person_id=person.id, event_type=GarageOwnershipEventType.SHARE_CHANGED,
        share=share, comment=_upper_first(_field_note(entry)), created_by_user_id=entry.user_id,
    ))
    audit.record("garage_owner.share_change",
                 f"Изменена доля собственника гаража №{garage.number}: {person.full_name} — {share} (без сети)",
                 entity_type="person", entity_id=person.id)
    return "garage", garage.id, f"Гараж №{garage.number}: доля {person.full_name} — {share.normalize()}"


def _apply_person_archive(entry: FieldEntry, p: dict) -> tuple[str, int, str]:
    from .persons import archive, archive_problem

    person = _person(p.get("person_id"))
    if person.is_archived:
        return "person", person.id, f"{person.full_name} уже в архиве"
    problem = archive_problem(person)
    if problem:
        raise EntryProblem(str(problem))
    reason = (p.get("reason") or "").strip() or None
    archive(person, reason, note=_field_note(entry))
    return "person", person.id, f"{person.full_name} — в архиве"


GARAGE_FIELDS = ("number", "area_sqm", "land_privatized", "comment")


def _garage_value(key: str, value):
    """Значение поля гаража из записи -> как в базе."""
    if key == "number":
        number = " ".join(str(value or "").split())
        if not number:
            raise EntryProblem("Не указан номер гаража.")
        return number
    if key == "area_sqm":
        area = _decimal(value, "площадь")
        if area <= 0:
            raise EntryProblem("Площадь должна быть больше нуля.")
        return area
    if key == "land_privatized":
        return bool(value)
    return (str(value or "")).strip() or None


def _number_taken(number: str, exclude_id: int | None = None) -> None:
    from .garages import _garage_number_taken

    if _garage_number_taken(number, exclude_id):
        raise EntryProblem(f"Гараж №{number} уже есть.")


def _apply_garage_create(entry: FieldEntry, p: dict) -> tuple[str, int, str]:
    from .garages import open_garage

    number = _garage_value("number", p.get("number"))
    _number_taken(number)
    comment = _garage_value("comment", p.get("comment"))
    note = _upper_first(_field_note(entry))
    garage = Garage(number=number, area_sqm=_garage_value("area_sqm", p.get("area_sqm")), coefficient=Decimal("1"),
                    land_privatized=_garage_value("land_privatized", p.get("land_privatized")),
                    comment=f"{comment}\n{note}" if comment else note)
    open_garage(garage)
    audit.record("garage.create", f"Создан гараж №{garage.number}, лицевой счёт открыт (без сети)",
                 entity_type="garage", entity_id=garage.id)
    return "garage", garage.id, f"Гараж №{garage.number}"


def _apply_garage_edit(entry: FieldEntry, p: dict, force: bool = False) -> tuple[str, int, str]:
    garage = _garage(p)
    changes = {k: v for k, v in (p.get("changes") or {}).items() if k in GARAGE_FIELDS and isinstance(v, list) and len(v) == 2}
    conflicts = []
    for key, (old, new) in changes.items():
        current = getattr(garage, key)
        old_v = _garage_value(key, old) if key != "number" or old else old
        new_v = _garage_value(key, new)
        if current not in (old_v, new_v):
            conflicts.append(f"{GARAGE_FIELD_NAMES[key]}: на сайте «{_shown(current)}», у вас «{_shown(new_v)}»")
    if conflicts and not force and not _created_offline(p.get("garage_id")):
        raise EntryProblem("Пока вы были без сети, на сайте изменили: " + "; ".join(conflicts)
                           + ". «Применить мои» — записать ваши значения.")
    for key, (_old, new) in changes.items():
        value = _garage_value(key, new)
        if key == "number":
            _number_taken(value, garage.id)
        setattr(garage, key, value)
    audit.record("garage.edit", f"Изменены данные гаража №{garage.number} (без сети)",
                 entity_type="garage", entity_id=garage.id)
    return "garage", garage.id, f"Гараж №{garage.number}: " + ", ".join(GARAGE_FIELD_NAMES[k] for k in changes)


GARAGE_FIELD_NAMES = {"number": "номер", "area_sqm": "площадь", "land_privatized": "приватизация земли",
                      "comment": "комментарий"}


def _shown(value) -> str:
    if isinstance(value, bool):
        return "да" if value else "нет"
    if isinstance(value, Decimal):
        return f"{value.normalize():f}"
    return value or "—"


def apply_entry(entry: FieldEntry, force: bool = False, confirm: bool = False) -> None:
    """Внести запись в учёт; итог — в entry.status/message/entity_*.
    Изменения — в savepoint: ошибка одной записи не трогает остальные."""
    p = json.loads(entry.payload)
    savepoint = database.db_session.begin_nested()
    try:
        if entry.kind == "reading":
            result = _apply_reading(entry, p)
        elif entry.kind == "control_reading":
            result = _apply_control_reading(entry, p)
        elif entry.kind == "meter":
            result = _apply_meter(entry, p)
        elif entry.kind == "payment":
            result = _apply_payment(entry, p, confirm=confirm)
        elif entry.kind == "person_create":
            if force:
                p["allow_duplicate"] = True
            result = _apply_person_create(entry, p)
        elif entry.kind == "person_edit":
            result = _apply_person_edit(entry, p, force=force)
        elif entry.kind == "link":
            result = _apply_link(entry, p)
        elif entry.kind == "unlink":
            result = _apply_unlink(entry, p)
        elif entry.kind == "share":
            result = _apply_share(entry, p, force=force)
        elif entry.kind == "person_archive":
            result = _apply_person_archive(entry, p)
        elif entry.kind == "garage_create":
            result = _apply_garage_create(entry, p)
        elif entry.kind == "garage_edit":
            result = _apply_garage_edit(entry, p, force=force)
        else:
            raise EntryProblem("Неизвестный вид записи.")
    except EntryProblem as problem:
        if problem.keep:
            savepoint.commit()
        else:
            savepoint.rollback()
        entry.status, entry.message = problem.status, str(problem)
        return
    savepoint.commit()
    entry.status = "applied"
    entry.entity_type, entry.entity_id, entry.message = result


# ---------------------------------------------------------------------------
# Приём с телефона
# ---------------------------------------------------------------------------

def _entry_result(entry: FieldEntry) -> dict:
    """Итог для телефона; entity_* — что создано (новый гараж или человек:
    телефон подменяет «new:<uuid>» настоящим id)."""
    return {"uuid": entry.uuid, "status": entry.status, "message": entry.message,
            "entity_type": entry.entity_type, "entity_id": entry.entity_id}


def _save_photo(file_storage) -> str | None:
    if not file_storage or not file_storage.filename:
        return None
    ext = os.path.splitext(file_storage.filename)[1].lower()
    if ext not in PHOTO_EXT:
        ext = ".jpg"
    stored = f"{uuid_mod.uuid4().hex}{ext}"
    path = os.path.join(current_app.config["UPLOAD_FOLDER"], stored)
    file_storage.save(path)
    shrink_image(path)
    return stored


# Сигнатуры картинок -> расширение (фото, пришедшее файлом через MAX, —
# только настоящая картинка, не что попало).
IMAGE_MAGIC = ((b"\xff\xd8\xff", ".jpg"), (b"\x89PNG", ".png"), (b"RIFF", ".webp"))


def save_photo_bytes(data: bytes | None) -> str | None:
    ext = next((e for magic, e in IMAGE_MAGIC if data and data.startswith(magic)), None)
    if ext is None or (ext == ".webp" and data[8:12] != b"WEBP"):
        return None
    stored = f"{uuid_mod.uuid4().hex}{ext}"
    path = os.path.join(current_app.config["UPLOAD_FOLDER"], stored)
    with open(path, "wb") as f:
        f.write(data)
    shrink_image(path)
    return stored


def _receipt_ok(value) -> str | None:
    text = str(value or "").strip()
    return text[:30] or None


def last_receipt_seq(user_id: int) -> int:
    """Последний номер квитанции этого человека (часть после дефиса) —
    телефон продолжает нумерацию с него (слепок, app/offline.py)."""
    numbers = database.db_session.query(FieldEntry.receipt_number).filter(
        FieldEntry.user_id == user_id, FieldEntry.receipt_number.isnot(None),
    ).all()
    best = 0
    for (number,) in numbers:
        tail = number.rsplit("-", 1)[-1]
        if tail.isdigit():
            best = max(best, int(tail))
    return best


@bp.route("/csrf")
def csrf_token():
    """CSRF-токен для отправки очереди — телефон берёт его прямо перед
    отправкой (оболочка /offline/ закеширована и своего токена не имеет)."""
    if g.user is None:
        return jsonify(error="login required"), 401
    resp = jsonify(token=generate_csrf())
    resp.headers["Cache-Control"] = "no-store"
    return resp


@bp.route("/sync", methods=["POST"])
def sync():
    if g.user is None:
        return jsonify(error="login required"), 401
    if not is_board():
        return jsonify(error="board only"), 403
    try:
        items = json.loads(request.form.get("entries") or "[]")
    except ValueError:
        return jsonify(error="bad entries"), 400
    if not isinstance(items, list) or len(items) > MAX_ENTRIES:
        return jsonify(error="bad entries"), 400
    results = receive_entries(items, lambda uid: _save_photo(request.files.get(f"photo_{uid}")))
    return jsonify(results=results, receipt_seq=last_receipt_seq(g.user.id))


def receive_entries(items: list, photo_for) -> list[dict]:
    """Принять пачку записей от g.user (с сайта — POST /offline/sync, через
    MAX — файлом, app/offline_transfer.py) и внести их по порядку.
    photo_for(uuid) -> имя сохранённого фото показаний или None.
    -> итоги [{uuid, status, message}]; каждая запись коммитится отдельно."""
    results = []
    for item in items:
        if not isinstance(item, dict):
            continue
        uid = str(item.get("uuid") or "")[:36]
        kind = item.get("kind")
        if not uid or kind not in KINDS or not isinstance(item.get("payload"), dict):
            results.append({"uuid": uid, "status": "rejected", "message": "Неизвестная запись."})
            continue
        entry = database.db_session.query(FieldEntry).filter_by(uuid=uid).first()
        if entry is not None:  # уже присылали — итог прежний
            results.append(_entry_result(entry))
            continue
        try:
            captured = dt.datetime.fromisoformat(str(item.get("captured_at"))[:19])
        except ValueError:
            captured = dt.datetime.now()
        entry = FieldEntry(
            uuid=uid, kind=kind, status="review", user_id=g.user.id, captured_at=captured,
            payload=json.dumps(item["payload"], ensure_ascii=False),
            receipt_number=_receipt_ok(item["payload"].get("receipt")) if kind == "payment" else None,
        )
        if kind == "reading":
            entry.photo_path = photo_for(uid)
        database.db_session.add(entry)
        database.db_session.flush()
        if kind == "reading" and entry.photo_path and not str(item["payload"].get("value") or "").strip():
            entry.status, entry.message = "queued", "Фото принято, показания распознаются на сайте."
        else:
            apply_entry(entry)
        database.db_session.commit()
        results.append(_entry_result(entry))
    return results


# ---------------------------------------------------------------------------
# Показания по фото без числа
# ---------------------------------------------------------------------------

def _photo_doubt(result: dict) -> str:
    """Почему не внесено само — текст для страницы разбора."""
    parts = list(result.get("warnings") or [])
    if not parts and result.get("meter_status") not in SURE_METER + ("handwritten",):
        parts.append("Номер счётчика на фото не прочитан — проверьте, тот ли это счётчик.")
    options = [o["value"] for o in result.get("options") or []][:4]
    if options:
        parts.append("Варианты: " + ", ".join(options) + ".")
    if not result.get("ocr_error"):  # там своё «введите вручную»
        parts.append("Впишите показания по фото и нажмите «Внести».")
    return " ".join(parts)


def recognize_photo_entry(entry: FieldEntry) -> None:
    """Распознать фото записи queued и внести уверенный результат; иначе —
    review с вариантами. Нужен контекст запроса (url_for и перевод в analyze)."""
    from .meter_photos import analyze, run_ocr

    p = json.loads(entry.payload)
    try:
        garage = _garage(p)
    except EntryProblem as problem:
        entry.status, entry.message = "review", str(problem)
        return
    photo = database.db_session.get(MeterPhoto, p["meter_photo_id"]) if p.get("meter_photo_id") else None
    if photo is None:
        path = os.path.join(current_app.config["UPLOAD_FOLDER"], entry.photo_path or "")
        ocr = run_ocr(path) if entry.photo_path and os.path.isfile(path) else {"error": "файл фото не найден"}
        try:
            taken = dt.date.fromisoformat(str(p.get("date")))
        except ValueError:
            taken = None
        photo = MeterPhoto(
            uploaded_by_user_id=entry.user_id, file_path=entry.photo_path or "", garage_id=garage.id,
            ocr_tokens=json.dumps(ocr["tokens"], ensure_ascii=False) if "tokens" in ocr else None,
            ocr_error=ocr.get("error"), taken_date=taken,
        )
        database.db_session.add(photo)
        database.db_session.flush()
        p["meter_photo_id"] = photo.id
    result = analyze(photo, [garage], garage_id=garage.id)
    photo.suggested_reading = Decimal(result["suggestion"]) if result["suggestion"] else None
    photo.suggested_meter_number = result["meter_number"] if result["meter_status"] in SURE_METER else None
    p["options"] = [o["value"] for o in result["options"]][:4]
    # Номер от руки не проверить по фото — гараж указан в самой записи.
    sure = (result["suggestion"] and result["meter_status"] in SURE_METER + ("handwritten",)
            and not result["warnings"])
    if not sure:
        entry.payload = json.dumps(p, ensure_ascii=False)
        entry.status, entry.message = "review", _photo_doubt(result)
        return
    p["value"], p["recognized"] = result["suggestion"], True
    entry.payload = json.dumps(p, ensure_ascii=False)
    apply_entry(entry)
    if entry.status == "applied":
        entry.message += " (распознано по фото)"
    else:
        entry.message = f"Распознано {result['suggestion']}, но не внесено: {entry.message}"


def recognize_queued(limit: int = 20) -> int:
    """Для cron: распознать записи queued (по одной, каждая — свой коммит)."""
    ids = [i for (i,) in database.db_session.query(FieldEntry.id).filter_by(status="queued")
           .order_by(FieldEntry.id).limit(limit)]
    for entry_id in ids:
        entry = database.db_session.get(FieldEntry, entry_id)
        with current_app.test_request_context():
            g.user = entry.user
            try:
                recognize_photo_entry(entry)
            except Exception as e:  # noqa: BLE001 — одна запись не держит остальные
                database.db_session.rollback()
                entry = database.db_session.get(FieldEntry, entry_id)
                entry.status, entry.message = "review", f"Распознать не удалось ({type(e).__name__}). Впишите показания по фото."
                current_app.logger.exception("field photo %s", entry_id)
            database.db_session.commit()
    return len(ids)


# ---------------------------------------------------------------------------
# Разбор правлением
# ---------------------------------------------------------------------------

def open_count() -> int:
    """Для колокольчика «Требует внимания» (app/attention.py): записи без
    сети, ждущие решения. Оплату к проведению видят председатель и
    бухгалтер, разбор остального — всё правление."""
    query = database.db_session.query(FieldEntry)
    if is_privileged():
        return query.filter(FieldEntry.status.in_(("review", "pending"))).count()
    return query.filter(FieldEntry.status == "review").count()


def _lookup(model, value, entity_type: str):
    """Для описания: объект по id или «new:<uuid>» (не найден — None)."""
    try:
        return database.db_session.get(model, _ref(value, entity_type, "")) if value else None
    except EntryProblem:
        return None


def describe(entry: FieldEntry) -> str:
    """Что записали — одной строкой для страницы разбора."""
    p = json.loads(entry.payload)
    garage = _lookup(Garage, p.get("garage_id") or (p.get("link") or {}).get("garage_id"), "garage")
    gnum = f"гараж №{garage.number}" if garage else ("новый гараж" if str(p.get("garage_id") or "").startswith(NEW_PREFIX) else "")
    person = _lookup(Person, p.get("person_id"), "person")
    pname = person.full_name if person else "?"
    if entry.kind == "reading":
        value = p.get("value") or ("по фото" if entry.photo_path else "—")
        return f"{gnum}, счётчик {p.get('meter_number') or '—'}: {value} на {p.get('date')}"
    if entry.kind == "control_reading":
        node = database.db_session.get(ControlMeter, p.get("control_meter_id") or 0)
        return f"«{node.name if node else '?'}»: {p.get('value')} на {p.get('date')}"
    if entry.kind == "meter":
        return f"{gnum}: счётчик {p.get('meter_number')}, начальные {p.get('initial_reading') or '—'}"
    if entry.kind == "payment":
        what = "электричество" if p.get("target") == "electricity" else "взнос"
        if p.get("target") == "account":
            acc = database.db_session.get(MemberAccount, p.get("account_id") or 0)
            if acc:
                what = f"{acc.fee_type.name}, счёт {acc.account_number}"
        return f"{p.get('amount')} ₽ — {what}, {gnum}, квитанция №{entry.receipt_number}, {p.get('date')}"
    if entry.kind == "person_create":
        return (p.get("fields") or {}).get("full_name", "") + (f" — {gnum}" if gnum else "")
    if entry.kind == "person_edit":
        return pname + ": " + ", ".join((p.get("changes") or {}).keys())
    if entry.kind == "link":
        return f"{pname} — {gnum}"
    if entry.kind == "unlink":
        return f"{pname} — {gnum}: снять " + ("лицо для связи" if p.get("role") == "contact" else "собственника") + (
            f" ({p['reason']})" if p.get("reason") else "")
    if entry.kind == "share":
        return f"{pname} — {gnum}: доля {p.get('share')} (была {p.get('old_share') or '—'})"
    if entry.kind == "person_archive":
        return pname + (f": {p['reason']}" if p.get("reason") else "")
    if entry.kind == "garage_create":
        return f"№{p.get('number')}, {p.get('area_sqm')} м²"
    if entry.kind == "garage_edit":
        return f"{gnum}: " + ", ".join(GARAGE_FIELD_NAMES.get(k, k) for k in (p.get("changes") or {}))
    return ""


@bp.route("/entries")
@roles_required(RoleEnum.BOARD)
def entries():
    show_all = request.args.get("all") == "1"
    query = database.db_session.query(FieldEntry)
    if show_all:
        query = query.filter(FieldEntry.received_at >= dt.datetime.now() - dt.timedelta(days=60))
    else:
        query = query.filter(FieldEntry.status.in_(("review", "pending", "queued")))
    rows = query.order_by(FieldEntry.received_at.desc(), FieldEntry.id.desc()).limit(500).all()
    return render_template(
        "offline/entries.html", rows=rows, show_all=show_all, describe=describe,
        kind_labels=KIND_LABELS, status_labels=STATUS_LABELS, entry_payload=lambda e: json.loads(e.payload),
    )


@bp.route("/entries/<int:entry_id>/<action>", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def entry_action(entry_id, action):
    entry = database.db_session.get(FieldEntry, entry_id)
    if entry is None:
        abort(404)
    if entry.status not in ("review", "pending", "queued"):
        flash(_("Эта запись уже разобрана."), "warning")
        return redirect(url_for("offline_sync.entries"))
    if entry.kind == "payment" and action in ("retry", "force") and not is_privileged():
        abort(403)
    if entry.kind == "reading" and action == "retry" and (request.form.get("value") or "").strip():
        # Показания вписаны на странице разбора (по фото) — вместо присланных.
        p = json.loads(entry.payload)
        p["value"] = request.form["value"].strip()
        p.pop("recognized", None)
        if request.form.get("date"):
            p["date"] = request.form["date"]
        entry.payload = json.dumps(p, ensure_ascii=False)
    if action in ("retry", "force"):
        apply_entry(entry, force=action == "force", confirm=entry.kind == "payment")
        if entry.status == "applied":
            entry.resolved_by_user_id, entry.resolved_at = g.user.id, dt.datetime.now()
            flash(_("Внесено: {result}", result=entry.message), "success")
        else:
            flash(entry.message, "danger")
    elif action in ("reject", "done"):
        reason = (request.form.get("reason") or "").strip()
        entry.status = "rejected" if action == "reject" else "done"
        entry.resolved_by_user_id, entry.resolved_at = g.user.id, dt.datetime.now()
        if reason:
            entry.message = f"{entry.message or ''}\n{reason}".strip()
        audit.record(
            "field_entry." + action, entity_type="field_entry", entity_id=entry.id,
            summary=f"Запись без сети ({KIND_LABELS.get(entry.kind, entry.kind)}, {_who(entry)}): "
                    f"{'отклонена' if action == 'reject' else 'отмечена сделанной на сайте'}"
                    + (f" — {reason}" if reason else ""),
        )
        flash(_("Запись отклонена.") if action == "reject" else _("Запись отмечена сделанной."), "success")
    else:
        abort(404)
    database.db_session.commit()
    return redirect(url_for("offline_sync.entries"))


@bp.route("/entries/<int:entry_id>/photo")
@roles_required(RoleEnum.BOARD)
def entry_photo(entry_id):
    """Фото к записи показаний — правлению для разбора."""
    entry = database.db_session.get(FieldEntry, entry_id)
    if entry is None or not entry.photo_path:
        abort(404)
    return send_from_directory(current_app.config["UPLOAD_FOLDER"], entry.photo_path)
