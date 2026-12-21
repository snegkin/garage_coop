"""
Ролики из общих снимков регистратора: сутки, неделя, месяц — 12 кадров в
секунду, чтобы быстро увидеть, что изменилось на территории.

- Сутки — все кадры combined/history за вчерашний день (раз в 5 минут,
  288 кадров, 24 с). Хранятся DAY_KEEP_DAYS дней.
- Неделя (2 мин 48 с) и месяц (12 мин) — те же кадры без пропусков: склейка
  суточных роликов, без пережатия и без отдельного архива кадров.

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
DAY_KEEP_DAYS = 30
WEEK_DAYS = 7
MONTH_DAYS = 30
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


def _frame_size(path: str) -> tuple[int, int]:
    """Размер ролика по кадру или другому ролику: ширина не больше WIDTH, стороны чётные (H.264)."""
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height",
         "-of", "csv=p=0", path], capture_output=True, text=True, timeout=FRAME_TIMEOUT_SECONDS)
    if result.returncode != 0:
        raise RuntimeError(f"ffprobe: {result.stderr.strip()[-300:]}")
    width, height = (int(x) for x in result.stdout.strip().split(",")[:2])
    scale = min(1, WIDTH / width)
    return int(width * scale) // 2 * 2, round(height * scale) // 2 * 2


def _filter(size: tuple[int, int]) -> str:
    """Вписать в size с полями: после добавления камеры сетка другая, а
    H.264 не меняет размер посреди файла."""
    w, h = size
    return (f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:-1:-1,setsar=1,format=yuv420p")


# Опорный кадр каждые 2 секунды (-g): без него шаг на кадр назад на странице
# заставляет браузер раскодировать до 20 секунд ролика. Цена — +30 % размера.
ENCODE = ["-c:v", "libx264", "-threads", "1", "-preset", "veryfast", "-crf", "26", "-g", str(FPS * 2)]


def _run_ffmpeg(args: list[str], out_path: str) -> None:
    result = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *args, "-movflags", "+faststart", out_path],
                            capture_output=True, text=True, timeout=FFMPEG_TIMEOUT_SECONDS)
    if result.returncode != 0 or not os.path.exists(out_path):
        raise RuntimeError(f"ffmpeg завершился с кодом {result.returncode}: {result.stderr.strip()[-300:]}")


def build(paths: list[str], out_path: str) -> None:
    """Собирает ролик из кадров; размер — по последнему кадру."""
    size = _frame_size(paths[-1])
    out_dir = os.path.dirname(out_path)
    os.makedirs(out_dir, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out_dir, prefix=".build-") as work:
        # Жёсткие ссылки: подчистка истории во время сборки не помешает.
        for i, path in enumerate(paths):
            os.link(path, os.path.join(work, f"{i:05d}.jpg"))
        tmp_path = os.path.join(work, "out.mp4")
        _run_ffmpeg(["-threads", "1", "-framerate", str(FPS), "-i", os.path.join(work, "%05d.jpg"),
                     "-vf", _filter(size), *ENCODE], tmp_path)
        os.replace(tmp_path, out_path)


def join(paths: list[str], out_path: str) -> None:
    """Склеивает суточные ролики без пережатия. Если размер менялся (другая
    сетка камер), копированием их не склеить — такие сутки сначала
    пережимаются в размер последних."""
    size = _frame_size(paths[-1])
    with tempfile.TemporaryDirectory(dir=os.path.dirname(out_path), prefix=".build-") as work:
        listing = os.path.join(work, "list.txt")
        with open(listing, "w", encoding="utf-8") as f:
            for i, path in enumerate(paths):
                part = f"{i:05d}.mp4"
                if _frame_size(path) == size:
                    os.link(path, os.path.join(work, part))
                else:
                    _run_ffmpeg(["-threads", "1", "-i", path, "-vf", _filter(size), *ENCODE],
                                os.path.join(work, part))
                f.write(f"file '{part}'\n")
        tmp_path = os.path.join(work, "out.mp4")
        _run_ffmpeg(["-f", "concat", "-safe", "0", "-i", listing, "-c", "copy"], tmp_path)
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
    built, errors = [], []

    def make(name, func, paths):
        out_path = os.path.join(video_dir(recorder_id), name)
        if os.path.exists(out_path):
            return
        try:
            func(paths, out_path)
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
            errors.append(f"{name}: {exc}")
        else:
            built.append(name)

    frames = [path for ts, path in _frames(history_dir(recorder_id)) if ts.date() == yesterday]
    if len(frames) >= MIN_FRAMES:
        make(f"day_{yesterday:%Y%m%d}_{yesterday:%Y%m%d}.mp4", build, frames)

    days = sorted((v for v in videos(recorder_id) if v.kind == "day"), key=lambda v: v.first)
    # Пока суток накоплено мало, ролика нет: неделя из одного дня повторяла
    # бы сутки, а месяц короче недели — неделю.
    for kind, length, min_days in (("week", WEEK_DAYS, 2), ("month", MONTH_DAYS, WEEK_DAYS + 1)):
        part = [v for v in days if today - dt.timedelta(days=length) <= v.first <= yesterday]
        if len(part) >= min_days:
            make(f"{kind}_{part[0].first:%Y%m%d}_{part[-1].last:%Y%m%d}.mp4", join,
                 [os.path.join(video_dir(recorder_id), v.name) for v in part])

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
