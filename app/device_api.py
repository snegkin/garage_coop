"""
API модулей автоматики (firmware/lib/garage_node). Без сессии и CSRF:
подлинность — Bearer-токен модуля, выданный в обмен на одноразовый код.

POST /device-api/pair  {code, uid, kind, version, board} -> {token}
     403 — код неверный или просрочен, 409 — код для модуля другого вида
POST /device-api/sync  {version, board, uid, config_rev, rssi, state, update_error, …}
     -> {config_rev, manual, poll[, config][, update][, wifi][, commands]}
GET  /device-api/firmware/<id> — образ, только назначенный этому модулю
"""
import datetime as dt
import json
import secrets

from flask import Blueprint, Response, abort, jsonify, request

from . import database, module_boards, module_history, module_remote, module_wifi, notifications
from .garage_modules import VIEWER_TTL, config_of, digest, latest_firmware, manual_of, online_ttl, version_key
from .models import GarageModule, User
from .module_kinds import KINDS
from .rate_limit import limiter

bp = Blueprint("device_api", __name__, url_prefix="/device-api")

MAX_BODY = 8 * 1024
RARE_REPEAT = dt.timedelta(hours=12)


def _payload() -> dict:
    if (request.content_length or 0) > MAX_BODY:
        abort(413)
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _text(data: dict, key: str, limit: int) -> str | None:
    value = data.get(key)
    return value.strip()[:limit] or None if isinstance(value, str) else None


def _authenticated() -> GarageModule | None:
    scheme, _sep, token = request.headers.get("Authorization", "").partition(" ")
    if scheme != "Bearer" or not token:
        return None
    return database.db_session.query(GarageModule).filter_by(token_hash=digest(token.strip())).first()


@bp.route("/pair", methods=["POST"])
@limiter.limit("10 per minute")
def pair():
    data = _payload()
    code = (_text(data, "code", 20) or "").upper()
    module = (database.db_session.query(GarageModule).filter_by(pair_code_hash=digest(code)).first() if code else None)
    now = dt.datetime.utcnow()
    if module is None or module.pair_expires_at is None or module.pair_expires_at < now:
        return jsonify(error="bad code"), 403
    if data.get("kind") != module.kind:
        return jsonify(error="wrong kind"), 409
    token = secrets.token_urlsafe(32)
    module.token_hash = digest(token)
    module.pair_code_hash = module.pair_expires_at = None
    module.uid = _text(data, "uid", 20)
    module.version = _text(data, "version", 20)
    module.board = _text(data, "board", 20) or module_boards.DEFAULT
    module.update_firmware_id = module.update_error = None      # назначенное прежней плате новой может не подойти
    module.device_rev = 0
    module_wifi.reset(module)
    module.seen_at = now
    database.db_session.commit()
    return jsonify(token=token)


def _notify_alarms(module: GarageModule, state: dict, now: dt.datetime) -> None:
    """Новые аварии — собственникам. Отметка о сообщённой аварии живёт
    alarm_repeat (настройка вида): температура у порога не засыпает человека сообщениями."""
    before = json.loads(module.state).get("alarms", []) if module.state else []
    repeat = dt.timedelta(minutes=config_of(module).get("alarm_repeat", 30))
    sent = json.loads(module.alarms_sent or "{}")
    rare = KINDS[module.kind].rare_alarms
    fresh = [code for code in state["alarms"] if code not in before and (
             code not in sent or now - dt.datetime.fromisoformat(sent[code]) > (max(repeat, RARE_REPEAT) if code in rare else repeat))]
    if not fresh:
        return
    module.alarms_sent = json.dumps({**sent, **{code: now.isoformat() for code in fresh}})
    kind = KINDS[module.kind]
    subject = f"Гараж №{module.garage.number}, {module.name}: " + ", ".join(kind.alarms[c].lower() for c in fresh)
    body = kind.alarm_text(state)
    url = notifications.path_for("garages.detail", garage_id=module.garage_id, tab="modules")
    person_ids = [o.person_id for o in module.garage.ownerships]
    for (user_id,) in database.db_session.query(User.id).filter(User.person_id.in_(person_ids),
                                                                User.is_active.is_(True)):
        notifications.after_commit(notifications.deliver_to_user_id, user_id, "garage_module", subject, body, url)


def _auto_update(module: GarageModule, state: dict) -> None:
    """Новая прошивка сама — если хозяин разрешил и оборудование простаивает.
    После неудачи (update_error) ждём кнопку или следующую версию."""
    if (module.update_firmware_id or module.update_error or not config_of(module).get("auto_update")
            or not KINDS[module.kind].is_idle(state)):
        return
    firmware = latest_firmware(module.kind, module.board)
    if firmware is not None and version_key(firmware.version) > version_key(module.version):
        module.update_firmware = firmware
        module.update_sent = False


def _update_offer(module: GarageModule, error: str | None) -> dict | None:
    firmware = module.update_firmware
    if firmware is None:
        return None
    if firmware.version == module.version or firmware.board != module.board:
        module.update_firmware_id = None
        module.update_error = None
        return None
    if error or module.update_sent:
        # Скачал, но работает прежняя версия: образ не подошёл или модуль сам откатился.
        module.update_firmware_id = None
        module.update_error = error or "rollback"
        return None
    return {"version": firmware.version, "size": firmware.size, "sha256": firmware.sha256,
            "path": f"/device-api/firmware/{firmware.id}"}


@bp.route("/sync", methods=["POST"])
def sync():
    module = _authenticated()
    if module is None or module.kind not in KINDS:
        return jsonify(error="unauthorized"), 401
    data = _payload()
    now = dt.datetime.utcnow()
    raw_state, state = data.get("state"), None
    before = json.loads(module.state) if module.state else None
    if isinstance(raw_state, dict) and raw_state:  # пустое — модуль ещё не сделал первое измерение
        state = KINDS[module.kind].clean_state(raw_state)
        _notify_alarms(module, state, now)
        module.state = json.dumps(state)
    link = []
    if module.seen_at is not None and now - module.seen_at > online_ttl(before):
        link += [(module.seen_at, "offline", ""), (now, "online", "")]
    version = _text(data, "version", 20) or module.version
    if version != module.version:
        link.append((now, "version", version))
    module.seen_at = now
    module.version = version
    module.board = _text(data, "board", 20) or module.board
    rssi, rev = data.get("rssi"), data.get("config_rev")
    module.rssi = rssi if isinstance(rssi, int) and -127 <= rssi <= 0 else None
    module.device_rev = rev if isinstance(rev, int) and 0 <= rev <= module.config_rev else 0

    manual, left = manual_of(module, now)
    error = _text(data, "update_error", 100)
    offer = _update_offer(module, error)
    if offer is None and state is not None and not manual and not error:
        _auto_update(module, state)
        offer = _update_offer(module, None)
    watched = module.viewed_at is not None and now - module.viewed_at < VIEWER_TTL
    answer = {"config_rev": module.config_rev, "poll": KINDS[module.kind].poll[0 if watched else 1],
              "manual": {**manual, "left": left} if manual else {"left": 0}}
    if module.device_rev != module.config_rev:
        answer["config"] = config_of(module)
    if offer:
        answer["update"] = offer
    network = module_wifi.report(module, data.get("wifi"))
    if network:
        answer["wifi"] = network
    commands = module_remote.report(module, data.get("commands"))
    if commands:
        answer["commands"] = commands
    database.db_session.commit()
    if state is not None and KINDS[module.kind].history:
        module_history.record(module.id, KINDS[module.kind].history, before, state, config_of(module), now, link)
    return jsonify(answer)


@bp.route("/firmware/<int:firmware_id>")
def firmware(firmware_id):
    module = _authenticated()
    if module is None:
        return jsonify(error="unauthorized"), 401
    if module.update_firmware_id != firmware_id or module.update_firmware.board != module.board:
        abort(404)
    image = module.update_firmware.image
    module.update_sent = True
    database.db_session.commit()
    return Response(image, mimetype="application/octet-stream")
