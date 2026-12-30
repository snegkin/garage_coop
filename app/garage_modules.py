"""
Автоматика гаражей: модули на ESP32 (firmware/), которыми хозяин гаража
управляет из вкладки «Автоматика» на странице гаража.

Видят и управляют собственник гаража и его лица для связи, а также
администратор сайта (помочь с настройкой). Правлению чужая автоматика не
показывается — это личное оборудование.

Модуль сам опрашивает сайт (app/device_api.py), чаще — пока вкладка открыта
(Kind.poll). Управляет он сам, по сохранённым у себя настройкам: сайт и сеть
могут быть недоступны сколько угодно. Исключение — пульт (app/module_remote.py):
он только передаёт нажатия.

Привязка: «Добавить модуль» → одноразовый код на PAIR_TTL → его вводят на
странице настройки модуля → модуль меняет код на токен. Настройки вида —
app/module_kinds.py.

Прошивки: админ загружает .bin (страница «Прошивки модулей»), вид, версия и
плата (app/module_boards.py) берутся из метки внутри образа. Обновление запускает только хозяин.
"""
import datetime as dt
import hashlib
import json
import pathlib
import re
import secrets

from flask import Blueprint, Response, abort, flash, g, jsonify, redirect, render_template, request, session, url_for

from . import audit, database, features, module_boards, module_history, module_remote, module_wifi
from .auth import admin_required, login_required
from .chat_markup import display_url
from .i18n import get_locale, translate as _
from .models import Garage, GarageModule, ModuleButton, ModuleFirmware
from .module_kinds import KINDS
from .permissions import is_admin

bp = Blueprint("garage_modules", __name__, url_prefix="/garage-modules")

VIEWER_TTL = dt.timedelta(seconds=30)
ONLINE_TTL = dt.timedelta(seconds=90)
PAIR_TTL = dt.timedelta(hours=1)
MANUAL_HOURS = (1, 4, 12)
MAX_PER_GARAGE = 10
CODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"  # без похожих 0/O, 1/I/L
IMAGE_MARK = re.compile(rb"GARAGE-MODULE\|([a-z0-9_]{1,20})\|([0-9][0-9.]{0,18})\|(?:([a-z0-9]{1,20})\|)?")
# Загрузчик, таблица разделов и выбор раздела — всё, что в памяти чистой платы
# лежит перед приложением (0x10000). Одинаково для всех модулей на одном чипе.
IMAGE_BASE = pathlib.Path(__file__).parent / "firmware_base"


def digest(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def allowed(garage: Garage) -> bool:
    if g.user is None:
        return False
    if is_admin():
        return True
    pid = g.user.person_id
    return pid is not None and (pid in {o.person_id for o in garage.ownerships}
                                or pid in {c.person_id for c in garage.contacts})


def _module(module_id: int) -> GarageModule:
    module = database.db_session.get(GarageModule, module_id)
    if module is None:
        abort(404)
    if not allowed(module.garage):
        abort(403)
    return module


def config_of(module: GarageModule) -> dict:
    """Настройки с умолчаниями для полей, появившихся позже."""
    return {**KINDS[module.kind].defaults(), **json.loads(module.config or "{}")}


def version_key(version: str | None) -> tuple:
    return tuple(int(part) for part in (version or "").split(".") if part.isdigit())


def manual_of(module: GarageModule, now: dt.datetime) -> tuple[dict | None, int]:
    """Действующая команда ручного режима и сколько ей осталось, с."""
    if not module.manual or module.manual_until is None or module.manual_until <= now:
        return None, 0
    return json.loads(module.manual), int((module.manual_until - now).total_seconds())


def latest_firmware(kind: str, board: str) -> ModuleFirmware | None:
    rows = database.db_session.query(ModuleFirmware).filter_by(kind=kind, board=board).all()
    return max(rows, key=lambda fw: version_key(fw.version), default=None)


def online_ttl(state: dict | None) -> dt.timedelta:
    """Сколько модуль может молчать. Спящий от батареи (state["sleep"], мин)
    выходит на связь редко — одно неудачное пробуждение ещё не потеря связи."""
    minutes = (state or {}).get("sleep")
    return dt.timedelta(minutes=2 * minutes + 3) if minutes else ONLINE_TTL


def card_context(module: GarageModule) -> dict:
    now = dt.datetime.utcnow()
    kind = KINDS[module.kind]
    config = config_of(module)
    state = json.loads(module.state) if module.state else None
    manual, manual_left = manual_of(module, now)
    firmware = latest_firmware(module.kind, module.board)
    temps = {item["id"]: item["t"] for item in (state or {}).get("sensors", ())}
    return {
        # кириллический домен — буквами, а не xn--…: его вводят с телефона руками
        "site_host": display_url(f"https://{request.host}").removeprefix("https://"),
        "pair_code": _pair_code(module), "module": module, "kind": kind, "config": config, "state": state, "temps": temps,
        "online": module.seen_at is not None and now - module.seen_at < online_ttl(state),
        "can_save_filter": can_save_filter(config, state),
        "timedelta": dt.timedelta, "networks": module_wifi.networks(module), "wifi_errors": module_wifi.ERRORS,
        "manual": manual, "manual_left": manual_left, "manual_hours": MANUAL_HOURS,
        "remote": module_remote.context(module, state) if module.kind == "remote" else None,
        "pending": module.token_hash is not None and module.device_rev != module.config_rev,
        "firmware": firmware if firmware and version_key(firmware.version) > version_key(module.version) else None,
    }


def panel_context(garage: Garage) -> dict | None:
    """Для вкладки на странице гаража; None — вкладки нет."""
    if not features.enabled("garage_modules") or not allowed(garage):
        return None
    modules = (database.db_session.query(GarageModule).filter_by(garage_id=garage.id)
               .order_by(GarageModule.id).all())
    return {"cards": [card_context(m) for m in modules if m.kind in KINDS], "kinds": list(KINDS.values())}


def _back(garage_id: int):
    return redirect(url_for("garages.detail", garage_id=garage_id, tab="modules"))


def _issue_code(module: GarageModule) -> str:
    code = "".join(secrets.choice(CODE_ALPHABET) for _i in range(8))
    module.pair_code_hash = digest(code)
    module.pair_expires_at = dt.datetime.utcnow() + PAIR_TTL
    return code


def _remember_code(module: GarageModule, code: str) -> None:
    session["module_codes"] = {str(module.id): code}


def _pair_code(module: GarageModule) -> str | None:
    """Ещё не использованный код — тому, кто его получил: сам код хранится
    только в его сессии, в БД — хеш."""
    code = session.get("module_codes", {}).get(str(module.id))
    if code and module.pair_code_hash == digest(code) and module.pair_expires_at > dt.datetime.utcnow():
        return code
    return None


@bp.route("/garage/<int:garage_id>/add", methods=["POST"])
@login_required
def add(garage_id):
    garage = database.db_session.get(Garage, garage_id)
    if garage is None:
        abort(404)
    if not allowed(garage):
        abort(403)
    kind = KINDS.get(request.form.get("kind", ""))
    if kind is None:
        abort(400)
    if database.db_session.query(GarageModule).filter_by(garage_id=garage.id).count() >= MAX_PER_GARAGE:
        flash(_("В гараже уже слишком много модулей."), "warning")
        return _back(garage.id)
    name = (request.form.get("name") or "").strip()[:60] or _(kind.label)
    module = GarageModule(garage_id=garage.id, kind=kind.code, name=name,
                          config=json.dumps(kind.defaults(), ensure_ascii=False))
    code = _issue_code(module)
    database.db_session.add(module)
    database.db_session.flush()
    audit.record("garage_module.add", f"Гараж №{garage.number}: добавлен модуль «{name}»", "garage", garage.id)
    database.db_session.commit()
    _remember_code(module, code)
    return _back(garage.id)


@bp.route("/<int:module_id>/code", methods=["POST"])
@login_required
def new_code(module_id):
    """Новый код — заново привязать ту же или другую плату. Прежняя плата
    остаётся на связи, пока код не введут."""
    module = _module(module_id)
    code = _issue_code(module)
    database.db_session.commit()
    _remember_code(module, code)
    return _back(module.garage_id)


@bp.route("/<int:module_id>/delete", methods=["POST"])
@login_required
def delete(module_id):
    module = _module(module_id)
    garage = module.garage
    audit.record("garage_module.delete", f"Гараж №{garage.number}: удалён модуль «{module.name}»", "garage", garage.id)
    database.db_session.delete(module)
    database.db_session.commit()
    module_history.forget(module_id)
    flash(_("Модуль удалён. Сама плата продолжит работать по последним настройкам."), "success")
    return _back(garage.id)


def _status_html(module: GarageModule) -> str:
    return render_template("garage_modules/_status.html", **card_context(module))


def _networks_html(module: GarageModule) -> str:
    context = card_context(module)
    return render_template("garage_modules/_networks.html", **context) if context["networks"] else ""


def _buttons_html(module: GarageModule) -> str:
    return render_template("garage_modules/_remote_buttons.html", **card_context(module)) if module.kind == "remote" else ""


@bp.route("/<int:module_id>/status")
@login_required
def status(module_id):
    module = _module(module_id)
    now = dt.datetime.utcnow()
    if module.viewed_at is None or now - module.viewed_at > VIEWER_TTL / 3:
        module.viewed_at = now
        database.db_session.commit()
    return jsonify(html=_status_html(module), networks_html=_networks_html(module), buttons_html=_buttons_html(module),
                   paired=module.pair_code_hash is None)


@bp.route("/<int:module_id>/history")
@login_required
def history(module_id):
    """Точки графиков и события с from по to, время — мс от эпохи; по умолчанию — вся неделя.
    Чем короче период, тем подробнее: график перезапрашивает его после смены масштаба."""
    module = _module(module_id)
    kind, config = KINDS[module.kind], config_of(module)
    state = json.loads(module.state) if module.state else None
    now = module_history.epoch(dt.datetime.utcnow())
    first = now - module_history.KEEP
    since = min(max(request.args.get("from", 0, type=int) // 1000, first), now - 60)
    until = max(min(request.args.get("to", now * 1000, type=int) // 1000, now), since + 60)
    samples, events = module_history.read(module.id, since, until)
    charts = kind.history.charts(config, kind.places, kind.pressure_places, samples)
    times, values = module_history.thin(samples, [get for chart in charts for _name, _color, get in chart["lines"]], until - since,
                                          max(module_history.GAP, int(online_ttl(state).total_seconds())))
    values = iter(values)
    labels = [(at, *kind.history.label(code, arg, config, kind.alarms)) for at, code, arg in events]
    return jsonify({
        "first": first * 1000, "now": now * 1000,
        "empty": not samples and module_history.is_empty(module.id), "times": [at * 1000 for at in times],
        "charts": [{"unit": chart["unit"], "from_zero": chart.get("from_zero", True), "lines": [{"name": name, "color": color, "values": next(values)}
                                                      for name, color, _get in chart["lines"]]} for chart in charts],
        "events": [{"at": at * 1000, "text": text, "kind": look} for at, text, look in labels],
    })


@bp.route("/<int:module_id>/settings", methods=["POST"])
@login_required
def save_settings(module_id):
    module = _module(module_id)
    current = config_of(module)
    values, error = KINDS[module.kind].parse_form(request.form, current, module.board)
    if error:
        return jsonify(error=error), 400
    name = (request.form.get("module_name") or "").strip()[:60]
    if name:
        module.name = name
    if values != current:
        module.config = json.dumps(values, ensure_ascii=False)
        module.config_rev += 1
    database.db_session.commit()
    manual_html = (render_template(f"garage_modules/_manual_{module.kind}.html", **card_context(module))
                   if KINDS[module.kind].clean_manual else "")
    return jsonify(message=_("Сохранено"), name=module.name, html=_status_html(module), manual_html=manual_html)


@bp.route("/<int:module_id>/networks", methods=["POST"])
@login_required
def add_network(module_id):
    """Сеть Wi-Fi для модуля; та же сеть — новый пароль к ней."""
    module = _module(module_id)
    error = module_wifi.add(module, (request.form.get("ssid") or "").strip(), request.form.get("wifi_password") or "")
    if error:
        return jsonify(error={
            "firmware": _("Нужна прошивка 1.5.0 или новее."),
            "ssid": _("Проверьте название сети: до 32 латинских символов или 16 русских."),
            "password": _("Пароль сети — от 8 до 63 символов."),
            "full": _("Модуль помнит не больше {n} сетей — удалите лишнюю.", n=module_wifi.MAX_NETWORKS),
        }[error]), 400
    database.db_session.commit()
    return jsonify(message=_("Передаётся модулю"), html=_status_html(module), networks_html=_networks_html(module))


@bp.route("/<int:module_id>/networks/remove", methods=["POST"])
@login_required
def remove_network(module_id):
    module = _module(module_id)
    module_wifi.remove(module, request.form.get("ssid") or "")
    database.db_session.commit()
    return jsonify(message="", html=_status_html(module), networks_html=_networks_html(module))


def _remote(module_id: int) -> GarageModule:
    module = _module(module_id)
    if module.kind != "remote":
        abort(404)
    return module


def _button(module: GarageModule) -> ModuleButton:
    button = database.db_session.get(ModuleButton, request.form.get("button", 0, type=int))
    if button is None or button.module_id != module.id:
        abort(404)
    return button


def _remote_answer(module: GarageModule, message: str = ""):
    database.db_session.commit()
    return jsonify(message=message, html=_status_html(module), buttons_html=_buttons_html(module))


def _command(module: GarageModule, op: str, **what):
    """Команда — только модулю на связи: иначе она всё равно устареет."""
    if module.seen_at is None or dt.datetime.utcnow() - module.seen_at > ONLINE_TTL:
        return jsonify(error=_("Модуль не на связи.")), 409
    if not module_remote.push(module, op, **what):
        return jsonify(error=_("Модуль ещё выполняет прежние нажатия.")), 409
    return _remote_answer(module)


@bp.route("/<int:module_id>/press", methods=["POST"])
@login_required
def press(module_id):
    """Кнопка: button — записанная с ИК-пульта, key — Bluetooth."""
    module = _remote(module_id)
    key = request.form.get("key")
    if key:
        if key not in module_remote.KEYS:
            abort(404)
        return _command(module, "key", key=key)
    button = _button(module)
    if not button.code:
        abort(404)
    return _command(module, "ir", button=button)


@bp.route("/<int:module_id>/bluetooth/<any(pair, forget):op>", methods=["POST"])
@login_required
def bluetooth(module_id, op):
    return _command(_remote(module_id), op)


@bp.route("/<int:module_id>/buttons", methods=["POST"])
@login_required
def save_button(module_id):
    """Новая кнопка — сразу записать её с пульта; прежняя (button) — только переименовать."""
    module = _remote(module_id)
    device, name = (" ".join((request.form.get(key) or "").split())[:40] for key in ("device", "name"))
    if not device or not name:
        return jsonify(error=_("Укажите технику и название кнопки.")), 400
    if request.form.get("button"):
        button = _button(module)
        button.device, button.name = device, name
        return _remote_answer(module, _("Сохранено"))
    if len(module_remote.buttons(module)) >= module_remote.MAX_BUTTONS:
        return jsonify(error=_("Кнопок уже {n} — удалите лишние.", n=module_remote.MAX_BUTTONS)), 400
    button = ModuleButton(module_id=module.id, device=device, name=name)
    database.db_session.add(button)
    database.db_session.flush()
    answer = _command(module, "learn", button=button)
    if isinstance(answer, tuple):
        database.db_session.rollback()
    return answer


@bp.route("/<int:module_id>/buttons/<any(learn, delete):action>", methods=["POST"])
@login_required
def change_button(module_id, action):
    module = _remote(module_id)
    button = _button(module)
    if action == "learn":
        return _command(module, "learn", button=button)
    database.db_session.delete(button)
    return _remote_answer(module)


@bp.route("/<int:module_id>/manual", methods=["POST"])
@login_required
def set_manual(module_id):
    module = _module(module_id)
    if KINDS[module.kind].clean_manual is None:
        abort(404)
    command = KINDS[module.kind].clean_manual(request.form, config_of(module))
    hours = request.form.get("hours", type=int)
    if hours not in MANUAL_HOURS or all(value < 0 for value in command.values()):
        module.manual = module.manual_until = None
    else:
        module.manual = json.dumps(command)
        module.manual_until = dt.datetime.utcnow() + dt.timedelta(hours=hours)
    database.db_session.commit()
    return jsonify(message=_("Передано модулю"), html=_status_html(module))


@bp.route("/<int:module_id>/update", methods=["POST"])
@login_required
def request_update(module_id):
    module = _module(module_id)
    firmware = latest_firmware(module.kind, module.board)
    if firmware is not None and version_key(firmware.version) > version_key(module.version):
        module.update_firmware_id = firmware.id
        module.update_sent = False
        module.update_error = None
        database.db_session.commit()
    return jsonify(message="", html=_status_html(module))


def can_save_filter(config: dict, state: dict | None) -> bool:
    """Насос работает, перепад на фильтре измерен, а чистый ещё не записан."""
    return bool(state and state.get("pump_on") and state.get("dp") is not None and not config.get("filter_clean")
                and "filter" not in state["alarms"])


@bp.route("/<int:module_id>/filter-clean", methods=["POST"])
@login_required
def save_clean_filter(module_id):
    """Нынешний перепад на фильтре — перепад чистой сетки."""
    module = _module(module_id)
    config, values = config_of(module), {}
    if can_save_filter(config, json.loads(module.state) if module.state else None):
        clean = min(max(round(json.loads(module.state)["dp"], 3), 0.001), 1)
        module.config = json.dumps({**config, "filter_clean": clean}, ensure_ascii=False)
        module.config_rev += 1
        database.db_session.commit()
        text = f"{clean:g}"
        values["filter_clean"] = text.replace(".", ",") if get_locale() == "ru" else text
    return jsonify(message="", html=_status_html(module), values=values)


# ---------------------------------------------------------------------------
# «Схема и сборка»: повторить модуль может любой, у кого есть вход на сайт
# ---------------------------------------------------------------------------

def _guide_kind(code: str):
    kind = KINDS.get(code)
    if kind is None or not kind.has_guide:
        abort(404)
    return kind


@bp.route("/build/<code>")
@login_required
def build_guide(code):
    kind = _guide_kind(code)
    board = module_boards.parse(code, request.args.get("board"))
    variant = {}
    if kind.drawings:
        build = kind.drawings.parse(request.args)
        variant = {"build": build, "heating_names": kind.drawings.HEATING, "hole": kind.drawings.hole,
                   "schemes": ["low", "mains", *(["loop"] if build.pressure or build.flow != "none" else []), *(["ten"] if build.ten else [])]}
    return render_template("garage_modules/build.html", kind=kind, board=board, pins=board.pins[code],
                           boards=module_boards.for_kind(code), firmware=latest_firmware(code, board.code), **variant)


@bp.route("/build/<code>/<name>.svg")
@login_required
def build_drawing(code, name):
    drawings = _guide_kind(code).drawings
    if drawings is None or name not in drawings.DRAWINGS:
        abort(404)
    build = drawings.parse(request.args)
    if name.startswith("board-") and not build.has_layout or name == "ten" and not build.ten:
        abort(404)
    return Response(drawings.draw(name, build), mimetype="image/svg+xml")


@bp.route("/build/<code>/firmware.bin")
@login_required
def build_image(code):
    """Полный образ для чистой платы, записывается с адреса 0."""
    board = module_boards.parse(_guide_kind(code).code, request.args.get("board"))
    firmware = latest_firmware(code, board.code)
    if firmware is None:
        abort(404)
    name = f"{firmware.kind}-{firmware.version}-{board.code}-full.bin"
    return Response((IMAGE_BASE / f"{board.chip}.bin").read_bytes() + firmware.image, mimetype="application/octet-stream",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


# ---------------------------------------------------------------------------
# Библиотека прошивок
# ---------------------------------------------------------------------------

def parse_image(data: bytes) -> tuple[str, str, str] | None:
    """(вид, версия, плата) из образа прошивки или None, если это не он."""
    if len(data) < 1024 or data[0] != 0xE9:
        return None
    marks = {tuple(part.decode() for part in mark) for mark in IMAGE_MARK.findall(data)}
    if len(marks) != 1:
        return None
    kind, version, code = marks.pop()
    board = module_boards.BOARDS.get(code or module_boards.DEFAULT)
    if kind not in KINDS or board is None or kind not in board.pins or int.from_bytes(data[12:14], "little") != board.chip_id:
        return None
    return kind, version, board.code


@bp.route("/firmware/")
@admin_required
def firmware_page():
    rows = database.db_session.query(ModuleFirmware).all()
    rows.sort(key=lambda fw: (fw.kind, version_key(fw.version), fw.board), reverse=True)
    return render_template("garage_modules/firmware.html", rows=rows, kinds=KINDS, boards=module_boards.BOARDS)


@bp.route("/firmware/", methods=["POST"])
@admin_required
def firmware_upload():
    """Файлов может быть несколько: у новой версии — свой для каждой платы."""
    notes, loaded = (request.form.get("notes") or "").strip() or None, 0
    for upload in request.files.getlist("file"):
        data = upload.read()
        parsed = parse_image(data)
        if parsed is None:
            flash(_("{file}: это не прошивка модуля, нужен файл из firmware/dist.", file=upload.filename), "danger")
            continue
        kind, version, board = parsed
        name = f"{_(KINDS[kind].label)} {version}, {module_boards.BOARDS[board].label}"
        if database.db_session.query(ModuleFirmware).filter_by(kind=kind, version=version, board=board).count():
            flash(_("{name}: уже загружена — у новой прошивки должен быть новый номер.", name=name), "warning")
            continue
        newest = latest_firmware(kind, board)
        if newest is None or version_key(version) > version_key(newest.version):
            # прежняя неудача к новой версии не относится — автообновление может попробовать снова
            database.db_session.query(GarageModule).filter_by(kind=kind, board=board).update({"update_error": None})
        database.db_session.add(ModuleFirmware(kind=kind, board=board, version=version, size=len(data), image=data,
                                               sha256=hashlib.sha256(data).hexdigest(), notes=notes))
        database.db_session.flush()
        audit.record("module_firmware.upload",
                     f"Загружена прошивка «{KINDS[kind].label}» {version}, {module_boards.BOARDS[board].label}")
        loaded += 1
    if loaded:
        database.db_session.commit()
        flash(_("Загружено прошивок: {n}", n=loaded), "success")
    return redirect(url_for("garage_modules.firmware_page"))


@bp.route("/firmware/<int:firmware_id>/delete", methods=["POST"])
@admin_required
def firmware_delete(firmware_id):
    row = database.db_session.get(ModuleFirmware, firmware_id)
    if row is None:
        abort(404)
    audit.record("module_firmware.delete", f"Удалена прошивка «{row.kind}» {row.version}, {row.board}")
    database.db_session.delete(row)
    database.db_session.commit()
    flash(_("Прошивка удалена."), "success")
    return redirect(url_for("garage_modules.firmware_page"))
