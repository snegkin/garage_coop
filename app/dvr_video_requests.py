"""
Запросы видео из архива регистратора (раздел «Видеонаблюдение»).

Член кооператива выбирает камеры, дату, время с/по и способ получения:
скачать с сайта или ссылкой Яндекс Диска. На каждую камеру — свой запрос
(DvrVideoRequest). Одобрения правления не нужно: о запросе правлению
приходит уведомление (журнал, группа «Видеонаблюдение»).

Выгружает cron, scripts/dvr_video.py (раз в минуту, своя блокировка — не
общая серверная: выгрузка часа идёт 10–20 минут и держала бы остальные
скрипты): по одному запросу, старые первыми. Видео из архива — DVRIP по VPN
(app/dvrip.py), в .mp4 без перекодирования (app/dvr_video.py).

Плата — PRICE_PER_HOUR за каждый начатый час записанного видео каждой
камеры, на личный счёт запросившего, вид взноса telecom_disputes
(«Телекоммуникационные услуги»), и только когда видео готово: в
пропусках записи (регистратор был выключен) платить не за что, нет записи
совсем — запрос «не выполнен» без начисления. Запросы правления бесплатные.

Готовое видео доступно VIDEO_TTL: на сайте — запросившему и правлению, на
Диске — по публичной ссылке; потом файл удаляется (начисление остаётся).
Время запроса — местное время регистратора (сервер и регистратор — МСК).
"""
import datetime as dt
import json
import math
import os
import secrets
from decimal import Decimal

from flask import current_app

from . import audit, database, notifications
from .models import Charge, DvrCamera, DvrVideoRequest, FeeType, MemberAccount, Person, User

PRICE_PER_HOUR = Decimal("100")
VIDEO_TTL = dt.timedelta(hours=6)
MAX_CAMERA_HOURS = 6          # на один запрос
ARCHIVE_DAYS = 120            # глубже архива у регистратора всё равно нет (у Восхода ~2 мес.)
DOWNLOAD_LIMIT = dt.timedelta(minutes=90)   # на одну камеру-интервал
STALE_RUNNING = dt.timedelta(hours=2)       # «выгружается» дольше — процесс умер
FEE_TYPE_CODE = "telecom_disputes"
DISK_ROOT = "app:/video"
ACTIVE = ("queued", "running")
STATUS_LABELS = {
    "queued": "в очереди", "running": "выгружается", "ready": "готово",
    "failed": "не выполнен", "expired": "срок ссылки истёк",
}


class RequestError(ValueError):
    pass


def video_dir() -> str:
    path = current_app.config["DVR_VIDEO_FOLDER"]
    os.makedirs(path, exist_ok=True)
    return path


def disk_available() -> bool:
    from . import disk_exchange
    return bool(disk_exchange.token())


def hours_billed(seconds: int | None) -> int:
    return math.ceil((seconds or 0) / 3600)


def price(seconds: float, cameras: int = 1) -> Decimal:
    """Цена заказа: начатые часы × камеры × PRICE_PER_HOUR."""
    return PRICE_PER_HOUR * hours_billed(int(seconds)) * cameras


def user_requests(user: User, board: bool, limit: int = 50) -> list[DvrVideoRequest]:
    """Свои запросы; правлению — все (кто и что смотрел)."""
    query = database.db_session.query(DvrVideoRequest)
    if not board:
        query = query.filter(DvrVideoRequest.user_id == user.id)
    return query.order_by(DvrVideoRequest.id.desc()).limit(limit).all()


def create_request(user: User, board: bool, camera_id: int | None, begin: dt.datetime, end: dt.datetime,
                   delivery: str, now: dt.datetime | None = None) -> DvrVideoRequest:
    """Проверяет и ставит в очередь запрос видео одной камеры (одна камера —
    одно начисление, его легко сверить); RequestError — что не так."""
    now = now or dt.datetime.now()
    camera = database.db_session.get(DvrCamera, camera_id) if camera_id else None
    if not camera_id:
        raise RequestError("Выберите камеру.")
    if camera is None:
        raise RequestError("Камера не найдена — обновите страницу.")
    if end <= begin:
        raise RequestError("Время «по» должно быть позже времени «с».")
    if end > now:
        raise RequestError("Видео можно запросить только за прошедшее время.")
    if begin < now - dt.timedelta(days=ARCHIVE_DAYS):
        raise RequestError(f"Архив регистратора хранится не дольше {ARCHIVE_DAYS} дней.")
    if (end - begin).total_seconds() / 3600 > MAX_CAMERA_HOURS:
        raise RequestError(f"За один раз — не больше {MAX_CAMERA_HOURS} ч видео.")
    if delivery not in ("site", "disk"):
        raise RequestError("Выберите, как получить видео.")
    if delivery == "disk" and not disk_available():
        raise RequestError("Яндекс Диск не подключён — выберите скачивание с сайта.")
    if not board and user.person_id is None:
        raise RequestError("Запрос видео доступен членам кооператива: учётная запись не связана с карточкой.")
    busy = (database.db_session.query(DvrVideoRequest)
            .filter(DvrVideoRequest.user_id == user.id, DvrVideoRequest.status.in_(ACTIVE)).count())
    if busy:
        raise RequestError("Предыдущий запрос ещё выгружается — дождитесь его.")
    try:
        recorded = archive_intervals(camera, begin, end)
    except Exception:  # регистратор не ответил — проверит выгрузка, плата всё равно только за записанное
        recorded = None
    if recorded == []:
        raise RequestError("За это время записи с этой камеры в архиве нет — выберите день и время по календарю.")

    req = DvrVideoRequest(
        user_id=user.id, person_id=user.person_id, camera_id=camera.id, camera_label=camera.label,
        begin=begin, end=end, delivery=delivery, is_free=board, status="queued",
    )
    database.db_session.add(req)
    database.db_session.flush()
    cost = "бесплатно (правление)" if board else f"до {price((end - begin).total_seconds()):.0f} ₽"
    audit.record("dvr_video.request",
                 f"Запрос видео: {camera.label} за {period_text(begin, end)}, {cost}",
                 entity_type="dvr_video_request", entity_id=req.id)
    return req


# --- что есть в архиве (для календаря запроса и проверки запроса) -----------

ARCHIVE_CACHE_TTL = dt.timedelta(minutes=5)
ARCHIVE_JOIN_GAP = dt.timedelta(minutes=2)   # файлы записи идут встык; меньший разрыв — не «нет записи»
_archive_cache: dict = {}


def _query_files(camera: DvrCamera, begin: dt.datetime, end: dt.datetime) -> list[tuple[dt.datetime, dt.datetime]]:
    """Записи канала камеры на регистраторе (DVRIP OPFileQuery): [(начало, конец)]."""
    from .bank_api import crypto
    from .dvrip import DEFAULT_PORT, DvripClient
    recorder = camera.recorder
    with DvripClient(recorder.host, DEFAULT_PORT, recorder.username or "admin",
                     crypto.decrypt(recorder.password_encrypted) or "", timeout=10) as client:
        return [(f["begin"], f["end"]) for f in client.query_files(camera.channel - 1, begin, end)]


def archive_intervals(camera: DvrCamera, begin: dt.datetime, end: dt.datetime) -> list[tuple[dt.datetime, dt.datetime]]:
    """Отрезки, за которые у камеры есть запись, внутри [begin, end): файлы
    склеены, если разрыв меньше ARCHIVE_JOIN_GAP. Ошибка связи — исключение."""
    merged: list[list[dt.datetime]] = []
    for b, e in sorted(_query_files(camera, begin, end)):
        b, e = max(b, begin), min(e, end)
        if e <= b:
            continue
        if merged and b - merged[-1][1] <= ARCHIVE_JOIN_GAP:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([b, e])
    return [(b, e) for b, e in merged]


def archive_month(camera: DvrCamera, year: int, month: int, now: dt.datetime | None = None) -> dict:
    """Календарь архива камеры за месяц: {"YYYY-MM-DD": [["ЧЧ:ММ", "ЧЧ:ММ"], ...]}
    — только дни, где запись есть. Кэш на ARCHIVE_CACHE_TTL: календарь листают,
    а регистратор отвечает на поиск не мгновенно."""
    now = now or dt.datetime.now()
    first = dt.datetime(year, month, 1)
    after = dt.datetime(year + (month == 12), month % 12 + 1, 1)
    key = (camera.id, year, month)
    cached = _archive_cache.get(key)
    if cached and now - cached[0] < ARCHIVE_CACHE_TTL:
        return cached[1]
    days: dict[str, list[list[str]]] = {}
    if first <= now:
        for b, e in archive_intervals(camera, first, min(after, now)):
            day = dt.datetime(b.year, b.month, b.day)
            while day < e:
                next_day = day + dt.timedelta(days=1)
                part_b, part_e = max(b, day), min(e, next_day)
                if part_e > part_b:
                    days.setdefault(day.strftime("%Y-%m-%d"), []).append(
                        [part_b.strftime("%H:%M"), "24:00" if part_e == next_day else part_e.strftime("%H:%M")])
                day = next_day
    _archive_cache[key] = (now, days)
    return days


def period_text(begin: dt.datetime, end: dt.datetime) -> str:
    if begin.date() == end.date():
        return f"{begin:%d.%m.%Y %H:%M}–{end:%H:%M}"
    return f"{begin:%d.%m.%Y %H:%M} – {end:%d.%m.%Y %H:%M}"


def segments_of(req: DvrVideoRequest) -> list[tuple[dt.datetime, dt.datetime]]:
    try:
        return [(dt.datetime.fromisoformat(b), dt.datetime.fromisoformat(e)) for b, e in json.loads(req.segments or "[]")]
    except (ValueError, TypeError):
        return []


def gaps_of(req: DvrVideoRequest) -> list[tuple[dt.datetime, dt.datetime]]:
    """Пропуски записи внутри запроса — для подписи «записи нет с … по …»."""
    gaps, cursor = [], req.begin
    for b, e in segments_of(req):
        if (b - cursor).total_seconds() > 60:
            gaps.append((cursor, b))
        cursor = max(cursor, e)
    if req.status == "ready" and (req.end - cursor).total_seconds() > 60:
        gaps.append((cursor, req.end))
    return gaps


def file_path(req: DvrVideoRequest) -> str | None:
    return os.path.join(video_dir(), req.file_name) if req.file_name else None


def can_download(req: DvrVideoRequest, user: User | None, board: bool) -> bool:
    return user is not None and (board or req.user_id == user.id)


# ---------------------------------------------------------------------------
# Очередь (cron)
# ---------------------------------------------------------------------------

def _account_for(person_id: int) -> MemberAccount | None:
    from .accounting import ensure_personal_member_accounts
    fee_type = database.db_session.query(FeeType).filter_by(code=FEE_TYPE_CODE).first()
    if fee_type is None:
        return None
    ensure_personal_member_accounts(person_id)
    database.db_session.flush()
    return (database.db_session.query(MemberAccount)
            .filter_by(person_id=person_id, fee_type_id=fee_type.id, garage_id=None, is_archived=False).first())


def _charge(req: DvrVideoRequest) -> None:
    """Плата за готовое видео — на счёт «Телекоммуникационные услуги»."""
    from .accounting import reallocate_member_charges
    if req.is_free or not req.recorded_seconds or req.person_id is None:
        return
    account = _account_for(req.person_id)
    if account is None:
        req.error = "плата не начислена: нет вида взноса «Телекоммуникационные услуги»"
        return
    hours = hours_billed(req.recorded_seconds)
    req.amount = PRICE_PER_HOUR * hours
    charge = Charge(
        account_id=account.id, year=dt.date.today().year, amount=req.amount, created_on=dt.date.today(),
        comment=f"Видео с камеры «{req.camera_label}» за {period_text(req.begin, req.end)} ({hours} ч)",
    )
    database.db_session.add(charge)
    database.db_session.flush()
    req.charge_id = charge.id
    reallocate_member_charges(account)


def _notify(req: DvrVideoRequest) -> None:
    from .notifications import path_for
    user = database.db_session.get(User, req.user_id) if req.user_id else None
    what = f"«{req.camera_label}» за {period_text(req.begin, req.end)}"
    if req.status == "ready":
        until = (req.expires_at + _utc_offset()).strftime("%d.%m %H:%M")
        body = f"Видео {what} готово, ссылка действует до {until}."
        if req.amount:
            body += f" Начислено {req.amount:.0f} ₽."
        subject = "Видео с камеры готово"
    else:
        body = f"Видео {what} не получено: {req.error or 'ошибка'}. Плата не начислена."
        subject = "Видео с камеры не получено"
    url = path_for("surveillance.view", _anchor="video-requests")
    notifications.notify(user, "my_requests", subject, body, url=url)


def _utc_offset() -> dt.timedelta:
    return dt.datetime.now() - dt.datetime.utcnow()


def expire(now: dt.datetime | None = None) -> int:
    """Готовые видео с истёкшей ссылкой: файл удаляется, запрос — «срок истёк»."""
    now = now or dt.datetime.utcnow()
    due = (database.db_session.query(DvrVideoRequest)
           .filter(DvrVideoRequest.status == "ready", DvrVideoRequest.expires_at <= now).all())
    for req in due:
        _remove_files(req)
        req.status = "expired"
    # «Выгружается» дольше STALE_RUNNING — процесс умер (перезапуск сервера).
    for req in (database.db_session.query(DvrVideoRequest)
                .filter(DvrVideoRequest.status == "running", DvrVideoRequest.started_at <= now - STALE_RUNNING)):
        req.status, req.error, req.finished_at = "failed", "выгрузка прервалась", now
        _notify(req)
    database.db_session.commit()
    return len(due)


def _remove_files(req: DvrVideoRequest) -> None:
    path = file_path(req)
    if path:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
    if req.disk_path:
        from . import disk_exchange
        try:
            disk_exchange.Disk(disk_exchange.token()).delete(req.disk_path)
        except disk_exchange.DiskError as exc:
            current_app.logger.warning("Видео %s не удалено с Диска: %s", req.id, exc)
            return  # повторим при следующем запуске
    req.public_url = None


def next_request() -> DvrVideoRequest | None:
    return (database.db_session.query(DvrVideoRequest).filter_by(status="queued")
            .order_by(DvrVideoRequest.id).first())


def process(req: DvrVideoRequest, fetch=None) -> None:
    """Выгрузить, собрать .mp4, отдать (сайт/Диск), начислить, уведомить.
    fetch(req, raw_path) -> None — выгрузка сырого потока (подменяется в тестах)."""
    from . import dvr_video
    req.status, req.started_at = "running", dt.datetime.utcnow()
    database.db_session.commit()
    raw = os.path.join(video_dir(), f"{req.id}.raw")
    name = f"{req.id}-{secrets.token_hex(4)}.mp4"
    out = os.path.join(video_dir(), name)
    try:
        (fetch or fetch_from_recorder)(req, raw)
        info = dvr_video.to_mp4(raw, req.begin, req.end, out)
        req.recorded_seconds = info.recorded_seconds
        req.segments = json.dumps([[b.isoformat(), e.isoformat()] for b, e in info.segments])
        if not info.recorded_seconds:
            raise ValueError("за этот интервал записи нет")
        req.file_size = os.path.getsize(out)
        if req.delivery == "disk":
            from . import disk_exchange, max_router
            disk = disk_exchange.Disk(disk_exchange.token())
            req.disk_path = f"{DISK_ROOT}/{max_router.coop_code() or disk_exchange.MAIN_FOLDER}/{name}"
            disk.upload_file(req.disk_path, out)
            req.public_url = disk.publish(req.disk_path)
            os.remove(out)
        else:
            req.file_name = name
        req.status = "ready"
        req.finished_at = dt.datetime.utcnow()
        req.expires_at = req.finished_at + VIDEO_TTL
        _charge(req)
    except Exception as exc:  # noqa: BLE001 — любой сбой: запрос «не выполнен», без платы
        if os.path.exists(out):
            os.remove(out)
        if req.disk_path:
            _remove_files(req)  # загрузилось, но не опубликовалось
            req.disk_path = None
        req.status, req.finished_at = "failed", dt.datetime.utcnow()
        req.error = str(exc)[:500] or exc.__class__.__name__
        req.file_name = None
    finally:
        if os.path.exists(raw):
            os.remove(raw)
    database.db_session.commit()
    _notify(req)


def fetch_from_recorder(req: DvrVideoRequest, raw_path: str) -> None:
    import time
    from .bank_api import crypto
    from .dvrip import DEFAULT_PORT, DvripClient
    camera = database.db_session.get(DvrCamera, req.camera_id) if req.camera_id else None
    if camera is None:
        raise ValueError("камера удалена")
    recorder = camera.recorder
    password = crypto.decrypt(recorder.password_encrypted) or ""
    # Канал в архиве DVRIP считается с 0, в RTSP (DvrCamera.channel) — с 1.
    with DvripClient(recorder.host, DEFAULT_PORT, recorder.username or "admin", password, timeout=20) as client:
        with open(raw_path, "wb") as out:
            client.download(camera.channel - 1, req.begin, req.end, out,
                            deadline=time.monotonic() + DOWNLOAD_LIMIT.total_seconds())


def run_queue(budget: dt.timedelta = dt.timedelta(minutes=50), fetch=None) -> int:
    """Запуск cron: удалить просроченное, выгрузить очередь (пока есть время)."""
    expire()
    done, started = 0, dt.datetime.utcnow()
    while dt.datetime.utcnow() - started < budget:
        req = next_request()
        if req is None:
            break
        process(req, fetch=fetch)
        done += 1
    return done


def person_name(req: DvrVideoRequest) -> str:
    person = database.db_session.get(Person, req.person_id) if req.person_id else None
    if person is not None:
        return person.full_name
    user = database.db_session.get(User, req.user_id) if req.user_id else None
    return user.username if user else "—"
