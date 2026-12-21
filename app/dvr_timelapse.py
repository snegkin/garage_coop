"""
Ролики из общих снимков регистратора: сутки, неделя, месяц — 12 кадров в
секунду, чтобы быстро увидеть, что изменилось на территории.

- Сутки — все кадры combined/history за вчерашний день (раз в 5 минут,
  ~288 кадров, 24 с). Хранятся DAY_KEEP_DAYS дней.
- Неделя — часовые кадры за 7 дней (~168, 14 с).
- Месяц — часовые кадры за 30 дней, только светлое время (DAYLIGHT_HOURS):
  иначе картинка мигает «день — ночь».

История общих снимков живёт сутки, поэтому на неделю и месяц копятся
уменьшенные часовые кадры (archive_hourly, зовёт scripts/dvr_snapshot.py).
Ролики собирает ночью scripts/dvr_timelapse.py. По ним видно, когда чья
машина приезжает, поэтому, в отличие от снимков, показываются только
вошедшим (app/surveillance.py).

Имя ролика — <вид>_<первый день>_<последний день>.mp4, дни местные; имя
кадра — отметка времени UTC, как в combined/history.
"""
import datetime as dt
import os
import re
import shutil
import subprocess
import tempfile
from typing import NamedTuple

from flask import current_app

FPS = 12
WIDTH = 1920
HOURLY_KEEP_DAYS = 31
DAY_KEEP_DAYS = 30
WEEK_DAYS = 7
MONTH_DAYS = 30
DAYLIGHT_HOURS = range(9, 16)  # местные часы; светло и в декабре
MIN_FRAMES = 12  # меньше секунды — не ролик
FFMPEG_TIMEOUT_SECONDS = 1200
FRAME_TIMEOUT_SECONDS = 20

FRAME_FORMAT = "%Y%m%d_%H%M%S.jpg"
VIDEO_NAME_RE = re.compile(r"^(day|week|month)_(\d{8})_(\d{8})\.mp4$")


class Video(NamedTuple):
    name: str
    kind: str
    first: dt.date
    last: dt.date


def _recorder_dir(recorder_id: int, *parts: str) -> str:
    return os.path.join(current_app.config["DVR_SNAPSHOT_FOLDER"], str(recorder_id), *parts)


def history_dir(recorder_id: int) -> str:
    return _recorder_dir(recorder_id, "combined", "history")


def hourly_dir(recorder_id: int) -> str:
    return _recorder_dir(recorder_id, "combined", "hourly")


def video_dir(recorder_id: int) -> str:
    return _recorder_dir(recorder_id, "timelapse")


def _frames(dir_path: str) -> list[tuple[dt.datetime, str]]:
    """(местное время, путь) кадров папки, старые первыми."""
    result = []
    if os.path.isdir(dir_path):
        for name in os.listdir(dir_path):
            try:
                ts = dt.datetime.strptime(name, FRAME_FORMAT)
            except ValueError:
                continue
            result.append((ts.replace(tzinfo=dt.UTC).astimezone(), os.path.join(dir_path, name)))
    return sorted(result)


def _remove(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def archive_hourly(recorder_id: int, now: dt.datetime | None = None) -> int:
    """Первый кадр каждого часа истории — уменьшенной копией в hourly.
    Смотрит всю историю, а не только последний кадр: пропущенные часы
    добираются сами. Возвращает число новых кадров."""
    now = now or dt.datetime.now(dt.UTC)
    target_dir = hourly_dir(recorder_id)
    os.makedirs(target_dir, exist_ok=True)
    archived = _frames(target_dir)
    hours = {ts.strftime("%Y%m%d%H") for ts, _path in archived}
    added = 0
    for ts, path in _frames(history_dir(recorder_id)):
        hour = ts.strftime("%Y%m%d%H")
        if hour in hours:
            continue
        target = os.path.join(target_dir, os.path.basename(path))
        tmp_path = target[:-len(".jpg")] + ".tmp.jpg"
        try:
            result = subprocess.run(
                ["ffmpeg", "-y", "-loglevel", "error", "-i", path,
                 "-vf", f"scale='min({WIDTH},iw)':-2", "-q:v", "4", tmp_path],
                capture_output=True, timeout=FRAME_TIMEOUT_SECONDS)
        except (subprocess.TimeoutExpired, OSError):
            _remove(tmp_path)
            continue
        if result.returncode != 0 or not os.path.exists(tmp_path) or os.path.getsize(tmp_path) == 0:
            _remove(tmp_path)  # битый кадр — попробует следующий кадр этого часа
            continue
        os.replace(tmp_path, target)
        hours.add(hour)
        added += 1
    for ts, path in archived:
        if ts < now - dt.timedelta(days=HOURLY_KEEP_DAYS):
            _remove(path)
    return added


def _frame_size(path: str) -> tuple[int, int]:
    """Размер ролика по кадру: ширина не больше WIDTH, стороны чётные (H.264)."""
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height",
         "-of", "csv=p=0", path], capture_output=True, text=True, timeout=FRAME_TIMEOUT_SECONDS)
    if result.returncode != 0:
        raise RuntimeError(f"ffprobe: {result.stderr.strip()[-300:]}")
    width, height = (int(x) for x in result.stdout.strip().split(",")[:2])
    scale = min(1, WIDTH / width)
    return int(width * scale) // 2 * 2, round(height * scale) // 2 * 2


def build(paths: list[str], out_path: str) -> None:
    """Собирает ролик из кадров. Размер — по последнему кадру; остальные
    вписываются в него с полями: после добавления камеры сетка другая, а
    H.264 не меняет размер посреди файла."""
    width, height = _frame_size(paths[-1])
    out_dir = os.path.dirname(out_path)
    os.makedirs(out_dir, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out_dir, prefix=".build-") as work:
        # Жёсткие ссылки: подчистка истории во время сборки не помешает.
        for i, path in enumerate(paths):
            os.link(path, os.path.join(work, f"{i:05d}.jpg"))
        tmp_path = os.path.join(work, "out.mp4")
        result = subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-threads", "1", "-framerate", str(FPS),
             "-i", os.path.join(work, "%05d.jpg"),
             "-vf", f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
                    f"pad={width}:{height}:-1:-1,setsar=1,format=yuv420p",
             "-c:v", "libx264", "-threads", "1", "-preset", "veryfast", "-crf", "26",
             "-movflags", "+faststart", tmp_path],
            capture_output=True, text=True, timeout=FFMPEG_TIMEOUT_SECONDS)
        if result.returncode != 0 or not os.path.exists(tmp_path):
            raise RuntimeError(f"ffmpeg завершился с кодом {result.returncode}: {result.stderr.strip()[-300:]}")
        os.replace(tmp_path, out_path)


def videos(recorder_id: int) -> list[Video]:
    """Готовые ролики, новые первыми."""
    result = []
    path = video_dir(recorder_id)
    for name in os.listdir(path) if os.path.isdir(path) else ():
        match = VIDEO_NAME_RE.match(name)
        if match:
            first, last = (dt.datetime.strptime(x, "%Y%m%d").date() for x in match.group(2, 3))
            result.append(Video(name, match.group(1), first, last))
    return sorted(result, key=lambda v: (v.last, v.first), reverse=True)


def update(recorder_id: int, today: dt.date | None = None) -> tuple[list[str], list[str]]:
    """Собирает недостающие ролики по вчерашний день включительно и удаляет
    старые. Возвращает (собранные имена, ошибки); сбой одного ролика не
    мешает остальным, прежний ролик при этом остаётся."""
    today = today or dt.date.today()
    yesterday = today - dt.timedelta(days=1)
    hourly = _frames(hourly_dir(recorder_id))

    def period(frames, days):
        return [(ts, p) for ts, p in frames if today - dt.timedelta(days=days) <= ts.date() <= yesterday]

    plan = {
        "day": period(_frames(history_dir(recorder_id)), 1),
        "week": period(hourly, WEEK_DAYS),
        "month": [(ts, p) for ts, p in period(hourly, MONTH_DAYS) if ts.hour in DAYLIGHT_HOURS],
    }
    # Пока кадров накоплено мало: неделя из одного дня повторяла бы сутки,
    # а месяц короче недели — неделю.
    min_days = {"day": 1, "week": 2, "month": WEEK_DAYS + 1}

    built, errors = [], []
    for kind, frames in plan.items():
        if len(frames) < MIN_FRAMES or len({ts.date() for ts, _path in frames}) < min_days[kind]:
            continue
        name = f"{kind}_{frames[0][0]:%Y%m%d}_{frames[-1][0]:%Y%m%d}.mp4"
        out_path = os.path.join(video_dir(recorder_id), name)
        if os.path.exists(out_path):
            continue
        try:
            build([path for _ts, path in frames], out_path)
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
            errors.append(f"{name}: {exc}")
        else:
            built.append(name)

    seen = set()
    for video in videos(recorder_id):
        if video.kind == "day":
            old = video.last < today - dt.timedelta(days=DAY_KEEP_DAYS)
        else:
            old = video.kind in seen  # неделя и месяц — только последний
            seen.add(video.kind)
        if old:
            _remove(os.path.join(video_dir(recorder_id), video.name))
    # Остатки сборки, прерванной перезагрузкой сервера.
    if os.path.isdir(video_dir(recorder_id)):
        for name in os.listdir(video_dir(recorder_id)):
            if name.startswith(".build-"):
                shutil.rmtree(os.path.join(video_dir(recorder_id), name), ignore_errors=True)
    return built, errors
