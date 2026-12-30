"""
Суточные ролики по каждой камере: все её снимки за день (раз в 5 минут,
288 штук) подряд, FPS кадров в секунду — чтобы быстро увидеть, что
изменилось на территории.

Собирает раз в час scripts/dvr_timelapse.py из истории камеры
(surveillance.history_dir): ролик за сегодня растёт — новые кадры
дописываются в конец, без перекодирования прежних. Время изменения файла —
время последнего вошедшего кадра. Хранятся KEEP_DAYS дней. Неделя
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


def _ffmpeg(args: list[str], out_path: str) -> None:
    result = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *args, "-movflags", "+faststart", out_path],
                            capture_output=True, text=True, timeout=FFMPEG_TIMEOUT_SECONDS)
    if result.returncode != 0 or not os.path.exists(out_path):
        raise RuntimeError(f"ffmpeg завершился с кодом {result.returncode}: {result.stderr.strip()[-300:]}")


def build(paths: list[str], out_path: str, last: dt.datetime) -> None:
    """Собирает ролик из кадров, а если он уже есть — дописывает их в конец.
    last — время последнего кадра. Размер — готового ролика или последнего
    кадра; остальные вписываются в него с полями: камеру могли переключить на
    другой поток, а H.264 не меняет размер посреди файла."""
    append = os.path.exists(out_path)
    width, height = _frame_size(out_path if append else paths[-1])
    out_dir = os.path.dirname(out_path)
    os.makedirs(out_dir, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out_dir, prefix=".build-") as work:
        # Жёсткие ссылки: подчистка истории во время сборки не помешает.
        for i, path in enumerate(paths):
            os.link(path, os.path.join(work, f"{i:05d}.jpg"))
        tmp_path = os.path.join(work, "out.mp4")
        _ffmpeg(
            ["-threads", "1", "-framerate", str(FPS),
             "-i", os.path.join(work, "%05d.jpg"),
             "-vf", f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
                    f"pad={width}:{height}:-1:-1,setsar=1,format=yuv420p",
             # -g: опорный кадр каждые 24 кадра (по умолчанию 250) — иначе шаг
             # на кадр назад на странице заметно тормозит.
             "-c:v", "libx264", "-threads", "1", "-preset", "veryfast", "-crf", "30", "-g", "24"], tmp_path)
        if append:
            os.link(out_path, os.path.join(work, "old.mp4"))
            list_path = os.path.join(work, "list.txt")
            with open(list_path, "w") as f:
                f.write("file old.mp4\nfile out.mp4\n")
            tmp_path = os.path.join(work, "joined.mp4")
            _ffmpeg(["-f", "concat", "-i", list_path, "-c", "copy"], tmp_path)
        os.utime(tmp_path, (last.timestamp(), last.timestamp()))
        os.replace(tmp_path, out_path)


def videos(recorder_id: int, camera_id: int) -> list[tuple[str, dt.date]]:
    """Готовые ролики камеры (имя, день), старые первыми."""
    result = []
    path = video_dir(recorder_id, camera_id)
    for name in os.listdir(path) if os.path.isdir(path) else ():
        if VIDEO_NAME_RE.match(name):
            result.append((name, dt.datetime.strptime(name, "%Y%m%d.mp4").date()))
    return sorted(result)


def update(recorder_id: int, camera_id: int, today: dt.date | None = None) -> int:
    """Собирает или дополняет новыми кадрами ролики камеры за вчера и за
    сегодня, удаляет старые. Возвращает, сколько роликов изменилось. Ошибка
    сборки — исключение, старые ролики уже подчищены."""
    today = today or dt.date.today()
    folder = video_dir(recorder_id, camera_id)
    for name, day in videos(recorder_id, camera_id):
        if day < today - dt.timedelta(days=KEEP_DAYS):
            _remove(os.path.join(folder, name))
    # Остатки сборки, прерванной перезагрузкой сервера.
    for name in os.listdir(folder) if os.path.isdir(folder) else ():
        if name.startswith(".build-"):
            shutil.rmtree(os.path.join(folder, name), ignore_errors=True)

    history = _frames(history_dir(recorder_id, camera_id))
    built = 0
    for day in (today - dt.timedelta(days=1), today):  # вчера — кадры после последнего вечернего запуска
        out_path = os.path.join(folder, f"{day:%Y%m%d}.mp4")
        frames = [(ts, path) for ts, path in history if ts.date() == day]
        if os.path.exists(out_path):
            done = os.path.getmtime(out_path)
            frames = [(ts, path) for ts, path in frames if ts.timestamp() > done]
        elif len(frames) < MIN_FRAMES:
            continue
        if not frames:
            continue
        free = shutil.disk_usage(current_app.config["DVR_SNAPSHOT_FOLDER"]).free
        if free < MIN_FREE_BYTES:
            raise RuntimeError(f"на диске свободно только {free // 1024 ** 2} МБ")
        build([path for _ts, path in frames], out_path, frames[-1][0])
        built += 1
    return built


def version(recorder_id: int, camera_id: int, name: str) -> int:
    """Для адреса ролика: сегодняшний меняется каждый час, а браузер хранит
    ролик в кэше — с новой версией адрес другой."""
    return int(os.path.getmtime(os.path.join(video_dir(recorder_id, camera_id), name)))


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
