"""
Видеонаблюдение (`/surveillance/`) — периодически обновляемый общий
смонтированный кадр (сетка из последних кадров всех камер) на каждый
DVR/NVR-регистратор кооператива. Кадр раз в 5 минут, см.
scripts/dvr_snapshot.py. По одной камере отдельно не смотрим — это
неудобно, вся ценность в едином обзоре регистратора сразу; живое
видео — кнопкой на карточке камеры, см. app/dvr_live.py.

Раздел ОБЩЕДОСТУПНЫЙ — виден и анонимному посетителю, без входа в систему
(по прямой просьбе, как новости на странице входа), поэтому у роута
`view()` и у роутов отдачи кадра/истории намеренно НЕТ `@login_required`.
Настройка регистраторов/камер (RTSP-логин/пароль — чувствительные
данные) — только председателю.

Кадр снимается ffmpeg с RTSP-потока регистратора:
    ffmpeg -y -rtsp_transport tcp -i "<rtsp_url>" -vframes 1 <файл>.jpg
Путь потока — `channel=<N>_stream=<M>.sdp`, N/M настраиваются по камере
(канал регистратора и номер потока — у большинства DVR 0 это основной
поток высокого разрешения, 1+ — дополнительные более низкого разрешения).
Регистратор выставлен наружу на нестандартном порту.

Кадр каждой отдельной камеры (snapshot_path — один файл, перезаписывается
каждый прогон) отдаётся и сам по себе (snapshot()) — по просьбе смотреть
не только общий смонтированный кадр регистратора, но и по каждой камере
отдельно — и служит СЫРЬЁМ для сборки общего кадра регистратора
(scripts/dvr_snapshot.py: _build_combined_snapshot, фильтр ffmpeg xstack,
без масштабирования — в исходном разрешении каждой камеры). Кадр каждой
камеры откладывается ещё и в свою историю (history_dir — по файлу на
снимок, имя = отметка времени UTC), и общий кадр регистратора — в свою
(combined_history_dir, тот же принцип), обе глубиной
HISTORY_RETENTION_HOURS (см. сам скрипт: обрезка старых файлов — там же,
при каждом прогоне). Галереи истории — camera_history()/combined_history()
ниже, тем же общим лайтбоксом, что и остальные картинки в приложении (см.
base.html: initLightbox, класс "js-lightbox").
"""
import datetime as dt
import os
import re
import shutil
from urllib.parse import quote

from flask import Blueprint, render_template, request, redirect, url_for, flash, abort, current_app, send_file, g, jsonify

from . import database, dvr_device, dvr_live, dvr_timelapse, dvr_video_requests
from .dvr_device import Device
from .dvrip import DvripError
from .i18n import translate as _
from .auth import roles_required, grant_required, login_required
from .models import RoleEnum, DvrRecorder, DvrCamera, DvrVideoRequest
from .permissions import is_board
from .bank_api import crypto

bp = Blueprint("surveillance", __name__, url_prefix="/surveillance")

# Имя файла кадра истории — отметка времени UTC, см. scripts/dvr_snapshot.py.
# Тот же паттерн используется здесь для защиты combined_history_frame() от
# path traversal (никаких "../" и т.п. — только это конкретное имя).
HISTORY_FRAME_NAME_RE = re.compile(r"^\d{8}_\d{6}\.jpg$")


def rtsp_url(recorder: DvrRecorder, camera: DvrCamera, stream: int | None = None) -> str:
    """URL потока камеры для ffmpeg (scripts/dvr_snapshot.py) и живого
    просмотра (app/dvr_live.py — там свой номер потока, stream). Логин/пароль
    экранируются (urlencode) — иначе спецсимвол в пароле (например "@" или
    ":") сломал бы разбор самого URL."""
    password = crypto.decrypt(recorder.password_encrypted) or ""
    auth = ""
    if recorder.username:
        auth = f"{quote(recorder.username, safe='')}:{quote(password, safe='')}@"
    return f"rtsp://{auth}{recorder.host}:{recorder.port}/channel={camera.channel}_stream={camera.stream if stream is None else stream}.sdp"


def snapshot_dir(recorder_id: int) -> str:
    return os.path.join(current_app.config["DVR_SNAPSHOT_FOLDER"], str(recorder_id), "snapshots")


def snapshot_path(recorder_id: int, camera_id: int) -> str:
    return os.path.join(snapshot_dir(recorder_id), f"camera_{camera_id}.jpg")


def history_dir(recorder_id: int, camera_id: int) -> str:
    """Папка с историей кадров одной камеры (по файлу на снимок) — отдельно
    от "живого" snapshot_path, который всего один и перезаписывается."""
    return os.path.join(current_app.config["DVR_SNAPSHOT_FOLDER"], str(recorder_id), "history", f"camera_{camera_id}")


def combined_dir(recorder_id: int) -> str:
    return os.path.join(current_app.config["DVR_SNAPSHOT_FOLDER"], str(recorder_id), "combined")


def combined_snapshot_path(recorder_id: int) -> str:
    return os.path.join(combined_dir(recorder_id), "snapshot.jpg")


def combined_history_dir(recorder_id: int) -> str:
    return os.path.join(combined_dir(recorder_id), "history")


def recorders_with_combined_snapshots():
    """Регистраторы + время обновления их смонтированного кадра — общие
    данные для полной страницы (view() ниже) и для компактного превью на
    главной (см. app/main.py: index()). Отдельного поля "когда обновился
    общий кадр" в БД нет — берём mtime самого файла (та же логика, что
    camera.last_snapshot_at, только без колонки — общий кадр не привязан
    ни к одной модели)."""
    recorders = (
        database.db_session.query(DvrRecorder)
        .order_by(DvrRecorder.sort_order, DvrRecorder.id)
        .all()
    )
    combined_updated_at = {}
    for recorder in recorders:
        path = combined_snapshot_path(recorder.id)
        if os.path.exists(path):
            combined_updated_at[recorder.id] = dt.datetime.utcfromtimestamp(os.path.getmtime(path))
    return recorders, combined_updated_at


@bp.route("/")
def view():
    recorders, combined_updated_at = recorders_with_combined_snapshots()
    video = None
    if g.user is not None and any(r.cameras for r in recorders):
        board = is_board()
        video = {
            "requests": dvr_video_requests.user_requests(g.user, board),
            "board": board,
            "can_request": board or g.user.person_id is not None,
            "disk": dvr_video_requests.disk_available(),
            "price": dvr_video_requests.PRICE_PER_HOUR,
            "ttl_hours": int(dvr_video_requests.VIDEO_TTL.total_seconds() // 3600),
            "max_hours": dvr_video_requests.MAX_CAMERA_HOURS,
            "site_max_hours": dvr_video_requests.SITE_MAX_HOURS,
            "archive_days": dvr_video_requests.ARCHIVE_DAYS,
            "now": dt.datetime.now(),
            "labels": dvr_video_requests.STATUS_LABELS,
            "m": dvr_video_requests,
        }
    return render_template("surveillance/view.html", recorders=recorders, combined_updated_at=combined_updated_at,
                           video=video, live=g.user is not None and dvr_live.enabled())


def _form_datetime(day: str, time: str) -> dt.datetime | None:
    try:
        return dt.datetime.strptime(f"{day} {time}", "%Y-%m-%d %H:%M")
    except ValueError:
        return None


@bp.route("/videos", methods=["POST"])
@login_required
def request_video():
    """Запрос видео одной камеры из архива (app/dvr_video_requests.py).
    Время — местное, как у регистратора."""
    day = request.form.get("day", "")
    day_to = request.form.get("day_to") or day  # диапазон дней в календаре; один день — тот же
    begin = _form_datetime(day, request.form.get("time_from", ""))
    end = _form_datetime(day_to, request.form.get("time_to", ""))
    if begin is None or end is None:
        flash(_("Укажите дату и время."), "danger")
        return redirect(url_for("surveillance.view", _anchor="video-requests"))
    if end <= begin and day_to == day:  # «с 23:30 по 00:30» одного дня — до следующих суток
        end += dt.timedelta(days=1)
    camera_id = request.form.get("camera_id", "")
    try:
        dvr_video_requests.create_request(
            g.user, is_board(), int(camera_id) if camera_id.isdigit() else None, begin, end,
            request.form.get("delivery", "site"))
    except dvr_video_requests.RequestError as exc:
        database.db_session.rollback()
        flash(str(exc), "danger")
        return redirect(url_for("surveillance.view", _anchor="video-requests"))
    database.db_session.commit()
    flash(_("Запрос принят: видео будет готово через несколько минут, придёт уведомление."), "success")
    return redirect(url_for("surveillance.view", _anchor="video-requests"))


@bp.route("/cameras/<int:camera_id>/archive")
@login_required
def camera_archive(camera_id):
    """Дни месяца с записью у камеры — календарь в форме запроса видео."""
    cam = database.db_session.get(DvrCamera, camera_id) or abort(404)
    try:
        year, month = (int(x) for x in request.args.get("month", "").split("-"))
        dt.date(year, month, 1)
    except ValueError:
        today = dt.date.today()
        year, month = today.year, today.month
    try:
        days = dvr_video_requests.archive_month(cam, year, month)
    except Exception as exc:  # регистратор недоступен — календарь без отметок, запрос всё равно можно
        current_app.logger.warning("Архив камеры %s: %s", cam.id, exc)
        return jsonify(ok=False, error=_("Регистратор не ответил — какие дни есть в архиве, неизвестно."))
    return jsonify(ok=True, month=f"{year:04d}-{month:02d}", days=days)


@bp.route("/videos/<int:request_id>/download")
@login_required
def download_video(request_id):
    req = database.db_session.get(DvrVideoRequest, request_id)
    if req is None or not dvr_video_requests.can_download(req, g.user, is_board()):
        abort(404)
    begin = req.begin
    files = dvr_video_requests.download_parts(req)
    part = request.args.get("part", "")
    if not part.isdigit() and len(files) == 1:  # одна часть — ссылка без номера
        part = str(files[0][0])
    if part.isdigit():  # почасовая часть
        index = int(part)
        path = dvr_video_requests.part_path(req, index)
        begin = dt.datetime.fromisoformat(dvr_video_requests.parts_of(req)[index]["b"]) if path else begin
    else:  # запросы до почасовых частей — одним файлом
        path = dvr_video_requests.file_path(req)
    if req.status != "ready" or not path or not os.path.exists(path):
        abort(404)
    name = f"video-{req.camera_label}-{begin:%Y-%m-%d_%H-%M}.mp4"
    return send_file(path, mimetype="video/mp4", as_attachment=True, download_name=name, conditional=True)


def _list_history_frames(dir_path: str) -> list[tuple[str, dt.datetime]]:
    """Общий список (имя файла, метка времени) для галереи истории — и по
    одной камере (camera_history), и по общему смонтированному кадру
    регистратора (combined_history): та же схема имён (см.
    HISTORY_FRAME_NAME_RE)."""
    frames = []
    if os.path.isdir(dir_path):
        for name in os.listdir(dir_path):
            try:
                ts = dt.datetime.strptime(name, "%Y%m%d_%H%M%S.jpg")
            except ValueError:
                continue  # посторонний файл в папке — пропускаем, не падаем
            frames.append((name, ts))
    frames.sort(key=lambda pair: pair[1], reverse=True)
    return frames


@bp.route("/cameras/<int:camera_id>/snapshot")
def snapshot(camera_id):
    camera = database.db_session.get(DvrCamera, camera_id)
    if camera is None:
        abort(404)
    path = snapshot_path(camera.recorder_id, camera.id)
    if not os.path.exists(path):
        abort(404)
    # Кадр обновляется раз в 5 минут поверх того же файла — без max_age=0
    # браузер мог бы закэшировать старый и не увидеть новый даже после
    # смены cache-busting параметра в src (см. surveillance/_refresh_js.html) при
    # повторном показе того же <img>.
    return send_file(path, mimetype="image/jpeg", max_age=0)


@bp.route("/cameras/<int:camera_id>/live-auth")
def live_auth(camera_id):
    """Запрос nginx перед живым видео (auth_request): 204 и имя потока в
    заголовке или отказ. Не @login_required — nginx понимает только 2xx/401/403."""
    if g.user is None:
        return "", 401
    camera = database.db_session.get(DvrCamera, camera_id)
    if camera is None or not dvr_live.enabled():
        return "", 403
    try:
        name = dvr_live.ensure_stream(camera)
    except dvr_live.LiveError as e:
        current_app.logger.warning("Живое видео, камера %s: %s", camera_id, e)
        return "", 403
    return "", 204, {"X-Live-Stream": name, "Cache-Control": "no-store"}


@bp.route("/cameras/<int:camera_id>/history")
def camera_history(camera_id):
    """Галерея кадров камеры за последние сутки (см. history_dir,
    scripts/dvr_snapshot.py — там же обрезка старше HISTORY_RETENTION_HOURS).
    Общедоступно, как и остальной раздел — см. докстринг модуля."""
    camera = database.db_session.get(DvrCamera, camera_id)
    if camera is None:
        abort(404)
    frames = _list_history_frames(history_dir(camera.recorder_id, camera.id))
    return render_template("surveillance/camera_history.html", camera=camera, frames=frames)


@bp.route("/cameras/<int:camera_id>/history/<filename>")
def camera_history_frame(camera_id, filename):
    camera = database.db_session.get(DvrCamera, camera_id)
    if camera is None:
        abort(404)
    if not HISTORY_FRAME_NAME_RE.match(filename):  # защита от path traversal — только ожидаемое имя файла
        abort(404)
    path = os.path.join(history_dir(camera.recorder_id, camera.id), filename)
    if not os.path.exists(path):
        abort(404)
    # Кадры истории неизменны после создания (в отличие от "живого" snapshot) — кэш браузера безопасен.
    return send_file(path, mimetype="image/jpeg", max_age=3600)


@bp.route("/recorders/<int:recorder_id>/combined/snapshot")
def combined_snapshot(recorder_id):
    """Живой смонтированный кадр всех камер регистратора сразу — см.
    combined_dir()."""
    recorder = database.db_session.get(DvrRecorder, recorder_id)
    if recorder is None:
        abort(404)
    path = combined_snapshot_path(recorder_id)
    if not os.path.exists(path):
        abort(404)
    # Кадр обновляется раз в 5 минут поверх того же файла — без max_age=0
    # браузер мог бы закэшировать старый и не увидеть новый даже после
    # смены cache-busting параметра в src (см. surveillance/_refresh_js.html).
    return send_file(path, mimetype="image/jpeg", max_age=0)


@bp.route("/recorders/<int:recorder_id>/combined/history")
def combined_history(recorder_id):
    """Галерея смонтированных кадров регистратора за последние сутки."""
    recorder = database.db_session.get(DvrRecorder, recorder_id)
    if recorder is None:
        abort(404)
    # На диске кадры лежат чуть дольше суток — для ночной сборки роликов.
    # Сутки — от последнего кадра: если съёмка встала, галерея не пустеет.
    frames = _list_history_frames(combined_history_dir(recorder_id))
    frames = [f for f in frames if f[1] >= frames[0][1] - dt.timedelta(hours=24)]
    return render_template("surveillance/combined_history.html", recorder=recorder, frames=frames)


@bp.route("/recorders/<int:recorder_id>/combined/history/<filename>")
def combined_history_frame(recorder_id, filename):
    recorder = database.db_session.get(DvrRecorder, recorder_id)
    if recorder is None:
        abort(404)
    if not HISTORY_FRAME_NAME_RE.match(filename):  # защита от path traversal — только ожидаемое имя файла
        abort(404)
    path = os.path.join(combined_history_dir(recorder_id), filename)
    if not os.path.exists(path):
        abort(404)
    # Кадры истории неизменны после создания (в отличие от "живого" snapshot) — кэш браузера безопасен.
    return send_file(path, mimetype="image/jpeg", max_age=3600)


@bp.route("/recorders/<int:recorder_id>/timelapse")
@login_required
def timelapse(recorder_id):
    """Ролики из общих снимков (app/dvr_timelapse.py). Только вошедшим: по
    ним видно, когда чья машина приезжает. ?day=ГГГГ-ММ-ДД — другие сутки."""
    recorder = database.db_session.get(DvrRecorder, recorder_id)
    if recorder is None:
        abort(404)
    videos = dvr_timelapse.videos(recorder_id)
    days = [v for v in videos if v.kind == "day"]
    shown = next((v for v in days if v.first.isoformat() == request.args.get("day")), days[0] if days else None)
    latest = [(_("Сутки"), shown)] if shown else []
    for kind, title in (("week", _("Неделя")), ("month", _("Месяц"))):
        latest += [(title, v) for v in videos if v.kind == kind][:1]
    return render_template("surveillance/timelapse.html", recorder=recorder, latest=latest, fps=dvr_timelapse.FPS,
                           days=[v for v in days if v is not shown])


@bp.route("/recorders/<int:recorder_id>/timelapse/<filename>")
@login_required
def timelapse_video(recorder_id, filename):
    if database.db_session.get(DvrRecorder, recorder_id) is None:
        abort(404)
    if not dvr_timelapse.VIDEO_NAME_RE.match(filename):  # защита от path traversal
        abort(404)
    path = os.path.join(dvr_timelapse.video_dir(recorder_id), filename)
    if not os.path.exists(path):
        abort(404)
    response = send_file(path, mimetype="video/mp4", max_age=3600)
    response.cache_control.public = False
    response.cache_control.private = True  # только вошедшим — не для общих кэшей
    return response


# --- сервисные функции устройств (меню «⋮» регистратора и камер):
# та же карточка, что на схеме территории (app/dvr_device.py). Регистратор —
# по адресу и доступу из своих настроек; камера — по адресу и доступу, с
# которыми её подключает регистратор (канал DvrCamera.channel).

def _recorder_device(rec: DvrRecorder) -> Device:
    def on_network(ip, prefix):
        rec.host = ip  # кадры снимаются по этому адресу

    def on_password(new):
        rec.password_encrypted = crypto.encrypt(new)

    return Device(
        ip=rec.host, username=rec.username or "admin", password=crypto.decrypt(rec.password_encrypted) or "",
        port=dvr_device.DEFAULT_PORT,  # DVRIP; rec.port — RTSP
        access_source=_("из настроек регистратора"),
        audit_label=f"Видеонаблюдение: регистратор «{rec.name}»", audit_action="surveillance.device_change",
        entity_type="dvr_recorder", entity_id=rec.id, on_network=on_network, on_password=on_password,
        extra={
            "network_confirm": _("Записать сетевые настройки на регистратор? При ошибке он пропадёт из сети, и кадры с камер перестанут сниматься."),
            "password_confirm": _("Сменить пароль регистратора? Новый пароль сохранится и в настройках видеонаблюдения."),
        },
    )


def _camera_device(cam: DvrCamera) -> Device:
    rec = cam.recorder
    base = {"audit_label": f"Видеонаблюдение: «{cam.label}»", "audit_action": "surveillance.device_change",
            "entity_type": "dvr_camera", "entity_id": cam.id}
    try:
        channels = dvr_device.recorder_channels(rec)
    except (DvripError, OSError) as exc:
        return Device(ip=None, unreachable=_("Регистратор не ответил, адрес камеры не узнать: {error}", error=str(exc)), **base)
    info = channels[cam.channel - 1] if 0 < cam.channel <= len(channels) else None
    if not info:
        return Device(ip=None, unreachable=_("В канале {n} регистратора нет IP-камеры — настраивать нечего.", n=cam.channel), **base)
    return Device(
        ip=info["ip"], username=info["username"], password=info["password"], port=info["port"],
        access_source=_("как у канала {n} регистратора «{name}»", n=cam.channel, name=rec.name),
        password_note=_("Не забудьте сменить его и в канале регистратора."),
        extra={"network_confirm": _("Записать сетевые настройки на камеру? Если адрес сменится, регистратор потеряет камеру, пока в его канале не указан новый адрес.")},
        **base,
    )


def _device_page(device: Device, endpoint: str, dom_id: str, **ids):
    urls = {a: url_for(endpoint, action=a, **ids) for a in dvr_device.ACTIONS}
    return render_template("devices/_device.html", **dvr_device.context(device, urls, dom_id))


@bp.route("/recorders/<int:recorder_id>/device")
@grant_required("equipment")
def recorder_device(recorder_id):
    rec = database.db_session.get(DvrRecorder, recorder_id) or abort(404)
    return _device_page(_recorder_device(rec), "surveillance.recorder_device_action", f"rec{rec.id}", recorder_id=rec.id)


@bp.route("/recorders/<int:recorder_id>/device/<action>", methods=["POST"])
@grant_required("equipment")
def recorder_device_action(recorder_id, action):
    rec = database.db_session.get(DvrRecorder, recorder_id) or abort(404)
    return dvr_device.run(_recorder_device(rec), action)


@bp.route("/cameras/<int:camera_id>/device")
@grant_required("equipment")
def camera_device(camera_id):
    cam = database.db_session.get(DvrCamera, camera_id) or abort(404)
    return _device_page(_camera_device(cam), "surveillance.camera_device_action", f"cam{cam.id}", camera_id=cam.id)


@bp.route("/cameras/<int:camera_id>/device/<action>", methods=["POST"])
@grant_required("equipment")
def camera_device_action(camera_id, action):
    cam = database.db_session.get(DvrCamera, camera_id) or abort(404)
    return dvr_device.run(_camera_device(cam), action)


def _live_streams(count):
    """Потоки видео по строкам камер. Страница, открытая до появления этого
    поля, его не пришлёт — без дополнения zip() обрезал бы список камер."""
    values = request.form.getlist("camera_live_stream")
    return values + [""] * (count - len(values))


@bp.route("/recorders/new", methods=["POST"])
@grant_required("equipment")
def create_recorder():
    f = request.form
    name = f.get("name", "").strip()
    host = f.get("host", "").strip()
    if not name or not host:
        flash(_("Укажите название и адрес регистратора."), "danger")
        return redirect(url_for("surveillance.view"))

    port_raw = f.get("port", "").strip()
    try:
        port = int(port_raw) if port_raw else 554
    except ValueError:
        flash(_("Порт должен быть числом."), "danger")
        return redirect(url_for("surveillance.view"))

    password = f.get("password", "")
    recorder = DvrRecorder(
        name=name,
        host=host,
        port=port,
        username=f.get("username") or None,
        password_encrypted=crypto.encrypt(password) if password else None,
        comment=f.get("comment") or None,
    )
    database.db_session.add(recorder)
    database.db_session.flush()  # нужен recorder.id для камер

    labels = request.form.getlist("camera_label")
    channels = request.form.getlist("camera_channel")
    streams = request.form.getlist("camera_stream")
    live_streams = _live_streams(len(channels))
    added = 0
    for label, channel_raw, stream_raw, live_raw in zip(labels, channels, streams, live_streams):
        channel_raw = channel_raw.strip()
        if not channel_raw:
            continue  # пустая строка камеры (например, убрали кнопкой на клиенте, но строка осталась) — пропускаем
        try:
            channel = int(channel_raw)
            stream = int(stream_raw) if stream_raw.strip() else 0
            live_stream = int(live_raw) if live_raw.strip() else 1
        except ValueError:
            continue
        database.db_session.add(DvrCamera(
            recorder_id=recorder.id,
            label=label.strip() or _("Камера {n}", n=added + 1),
            channel=channel,
            stream=stream,
            live_stream=live_stream,
            sort_order=added,
        ))
        added += 1

    database.db_session.commit()
    flash(_("Регистратор добавлен."), "success")
    return redirect(url_for("surveillance.view"))


@bp.route("/recorders/<int:recorder_id>/edit", methods=["POST"])
@grant_required("equipment")
def edit_recorder(recorder_id):
    """
    Правит и сам регистратор, и список его камер разом (та же форма, что и
    создание, см. view.html: editRecorderModal). Пустой пароль — не менять
    (как везде в приложении для секретов, см. bank_sync/electricity_monitor).

    Камеры сверяются с уже существующими ПО ID (camera_id — скрытое поле
    каждой строки формы, см. surveillance/_camera_row.html), а не
    удаляются все разом с созданием заново: иначе неизменившаяся камера
    теряла бы связь со уже снятым на диске кадром (snapshot_path — по id
    камеры) до следующего кадра раз в 5 минут (см. scripts/dvr_snapshot.py).
    Убранную из формы камеру удаляем вместе с её файлом кадра на диске,
    если он есть — иначе такие файлы копились бы бесхозными.
    """
    recorder = database.db_session.get(DvrRecorder, recorder_id)
    if recorder is None:
        abort(404)

    f = request.form
    name = f.get("name", "").strip()
    host = f.get("host", "").strip()
    if not name or not host:
        flash(_("Укажите название и адрес регистратора."), "danger")
        return redirect(url_for("surveillance.view"))

    port_raw = f.get("port", "").strip()
    try:
        port = int(port_raw) if port_raw else 554
    except ValueError:
        flash(_("Порт должен быть числом."), "danger")
        return redirect(url_for("surveillance.view"))

    recorder.name = name
    recorder.host = host
    recorder.port = port
    recorder.username = f.get("username") or None
    password = f.get("password", "")
    if password:
        recorder.password_encrypted = crypto.encrypt(password)
    recorder.comment = f.get("comment") or None

    existing_by_id = {c.id: c for c in recorder.cameras}
    camera_ids = request.form.getlist("camera_id")
    labels = request.form.getlist("camera_label")
    channels = request.form.getlist("camera_channel")
    streams = request.form.getlist("camera_stream")
    live_streams = _live_streams(len(channels))

    seen_ids = set()
    sort_order = 0
    for cam_id_raw, label, channel_raw, stream_raw, live_raw in zip(
            camera_ids, labels, channels, streams, live_streams):
        channel_raw = channel_raw.strip()
        if not channel_raw:
            continue  # пустая строка камеры (убрали кнопкой на клиенте, но строка осталась) — пропускаем
        try:
            channel = int(channel_raw)
            stream = int(stream_raw) if stream_raw.strip() else 0
            live_stream = int(live_raw) if live_raw.strip() else 1
        except ValueError:
            continue
        camera_label = label.strip() or _("Камера {n}", n=sort_order + 1)
        cam_id = int(cam_id_raw) if cam_id_raw.strip().isdigit() else None
        if cam_id is not None and cam_id in existing_by_id:
            camera = existing_by_id[cam_id]
            camera.label = camera_label
            camera.channel = channel
            camera.stream = stream
            camera.live_stream = live_stream
            camera.sort_order = sort_order
            seen_ids.add(cam_id)
        else:
            database.db_session.add(DvrCamera(
                recorder_id=recorder.id, label=camera_label,
                channel=channel, stream=stream, live_stream=live_stream, sort_order=sort_order,
            ))
        sort_order += 1

    for cam_id, camera in existing_by_id.items():
        if cam_id not in seen_ids:
            database.db_session.delete(camera)
            snap_path = snapshot_path(recorder.id, cam_id)
            if os.path.exists(snap_path):
                os.remove(snap_path)
            shutil.rmtree(history_dir(recorder.id, cam_id), ignore_errors=True)

    database.db_session.commit()
    flash(_("Регистратор изменён."), "success")
    return redirect(url_for("surveillance.view"))


@bp.route("/recorders/<int:recorder_id>/delete", methods=["POST"])
@grant_required("equipment")
def delete_recorder(recorder_id):
    recorder = database.db_session.get(DvrRecorder, recorder_id)
    if recorder is None:
        abort(404)
    database.db_session.delete(recorder)  # каскадом удалит и DvrCamera (ondelete=CASCADE)
    database.db_session.commit()
    shutil.rmtree(os.path.join(current_app.config["DVR_SNAPSHOT_FOLDER"], str(recorder_id)), ignore_errors=True)
    flash(_("Регистратор удалён."), "success")
    return redirect(url_for("surveillance.view"))
