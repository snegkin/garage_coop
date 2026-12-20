"""Показания счётчиков по фото.

Председатель на обходе (или собственник у себя в гараже) фотографирует
счётчик телефоном прямо на сайте — в окне поверх любой страницы. Сайт находит на снимке надписи (OCR —
отдельным процессом, app/meter_ocr.py), узнаёт по номеру счётчика гараж
(app/meter_recognition.py) и предлагает показания. Человек проверяет их и
подтверждает одной кнопкой: показания вносятся с начислением так же, как
формой «Внести показания» на карточке гаража
(garages.record_electricity_reading), а фото остаётся при показаниях.

Кто что может — как с формой на карточке гаража: правление — любой гараж
и задним числом (дата съёмки из EXIF подставляется сама), собственник и
лицо для связи — свои гаражи и на сегодня. У собственника нескольких
гаражей гараж узнаётся по номеру счётчика на фото.

Правление тем же путём вносит показания контрольных счётчиков
(ControlMeter.meter_number — номер для узнавания) и может загрузить сразу
пачку фото с обхода: каждое само относится к своему гаражу или узлу.

Распознавание необязательно: если OCR на сервере не установлен
(rapidocr) или не справился, фото всё равно сохраняется, а показания
вводятся вручную.
"""
import datetime as dt
import json
import os
import subprocess
import threading
import uuid
from decimal import Decimal, InvalidOperation

from flask import Blueprint, abort, current_app, g, jsonify, redirect, render_template, request, send_from_directory, url_for

from . import database
from .auth import login_required
from .control_meters import ControlReadingError, record_control_reading
from .garages import (
    ReadingError, _current_meter, find_same_reading, latest_reading, reading_message, record_electricity_reading,
)
from .i18n import parse_decimal, translate as _
from .images import shrink_image
from .meter_recognition import digits_only, extract_numbers, match_meter, reading_options
from .models import (
    ControlMeter, ControlMeterReading, ElectricityReading, FieldEntry, Garage, GarageContact, GarageOwnership, MeterPhoto,
    garage_sort_key,
)
from .permissions import is_board, is_owner_or_board
from .rate_limit import limiter

bp = Blueprint("meter_photos", __name__, url_prefix="/electricity/photo")

ALLOWED_EXT = {".jpg", ".jpeg", ".png", ".webp"}
OCR_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "meter_ocr.py")
# Один снимок за раз на процесс сайта: распознавание занимает оба ядра
# сервера на несколько секунд, параллельные только мешали бы друг другу.
_ocr_lock = threading.Lock()
# Неподтверждённые фото человека старше этого удаляются при его следующей загрузке.
STALE_UNCONFIRMED = dt.timedelta(days=1)

WARNING_TEXTS = {
    "not_above_previous": "не больше предыдущих",
    "too_high": "слишком большой расход",
}


def _warning_text(code):
    return _(WARNING_TEXTS[code]) if code in WARNING_TEXTS else code


def available_garages():
    """Гаражи с текущим счётчиком (кроме отключённых от сети), по которым человек может вносить
    показания (те же права, что permissions.is_owner_or_board)."""
    session = database.db_session
    if is_board():
        garages = session.query(Garage).all()
    elif g.user.person_id is None:
        garages = []
    else:
        ids = {o.garage_id for o in session.query(GarageOwnership).filter_by(person_id=g.user.person_id)}
        ids |= {c.garage_id for c in session.query(GarageContact).filter_by(person_id=g.user.person_id)}
        garages = session.query(Garage).filter(Garage.id.in_(ids)).all() if ids else []
    result = [garage for garage in garages if _current_meter(garage) is not None and not garage.power_off]
    return sorted(result, key=garage_sort_key)


def available_control_meters():
    """Контрольные счётчики — показания по ним вносит только правление."""
    if not is_board():
        return []
    return sorted(database.db_session.query(ControlMeter).all(), key=lambda n: n.name.lower())


class Target:
    """Счётчик, к которому может относиться фото: гаража (key "g<id>") или
    контрольный (key "c<id>")."""

    def __init__(self, obj):
        self.obj = obj
        self.is_control = isinstance(obj, ControlMeter)
        self.key = f"{'c' if self.is_control else 'g'}{obj.id}"
        self.meter = None if self.is_control else _current_meter(obj)
        self.meter_number = obj.meter_number if self.is_control else self.meter.meter_number
        # Рукописный номер по фото не ищется (ElectricityMeter.serial_handwritten).
        self.handwritten = not self.is_control and bool(self.meter.serial_handwritten)

    @property
    def label(self):
        if self.is_control:
            return self.obj.name
        return _("Гараж №{number}", number=self.obj.number)


def _targets(garages, control_meters):
    return [Target(garage) for garage in garages] + [Target(node) for node in control_meters]


def parse_target_key(key):
    """("g"|"c", id) из "g5"/"c3" или (None, None)."""
    if key and key[0] in "gc" and key[1:].isdigit():
        return key[0], int(key[1:])
    return None, None


def run_ocr(path):
    """Надписи на фото: dict из app/meter_ocr.py или {"error": ...}.
    Python для OCR — METER_OCR_PYTHON (можно отдельный venv), по умолчанию
    тот же, что у сайта."""
    python = current_app.config.get("METER_OCR_PYTHON")
    if not python:
        return {"error": "OCR disabled"}
    timeout = current_app.config.get("METER_OCR_TIMEOUT", 60)
    with _ocr_lock:
        try:
            proc = subprocess.run(
                [python, "-I", OCR_SCRIPT, path], capture_output=True, text=True, timeout=timeout,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            return {"error": f"{type(e).__name__}: {e}"}
    try:
        out = json.loads(proc.stdout.strip().splitlines()[-1]) if proc.stdout.strip() else {}
    except (ValueError, IndexError):
        out = {}
    if proc.returncode != 0 or "tokens" not in out:
        detail = out.get("error") or (proc.stderr or "").strip().splitlines()[-1:] or ["?"]
        return {"error": detail if isinstance(detail, str) else detail[0]}
    return out


def _avg_daily_from(points, start=None):
    """Обычный расход, кВт·ч/сутки: points — [(дата, показание)] от новых к
    старым; последнее показание против самого раннего в пределах ~400 дней,
    а если показание одно — против start (дата и показание при установке)."""
    if not points:
        return None
    last = points[0]
    earliest = None
    for point in points[1:]:
        if (last[0] - point[0]).days > 400:
            break
        earliest = point
    earliest = earliest or start
    if earliest is None:
        return None
    days = (last[0] - earliest[0]).days
    if days <= 0 or last[1] <= earliest[1]:
        return None
    return (last[1] - earliest[1]) / days


def _avg_daily(meter):
    readings = (
        database.db_session.query(ElectricityReading)
        .filter_by(meter_id=meter.id)
        .order_by(ElectricityReading.reading_date.desc(), ElectricityReading.id.desc())
        .all()
    )
    start = None
    if meter.installed_date is not None and meter.initial_reading is not None:
        start = (meter.installed_date, meter.initial_reading)
    return _avg_daily_from([(r.reading_date, r.reading) for r in readings], start)


def _baseline(target):
    """(показание, дата, обычный расход в сутки) — от чего считать расход."""
    if target.is_control:
        readings = (
            database.db_session.query(ControlMeterReading)
            .filter_by(control_meter_id=target.obj.id)
            .order_by(ControlMeterReading.reading_date.desc(), ControlMeterReading.id.desc())
            .all()
        )
        if not readings:
            return None, None, None
        points = [(r.reading_date, r.reading) for r in readings]
        return readings[0].reading, readings[0].reading_date, _avg_daily_from(points)
    meter = target.meter
    previous = latest_reading(meter)
    if previous:
        return previous.reading, previous.reading_date, _avg_daily(meter)
    return meter.initial_reading, meter.installed_date, _avg_daily(meter)


def analyze(photo, garages, garage_id=None, control_meters=(), target_key=None):
    """Что показать человеку по фото: счётчик (гаража или контрольный),
    номер, предыдущие показания и варианты показаний. garage_id /
    target_key — счётчик, выбранный вручную (иначе — по номеру на фото, а
    если счётчик у человека один — он)."""
    tokens = json.loads(photo.ocr_tokens) if photo.ocr_tokens else []
    numbers = extract_numbers(tokens)
    targets = _targets(garages, control_meters)
    by_key = {t.key: t for t in targets}
    match = match_meter(
        numbers, [(i, t.meter_number) for i, t in enumerate(targets) if t.meter_number and not t.handwritten],
    )
    matched = targets[match.meter_id] if match else None

    warnings = []
    if target_key is None and garage_id:
        target_key = f"g{garage_id}"
    chosen = by_key.get(target_key) if target_key else None
    if chosen is None:
        chosen = matched or (targets[0] if len(targets) == 1 else None)

    result = {
        "photo_id": photo.id,
        "photo_url": url_for("meter_photos.photo_file", photo_id=photo.id),
        "ocr_error": bool(photo.ocr_error),
        "found_text": " · ".join(t["text"].strip() for t in tokens[:12]) if tokens else "",
        "target": chosen.key if chosen else None,
        "target_label": chosen.label if chosen else None,
        "garage_id": chosen.obj.id if chosen and not chosen.is_control else None,
        "control_meter_id": chosen.obj.id if chosen and chosen.is_control else None,
        "meter_number": None,
        "meter_status": "none",
        "baseline": None,
        "baseline_date": None,
        "options": [],
        "suggestion": None,
        # Правлению — дата съёмки (сфотографировали на обходе, вносят позже).
        "reading_date": (
            photo.taken_date if photo.taken_date and photo.taken_date <= dt.date.today() else dt.date.today()
        ).isoformat(),
        "warnings": warnings,
    }
    if photo.ocr_error:
        warnings.append(_("Распознать фото не удалось — введите показания вручную."))
    if chosen is None:
        if not photo.ocr_error:
            warnings.append(
                _("Номер счётчика на фото не найден среди счётчиков — выберите счётчик.") if control_meters
                else _("Номер счётчика на фото не найден среди ваших счётчиков — выберите гараж.")
            )
        return result

    result["meter_number"] = chosen.meter_number
    if chosen.handwritten:
        # Номер от руки: не сверяется ни с фото, ни с другими счётчиками.
        result["meter_status"] = "handwritten"
    elif matched is chosen:
        result["meter_status"] = "matched" if match.score == 1 else "similar"
    elif matched is not None:
        result["meter_status"] = "other"
        warnings.append(_(
            "Номер на фото — счётчик «{found}», а выбран «{chosen}».",
            found=matched.label, chosen=chosen.label,
        ))
    elif not photo.ocr_error:
        known = digits_only(chosen.meter_number)
        if known and any(len(n.digits) >= 5 for n in numbers):
            result["meter_status"] = "not_found"
            warnings.append(_("Номер счётчика {number} на фото не найден — проверьте, тот ли это счётчик.", number=chosen.meter_number))

    baseline, baseline_date, avg_daily = _baseline(chosen)
    result["baseline"] = str(baseline) if baseline is not None else None
    result["baseline_date"] = baseline_date.isoformat() if baseline_date else None
    days = (dt.date.today() - baseline_date).days if baseline_date else None

    options = reading_options(
        numbers,
        serial_digits=(match.found if match and not chosen.handwritten else digits_only(chosen.meter_number)) or None,
        baseline=baseline, days=days, avg_daily=avg_daily,
    )
    result["options"] = [
        {
            "value": str(o.value), "text": o.text, "tenths": o.tenths_assumed,
            "warnings": [_warning_text(w) for w in o.warnings],
        }
        for o in options[:6]
    ]
    if options and not options[0].warnings:
        result["suggestion"] = str(options[0].value)
    elif not photo.ocr_error:
        warnings.append(_("Показания на фото уверенно не найдены — проверьте значение."))
    return result


def _photo_for_user(photo_id):
    photo = database.db_session.get(MeterPhoto, photo_id)
    if photo is None:
        abort(404)
    if not is_board() and photo.uploaded_by_user_id != g.user.id:
        abort(403)
    return photo


@bp.route("/")
@login_required
def index():
    """Отдельной страницы нет: ссылки сюда открывают окно поверх текущей
    (static/meter_photo.js). Прямой заход — на карточку счётчика (или на
    главную), где окно откроется само по #meter-photo."""
    kind, target_id = parse_target_key(_requested_target())
    if kind == "g":
        page = url_for("garages.detail", garage_id=target_id, tab="account")
    elif kind == "c" and is_board():
        page = url_for("control_meters.detail", node_id=target_id)
    else:
        return redirect(url_for("main.index") + "#meter-photo")
    return redirect(f"{page}#meter-photo={kind}{target_id}")


@bp.route("/dialog")
@login_required
def dialog():
    """Содержимое окна загрузки — с текущим списком счётчиков человека."""
    return render_template(
        "meter_photos/_dialog.html",
        garages=[(garage, _current_meter(garage)) for garage in available_garages()],
        control_meters=available_control_meters(),
        today=dt.date.today(),
    )


def _requested_target():
    """Выбранный вручную счётчик: target ("g5"/"c3") или garage_id."""
    key = request.values.get("target")
    if not key and request.values.get("garage_id", type=int):
        key = f"g{request.values.get('garage_id', type=int)}"
    return key or None


@bp.route("/recognize", methods=["POST"])
@login_required
@limiter.limit("30 per minute")
def recognize():
    garages, control_meters = available_garages(), available_control_meters()
    if not garages and not control_meters:
        return jsonify(ok=False, error=_("У вас нет гаражей со счётчиком.")), 403
    file_storage = request.files.get("photo")
    ext = os.path.splitext(file_storage.filename or "")[1].lower() if file_storage else ""
    if not file_storage or ext not in ALLOWED_EXT:
        return jsonify(ok=False, error=_("Нужна фотография (JPEG, PNG или WebP).")), 400

    _cleanup_stale(g.user.id)
    stored = f"{uuid.uuid4().hex}{ext}"
    path = os.path.join(current_app.config["UPLOAD_FOLDER"], stored)
    file_storage.save(path)
    ocr = run_ocr(path)  # по исходному снимку — мелкий номер на шильдике
    shrink_image(path)

    taken = None
    if ocr.get("exif_date"):
        try:
            taken = dt.date.fromisoformat(ocr["exif_date"])
        except ValueError:
            taken = None
    photo = MeterPhoto(
        uploaded_by_user_id=g.user.id, file_path=stored,
        ocr_tokens=json.dumps(ocr["tokens"], ensure_ascii=False) if "tokens" in ocr else None,
        ocr_error=ocr.get("error"), taken_date=taken,
    )
    database.db_session.add(photo)
    database.db_session.flush()
    if ocr.get("error"):
        current_app.logger.warning("meter photo %s: OCR failed: %s", photo.id, ocr["error"])

    result = analyze(photo, garages, control_meters=control_meters, target_key=_requested_target())
    photo.garage_id = result["garage_id"]
    photo.control_meter_id = result["control_meter_id"]
    photo.suggested_reading = Decimal(result["suggestion"]) if result["suggestion"] else None
    photo.suggested_meter_number = (
        result["meter_number"] if result["meter_status"] in ("matched", "similar") else None
    )
    database.db_session.commit()
    return jsonify(ok=True, **result)


@bp.route("/<int:photo_id>/analyze")
@login_required
def reanalyze(photo_id):
    """Тот же разбор для другого счётчика (человек сменил его в списке)."""
    photo = _photo_for_user(photo_id)
    return jsonify(ok=True, **analyze(
        photo, available_garages(), control_meters=available_control_meters(), target_key=_requested_target(),
    ))


def _confirm_control(photo, node_id, value, reading_date):
    if not is_board():
        abort(403)
    node = database.db_session.get(ControlMeter, node_id)
    if node is None:
        return jsonify(ok=False, error=_("Выберите счётчик.")), 400
    try:
        reading = record_control_reading(node, value, reading_date)
    except ControlReadingError as e:
        database.db_session.rollback()
        return jsonify(ok=False, error=str(e)), 400
    photo.garage_id, photo.meter_id = None, None
    photo.control_meter_id, photo.control_reading_id = node.id, reading.id
    database.db_session.commit()
    return jsonify(
        ok=True, message=node.name + ": " + _("показания внесены."),
        garage_url=url_for("control_meters.detail", node_id=node.id),
    )


@bp.route("/<int:photo_id>/confirm", methods=["POST"])
@login_required
def confirm(photo_id):
    photo = _photo_for_user(photo_id)
    if photo.reading_id is not None or photo.control_reading_id is not None:
        return jsonify(ok=False, error=_("По этому фото показания уже внесены.")), 400
    kind, target_id = parse_target_key(_requested_target())
    if kind is None:
        return jsonify(ok=False, error=_("Выберите гараж.")), 400
    try:
        value = parse_decimal(request.form.get("reading", ""))
    except (InvalidOperation, ValueError):
        return jsonify(ok=False, error=_("Некорректное значение показаний.")), 400
    reading_date = dt.date.today()
    if is_board() and request.form.get("reading_date"):
        try:
            reading_date = dt.date.fromisoformat(request.form["reading_date"])
        except ValueError:
            return jsonify(ok=False, error=_("Некорректная дата снятия показаний.")), 400
    if kind == "c":
        return _confirm_control(photo, target_id, value, reading_date)

    garage = database.db_session.get(Garage, target_id)
    if garage is None:
        return jsonify(ok=False, error=_("Выберите гараж.")), 400
    if not is_owner_or_board(garage):
        abort(403)
    meter = _current_meter(garage)
    if meter is None:
        return jsonify(ok=False, error=_("Сначала добавьте счётчик.")), 400

    # Показания уже внесены цифрами — фото прикладывается к ним.
    reading = find_same_reading(meter, value, reading_date, with_photo=True)
    if reading is not None:
        message = _("Фото приложено к показаниям от {date}.", date=reading.reading_date.strftime("%d.%m.%Y"))
    else:
        try:
            reading, amount = record_electricity_reading(garage, meter, value, reading_date)
        except ReadingError as e:
            database.db_session.rollback()
            return jsonify(ok=False, error=str(e)), 400
        message = reading_message(amount)
    photo.garage_id, photo.meter_id, photo.reading_id = garage.id, meter.id, reading.id
    photo.control_meter_id = None
    database.db_session.commit()

    return jsonify(
        ok=True, message=_("Гараж №{number}", number=garage.number) + ": " + message,
        garage_url=url_for("garages.detail", garage_id=garage.id, tab="account"),
    )


@bp.route("/<int:photo_id>/file")
@login_required
def photo_file(photo_id):
    photo = database.db_session.get(MeterPhoto, photo_id)
    if photo is None:
        abort(404)
    allowed = (
        is_board() or photo.uploaded_by_user_id == g.user.id
        or (photo.garage is not None and is_owner_or_board(photo.garage))
    )
    if not allowed:
        abort(403)
    return send_from_directory(current_app.config["UPLOAD_FOLDER"], photo.file_path)


def _cleanup_stale(user_id):
    """Неподтверждённые фото человека старше суток — снимок без показаний
    не нужен ни как подтверждение, ни для обучения (нет верных цифр)."""
    stale = (
        database.db_session.query(MeterPhoto)
        .filter(MeterPhoto.uploaded_by_user_id == user_id, MeterPhoto.reading_id.is_(None),
                MeterPhoto.control_reading_id.is_(None),
                MeterPhoto.created_at < dt.datetime.now() - STALE_UNCONFIRMED,
                # фото записи без сети ждёт разбора (app/offline_sync.py) — не трогать
                MeterPhoto.file_path.notin_(
                    database.db_session.query(FieldEntry.photo_path).filter(FieldEntry.photo_path.isnot(None))))
        .all()
    )
    for photo in stale:
        try:
            os.remove(os.path.join(current_app.config["UPLOAD_FOLDER"], photo.file_path))
        except OSError:
            pass
        database.db_session.delete(photo)
