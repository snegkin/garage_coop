"""Ужатие загруженных фотографий.

Снимок с телефона — 4000×3000 и 5–8 МБ, а на сайте он нигде не
показывается крупнее экрана. Такие файлы раздувают uploads/, а за ним
бэкапы: локальный (agents/backup/), внешний (scripts/backup_offsite.py) и
instance/backups/. Поэтому фото при загрузке уменьшается до MAX_SIDE по
длинной стороне и пережимается. Имя и расширение файла не меняются, так
что ссылки в БД остаются прежними. Уже загруженные файлы ужимает
scripts/shrink_uploads.py, по той же функции.

Что не трогаем:
- gif и анимированный webp (кадры потерялись бы);
- файлы, которые и так невелики;
- файлы, которые Pillow не открыл (битые, огромные): лучше оригинал,
  чем ошибка загрузки.

EXIF при пережатии не сохраняется. Поворот из EXIF (Orientation)
применяется к пикселям заранее, остальное (GPS, модель телефона) сайту
не нужно и только раскрывает, где снимали. ICC-профиль сохраняется.
"""
import logging
import os

from PIL import Image, ImageOps

log = logging.getLogger(__name__)

MAX_SIDE = 2000          # px по длинной стороне
JPEG_QUALITY = 85
WEBP_QUALITY = 85
# Меньше этого и не больше MAX_SIDE по стороне — оставляем как есть:
# пережатие небольшого файла почти ничего не даёт, а качество теряется.
MIN_BYTES = 1024 * 1024

SHRINK_EXT = {".jpg", ".jpeg", ".png", ".webp"}


def shrink_image(path: str) -> tuple[int, int] | None:
    """Ужимает фото на месте. Возвращает (было, стало) в байтах, если файл
    заменён, иначе None."""
    if os.path.splitext(path)[1].lower() not in SHRINK_EXT:
        return None
    tmp = f"{path}.shrink.tmp"
    try:
        before = os.path.getsize(path)
        with Image.open(path) as img:
            fmt = img.format
            if fmt not in ("JPEG", "PNG", "WEBP") or getattr(img, "is_animated", False):
                return None
            if max(img.size) <= MAX_SIDE and before <= MIN_BYTES:
                return None
            icc = img.info.get("icc_profile")
            out = ImageOps.exif_transpose(img)
            out.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS)
            params = {"icc_profile": icc} if icc else {}
            if fmt == "JPEG":
                if out.mode not in ("RGB", "L"):
                    out = out.convert("RGB")
                out.save(tmp, "JPEG", quality=JPEG_QUALITY, optimize=True, progressive=True, **params)
            elif fmt == "WEBP":
                out.save(tmp, "WEBP", quality=WEBP_QUALITY, method=6, **params)
            else:
                out.save(tmp, "PNG", optimize=True, **params)
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        log.warning("фото %s не ужато: %s", path, exc)
        if os.path.exists(tmp):
            os.remove(tmp)
        return None

    after = os.path.getsize(tmp)
    if after >= before:
        os.remove(tmp)
        return None
    os.replace(tmp, path)
    return before, after


# Уменьшенные копии фото гаражей для оффлайн-режима: на телефон уходят они,
# а не оригиналы (сотня фото по 0,5–0,8 МБ — 80–140 МБ на кооператив).
# Хватает узнать ворота и номер. Лежат в THUMB_FOLDER, создаются по первому
# запросу и пересоздаются, если оригинал новее.
THUMB_SIDE = 1280
THUMB_QUALITY = 72


def thumbnail(src: str, folder: str, side: int = THUMB_SIDE) -> str | None:
    """Путь к уменьшенной копии src (JPEG, не больше side по стороне) в
    folder; None — оригинала нет или Pillow его не открыл (тогда отдаём
    оригинал)."""
    try:
        src_mtime = os.path.getmtime(src)
    except OSError:
        return None
    name = f"{os.path.splitext(os.path.basename(src))[0]}-{side}.jpg"
    dst = os.path.join(folder, name)
    try:
        if os.path.getmtime(dst) >= src_mtime:
            return dst
    except OSError:
        pass
    os.makedirs(folder, exist_ok=True)
    tmp = f"{dst}.{os.getpid()}.tmp"
    try:
        with Image.open(src) as img:
            out = ImageOps.exif_transpose(img)
            out.thumbnail((side, side), Image.Resampling.LANCZOS)
            if out.mode not in ("RGB", "L"):
                out = out.convert("RGB")
            out.save(tmp, "JPEG", quality=THUMB_QUALITY, optimize=True, progressive=True)
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        log.warning("миниатюра %s не сделана: %s", src, exc)
        if os.path.exists(tmp):
            os.remove(tmp)
        return None
    os.replace(tmp, dst)
    return dst


def remove_thumbnails(file_name: str, folder: str) -> None:
    """Стереть уменьшенные копии файла (фото удалили или заменили)."""
    stem = os.path.splitext(os.path.basename(file_name))[0]
    try:
        names = os.listdir(folder)
    except OSError:
        return
    for name in names:
        if name.startswith(f"{stem}-") and name.endswith(".jpg"):
            try:
                os.remove(os.path.join(folder, name))
            except OSError:
                pass
