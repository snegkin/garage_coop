"""
Суточные ролики по каждой камере: все её снимки за день (раз в 5 минут,
288 штук) подряд, FPS кадров в секунду — чтобы быстро увидеть, что
изменилось на территории.

Собирает ночью scripts/dvr_timelapse.py из истории камеры
(surveillance.history_dir), хранятся KEEP_DAYS дней. Неделя
отдельным файлом не делается — заняла бы ещё столько же места: плеер
(static/timelapse.js) проигрывает суточные ролики подряд.

По роликам видно, когда чья машина приезжает, поэтому, в отличие от
снимков, показываются только вошедшим (app/surveillance.py).

Имя ролика — <день>.mp4, день местный; имя кадра — отметка времени UTC.
"""
import datetime as dt
import os
import re
import shutil
import subprocess
import tempfile

from flask import current_app

FPS = 4
WIDTH = 1280
KEEP_DAYS = 7
MIN_FRAMES = 12  # совсем короткий ролик не нужен
# Меньше свободного места на диске — ролики не собираются: базе и сайту нужнее.
MIN_FREE_BYTES = 1024 ** 3
FFMPEG_TIMEOUT_SECONDS = 1200
FRAME_TIMEOUT_SECONDS = 20

FRAME_FORMAT = "%Y%m%d_%H%M%S.jpg"
VIDEO_NAME_RE = re.compile(r"^\d{8}\.mp4$")
# Ролики общего снимка, которые собирались 21.12.2026, до роликов по камерам.
_COMBINED_VIDEO_RE = re.compile(r"^(day|week|month)_\d{8}_\d{8}\.mp4$")


def _recorder_dir(recorder_id: int, *parts: str) -> str:
    return os.path.join(current_app.config["DVR_SNAPSHOT_FOLDER"], str(recorder_id), *parts)


def history_dir(recorder_id: int, camera_id: int) -> str:
    return _recorder_dir(recorder_id, "history", f"camera_{camera_id}")


def video_dir(recorder_id: int, camera_id: int) -> str:
    return _recorder_dir(recorder_id, "timelapse", f"camera_{camera_id}")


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
    вписываются в него с полями: камеру могли переключить на другой поток, а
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
             # -g: опорный кадр каждые 24 кадра (по умолчанию 250) — иначе шаг
             # на кадр назад на странице заметно тормозит.
             "-c:v", "libx264", "-threads", "1", "-preset", "veryfast", "-crf", "30", "-g", "24",
             "-movflags", "+faststart", tmp_path],
            capture_output=True, text=True, timeout=FFMPEG_TIMEOUT_SECONDS)
        if result.returncode != 0 or not os.path.exists(tmp_path):
            raise RuntimeError(f"ffmpeg завершился с кодом {result.returncode}: {result.stderr.strip()[-300:]}")
        os.replace(tmp_path, out_path)


def videos(recorder_id: int, camera_id: int) -> list[tuple[str, dt.date]]:
    """Готовые ролики камеры (имя, день), старые первыми."""
    result = []
    path = video_dir(recorder_id, camera_id)
    for name in os.listdir(path) if os.path.isdir(path) else ():
        if VIDEO_NAME_RE.match(name):
            result.append((name, dt.datetime.strptime(name, "%Y%m%d.mp4").date()))
    return sorted(result)


def update(recorder_id: int, camera_id: int, today: dt.date | None = None) -> bool:
    """Собирает ролик камеры за вчера, если его ещё нет, и удаляет старые.
    True — ролик собран. Ошибка сборки — исключение, старые ролики уже
    подчищены."""
    today = today or dt.date.today()
    folder = video_dir(recorder_id, camera_id)
    for name, day in videos(recorder_id, camera_id):
        if day < today - dt.timedelta(days=KEEP_DAYS):
            _remove(os.path.join(folder, name))
    # Остатки сборки, прерванной перезагрузкой сервера.
    for name in os.listdir(folder) if os.path.isdir(folder) else ():
        if name.startswith(".build-"):
            shutil.rmtree(os.path.join(folder, name), ignore_errors=True)

    yesterday = today - dt.timedelta(days=1)
    out_path = os.path.join(folder, f"{yesterday:%Y%m%d}.mp4")
    frames = [path for ts, path in _frames(history_dir(recorder_id, camera_id)) if ts.date() == yesterday]
    if len(frames) < MIN_FRAMES or os.path.exists(out_path):
        return False
    free = shutil.disk_usage(current_app.config["DVR_SNAPSHOT_FOLDER"]).free
    if free < MIN_FREE_BYTES:
        raise RuntimeError(f"на диске свободно только {free // 1024 ** 2} МБ")
    build(frames, out_path)
    return True


def cleanup(recorder_id: int, camera_ids: set[int]) -> None:
    """Удаляет ролики удалённых камер (их id SQLite может выдать новой
    камере) и прежние ролики общего снимка."""
    root = _recorder_dir(recorder_id, "timelapse")
    keep = {f"camera_{camera_id}" for camera_id in camera_ids}
    for name in os.listdir(root) if os.path.isdir(root) else ():
        path = os.path.join(root, name)
        if re.match(r"^camera_\d+$", name) and name not in keep:
            shutil.rmtree(path, ignore_errors=True)
        elif _COMBINED_VIDEO_RE.match(name):
            _remove(path)
