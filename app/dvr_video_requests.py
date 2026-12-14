"""
Запросы видео из архива регистратора (раздел «Видеонаблюдение»).

Член кооператива выбирает камеру (одну: один запрос — одно начисление),
день или диапазон дней по календарю архива (archive_month: дни и часы, где
запись есть), время с/по — до MAX_CAMERA_HOURS — и способ получения:
скачать с сайта (до SITE_MAX_HOURS) или папкой Яндекс Диска. Одобрения
правления не нужно: о запросе правлению приходит уведомление (журнал,
группа «Видеонаблюдение»).

Выгружает cron, scripts/dvr_video.py (раз в минуту, своя блокировка — не
общая серверная): по одному запросу, старые первыми, почасовыми частями
(split_hours). Видео из архива — DVRIP по VPN (app/dvrip.py), в .mp4 без
перекодирования (app/dvr_video.py). Каждая готовая часть сразу ложится на
сайт или на Диск и запоминается (DvrVideoRequest.parts): связь с
территорией неустойчива, обрыв — запрос снова в очереди и через паузу
(RETRY_DELAYS) продолжает с недостающей части. MAX_ATTEMPTS неудач
подряд — отдаётся то, что выгрузилось, остальное перечислено в error.

Плата — PRICE_PER_HOUR за каждый начатый час записанного и выгруженного
видео, на личный счёт запросившего, вид взноса telecom_disputes
(«Телекоммуникационные услуги»), и только когда видео готово: в
пропусках записи (регистратор был выключен) платить не за что, нет записи
совсем — запрос «не выполнен» без начисления. Запросы правления бесплатные.

Готовое видео доступно VIDEO_TTL: на сайте — запросившему и правлению, на
Диске — по публичной ссылке на папку; потом файлы удаляются (начисление остаётся).
Время запроса — местное время регистратора (сервер и регистратор — МСК).
"""
import datetime as dt
import json
import math
import os
import secrets
import shutil
from decimal import Decimal

from flask import current_app

from . import audit, database, notifications
from .models import Charge, DvrCamera, DvrVideoRequest, FeeType, MemberAccount, Person, User

PRICE_PER_HOUR = Decimal("100")
VIDEO_TTL = dt.timedelta(hours=6)
MAX_CAMERA_HOURS = 12         # на один запрос
SITE_MAX_HOURS = 6            # длиннее — только папкой на Диске: на сервере мало места (час ≈ 0,5 ГБ)
ARCHIVE_DAYS = 120            # глубже архива у регистратора всё равно нет (у Восхода ~2 мес.)
DOWNLOAD_LIMIT = dt.timedelta(minutes=90)   # на одну часовую часть
STALE_RUNNING = dt.timedelta(hours=2)       # «выгружается» дольше — процесс умер
MAX_ATTEMPTS = 12             # неудач подряд без продвижения — отдать, что выгрузилось
RETRY_DELAYS = (2, 5, 10, 20, 30)           # мин до повтора после обрыва: 1-я, 2-я, … неудача
MIN_FREE_BYTES = 2 * 1024 ** 3              # меньше свободного на сервере — часть не начинаем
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
    if delivery == "site" and (end - begin).total_seconds() / 3600 > SITE_MAX_HOURS:
        raise RequestError(f"Видео длиннее {SITE_MAX_HOURS} ч — только ссылкой на Яндекс Диск.")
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
    """Пропуски записи внутри запроса — для подписи «записи нет с … по …».
    Только в выгруженных частях: невыгруженные — в req.error, это не «нет записи»."""
    parts = parts_of(req)
    if parts:
        ranges = [(dt.datetime.fromisoformat(p["b"]), dt.datetime.fromisoformat(p["e"]))
                  for p in parts if p["state"] != "todo"]
    else:
        ranges = [(req.begin, req.end)] if req.status == "ready" else []
    gaps = []
    for lo, hi in ranges:
        cursor = lo
        for b, e in segments_of(req):
            if e <= lo or b >= hi:
                continue
            if (b - cursor).total_seconds() > 60:
                gaps.append((cursor, b))
            cursor = max(cursor, e)
        if (hi - cursor).total_seconds() > 60:
            gaps.append((cursor, hi))
    merged = []  # соседние части без записи — одной строкой
    for b, e in gaps:
        if merged and merged[-1][1] == b:
            merged[-1] = (merged[-1][0], e)
        else:
            merged.append((b, e))
    return merged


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
    """Готовые видео с истёкшей ссылкой: файлы удаляются, запрос — «срок истёк»."""
    now = now or dt.datetime.utcnow()
    due = (database.db_session.query(DvrVideoRequest)
           .filter(DvrVideoRequest.status == "ready", DvrVideoRequest.expires_at <= now).all())
    for req in due:
        _remove_files(req)
        req.status = "expired"
    # «Выгружается» дольше STALE_RUNNING — процесс умер (перезапуск сервера):
    # выгруженные части остаются, дальше — с недостающей.
    for req in (database.db_session.query(DvrVideoRequest)
                .filter(DvrVideoRequest.status == "running", DvrVideoRequest.started_at <= now - STALE_RUNNING)):
        req.status, req.error = "queued", "выгрузка прервалась, продолжится"
        req.attempts = (req.attempts or 0) + 1
    database.db_session.commit()
    return len(due)


def _remove_files(req: DvrVideoRequest) -> None:
    names = [p["file"] for p in parts_of(req) if p.get("file") and req.delivery != "disk"]
    if req.file_name:
        names.append(req.file_name)
    for name in names:
        try:
            os.remove(os.path.join(video_dir(), name))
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


# --- почасовые части ----------------------------------------------------------

def split_hours(begin: dt.datetime, end: dt.datetime) -> list[tuple[dt.datetime, dt.datetime]]:
    """Интервал — по границам часов: 22:30–02:00 → 22:30–23:00, 23:00–00:00, …"""
    result, cursor = [], begin
    while cursor < end:
        nxt = min(end, cursor.replace(minute=0, second=0, microsecond=0) + dt.timedelta(hours=1))
        result.append((cursor, nxt))
        cursor = nxt
    return result


def parts_of(req: DvrVideoRequest) -> list[dict]:
    try:
        return json.loads(req.parts or "[]")
    except ValueError:
        return []


def _save_parts(req: DvrVideoRequest, parts: list[dict]) -> None:
    req.parts = json.dumps(parts, ensure_ascii=False)


def progress(req: DvrVideoRequest) -> tuple[int, int]:
    """(выгружено частей, всего) — для «выгружено 3 из 8 ч»."""
    parts = parts_of(req) or [{"state": "todo"}] * len(split_hours(req.begin, req.end))
    return sum(p["state"] != "todo" for p in parts), len(parts)


def part_label(part: dict) -> str:
    b, e = dt.datetime.fromisoformat(part["b"]), dt.datetime.fromisoformat(part["e"])
    return f"{b:%d.%m %H:%M}–{e:%H:%M}"


def download_parts(req: DvrVideoRequest) -> list[tuple[int, dict]]:
    """Части с файлом на сайте (delivery=site): (номер, часть)."""
    return [(i, p) for i, p in enumerate(parts_of(req)) if p["state"] == "done" and p.get("file")]


def part_path(req: DvrVideoRequest, index: int) -> str | None:
    parts = parts_of(req)
    if 0 <= index < len(parts) and parts[index].get("file") and req.delivery == "site":
        return os.path.join(video_dir(), parts[index]["file"])
    return None


def next_request(now: dt.datetime | None = None) -> DvrVideoRequest | None:
    now = now or dt.datetime.utcnow()
    return (database.db_session.query(DvrVideoRequest)
            .filter(DvrVideoRequest.status == "queued")
            .filter((DvrVideoRequest.retry_at.is_(None)) | (DvrVideoRequest.retry_at <= now))
            .order_by(DvrVideoRequest.id).first())


def _disk():
    from . import disk_exchange
    return disk_exchange.Disk(disk_exchange.token())


def _process_part(req: DvrVideoRequest, part: dict, fetch) -> None:
    """Одна часовая часть: выгрузить с регистратора, собрать .mp4, положить
    на сайт или на Диск. Исключение — часть не готова (повторим)."""
    from . import dvr_video
    if shutil.disk_usage(video_dir()).free < MIN_FREE_BYTES:
        raise OSError("на сервере мало места — продолжится позже")
    b, e = dt.datetime.fromisoformat(part["b"]), dt.datetime.fromisoformat(part["e"])
    stem = f"{req.id}-{secrets.token_hex(4)}"
    raw, out = os.path.join(video_dir(), f"{stem}.raw"), os.path.join(video_dir(), f"{stem}.mp4")
    try:
        (fetch or fetch_from_recorder)(req, b, e, raw)
        try:
            info = dvr_video.to_mp4(raw, b, e, out)
        except dvr_video.NoFrames:
            part.update(state="empty", rec=0, seg=[])
            return
        part["rec"] = info.recorded_seconds
        part["seg"] = [[x.isoformat(), y.isoformat()] for x, y in info.segments]
        if not info.recorded_seconds:
            part["state"] = "empty"
            return
        part["size"] = os.path.getsize(out)
        if req.delivery == "disk":
            path = f"{req.disk_path}/{_safe(req.camera_label)} {b:%Y-%m-%d %H.%M}-{e:%H.%M}.mp4"
            _disk().upload_file(path, out)
            part["file"] = path
        else:
            part["file"] = os.path.basename(out)  # остаётся на сервере до конца срока ссылки
        part["state"] = "done"
    finally:
        if os.path.exists(raw):
            os.remove(raw)
        if os.path.exists(out) and (req.delivery == "disk" or part.get("state") != "done"):
            os.remove(out)


def _safe(text: str) -> str:
    """Подпись камеры в пути на Диске: без «/» и прочего, что путь ломает."""
    return "".join(c if c.isalnum() or c in " -_." else "_" for c in text).strip() or "camera"


def _finish(req: DvrVideoRequest, parts: list[dict]) -> None:
    """Все части выгружены (или попытки кончились): итог, ссылка, плата."""
    done = [p for p in parts if p["state"] == "done"]
    req.recorded_seconds = sum(p.get("rec") or 0 for p in parts)
    req.segments = json.dumps([seg for p in parts for seg in p.get("seg") or []])
    req.file_size = sum(p.get("size") or 0 for p in done)
    req.finished_at = dt.datetime.utcnow()
    unfinished = [p for p in parts if p["state"] == "todo"]
    try:
        if not done:
            raise ValueError(req.error if unfinished and req.error else "за этот интервал записи нет")
        if req.delivery == "disk":
            req.public_url = _disk().publish(req.disk_path)
        req.status = "ready"
        req.expires_at = req.finished_at + VIDEO_TTL
        req.error = ("выгружено не всё, нет: " + ", ".join(part_label(p) for p in unfinished)
                     + (f" ({req.error})" if req.error else "")) if unfinished else None
        _charge(req)
    except Exception as exc:  # noqa: BLE001 — запрос «не выполнен», без платы
        _remove_files(req)
        req.status = "failed"
        req.error = str(exc)[:500] or exc.__class__.__name__
    req.retry_at = None


def process(req: DvrVideoRequest, fetch=None, deadline: dt.datetime | None = None) -> None:
    """Выгружает части запроса, пока не кончится время (deadline, UTC) или
    не оборвётся связь: тогда запрос снова в очереди и продолжит с
    недостающей части после паузы (RETRY_DELAYS). Все части готовы или
    MAX_ATTEMPTS неудач подряд — итог (_finish), плата, уведомление.
    fetch(req, begin, end, raw_path) — выгрузка сырого потока (в тестах — подмена)."""
    parts = parts_of(req)
    if not parts:
        parts = [{"b": b.isoformat(), "e": e.isoformat(), "state": "todo"} for b, e in split_hours(req.begin, req.end)]
        if req.delivery == "disk":
            from . import max_router, disk_exchange
            req.disk_path = (f"{DISK_ROOT}/{max_router.coop_code() or disk_exchange.MAIN_FOLDER}/"
                             f"{req.id}-{secrets.token_hex(4)} {_safe(req.camera_label)}")
    req.status, req.started_at, req.retry_at = "running", dt.datetime.utcnow(), None
    _save_parts(req, parts)
    database.db_session.commit()

    for part in parts:
        if part["state"] != "todo":
            continue
        if deadline and dt.datetime.utcnow() >= deadline:
            break
        try:
            _process_part(req, part, fetch)
        except Exception as exc:  # noqa: BLE001 — обрыв связи, Диск, место: повторим с этой части
            req.attempts = (req.attempts or 0) + 1
            req.error = str(exc)[:300] or exc.__class__.__name__
            delay = RETRY_DELAYS[min(req.attempts, len(RETRY_DELAYS)) - 1]
            req.retry_at = dt.datetime.utcnow() + dt.timedelta(minutes=delay)
            break
        req.attempts, req.error = 0, None
        _save_parts(req, parts)
        database.db_session.commit()  # готовая часть не потеряется при обрыве следующей

    _save_parts(req, parts)
    if all(p["state"] != "todo" for p in parts) or (req.attempts or 0) >= MAX_ATTEMPTS:
        _finish(req, parts)
        database.db_session.commit()
        _notify(req)
        return
    req.status = "queued"
    database.db_session.commit()


def fetch_from_recorder(req: DvrVideoRequest, begin: dt.datetime, end: dt.datetime, raw_path: str) -> None:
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
            client.download(camera.channel - 1, begin, end, out,
                            deadline=time.monotonic() + DOWNLOAD_LIMIT.total_seconds())


def run_queue(budget: dt.timedelta = dt.timedelta(minutes=50), fetch=None) -> int:
    """Запуск cron: удалить просроченное, выгружать очередь, пока есть время.
    Возвращает, сколько запросов брались в работу."""
    expire()
    done, started = 0, dt.datetime.utcnow()
    deadline = started + budget
    seen = set()
    while dt.datetime.utcnow() < deadline:
        req = next_request()
        if req is None or req.id in seen:  # оборвался и ждёт повтора — не крутим впустую
            break
        seen.add(req.id)
        process(req, fetch=fetch, deadline=deadline)
        done += 1
    return done


def person_name(req: DvrVideoRequest) -> str:
    person = database.db_session.get(Person, req.person_id) if req.person_id else None
    if person is not None:
        return person.full_name
    user = database.db_session.get(User, req.user_id) if req.user_id else None
    return user.username if user else "—"
