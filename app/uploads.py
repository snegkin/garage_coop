"""Общая функция сохранения загруженного файла на диск (без привязки к модели)."""
import io
import logging
import os
import time
import uuid

import requests
from PIL import Image

from .api_log import mask_secrets_in_text
from .images import shrink_image

log = logging.getLogger(__name__)

# Дефолтный белый список для "документных" загрузок (новости, протоколы,
# документы, акты сверки и т.п.). Раньше все вызовы save_upload() шли без
# allowed_ext вообще — можно было залить .html/.svg/.js и получить их обратно
# отданными тем же origin'ом (send_from_directory отдаёт их с исходным
# content-type/встроенным <script>) — то есть stored XSS. .svg сюда
# намеренно не входит: он может содержать <script>, для картинок есть
# отдельный ALLOWED_PHOTO_EXT в garages.py (jpg/png/webp/gif).
DEFAULT_ALLOWED_EXT = {
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".odt", ".ods",
    ".jpg", ".jpeg", ".png", ".gif", ".webp",
    ".txt", ".csv",
}

# Расширенный список для вложений вики (см. wiki.py: _save_attachments) —
# страницы вики часто используются для хранения конфигураций устройств
# (роутеры, DVR и т.п.) и архивов с такими конфигами/бэкапами, поэтому
# список дополнен текстовыми форматами конфигов и архивами. Ни один из них
# не исполняется браузером как скрипт/разметка (в отличие от .html/.svg/.js,
# которые намеренно нигде не разрешены — см. комментарий к
# DEFAULT_ALLOWED_EXT выше), так что риск stored XSS тот же. os.path.splitext
# в save_upload() берёт только ПОСЛЕДНЕЕ расширение — для "архив.tar.gz"
# это ".gz", отдельно перечислять ".tar.gz" не нужно.
WIKI_ATTACHMENT_ALLOWED_EXT = DEFAULT_ALLOWED_EXT | {
    ".conf", ".cfg", ".ini", ".json", ".xml", ".yaml", ".yml", ".ovpn",
    ".zip", ".rar", ".7z", ".tar", ".gz", ".bz2",
}

# Что браузер умеет показать сам — такие документы открываются «Просмотреть»
# во вкладке (Content-Disposition: inline), остальные только скачиваются.
INLINE_VIEW_EXT = {".pdf", ".jpg", ".jpeg", ".png", ".gif", ".webp"}


def inline_viewable(file_path: str | None) -> bool:
    return bool(file_path) and os.path.splitext(file_path)[1].lower() in INLINE_VIEW_EXT


def save_upload(file_storage, upload_folder: str, allowed_ext: set[str] | None = DEFAULT_ALLOWED_EXT) -> str | None:
    """
    Сохраняет загруженный файл под случайным именем в upload_folder.
    Возвращает сохранённое имя файла (для записи в БД) или None, если файла
    не было / расширение не разрешено.

    allowed_ext по умолчанию — DEFAULT_ALLOWED_EXT (безопасный для веба
    список). Передайте allowed_ext=None явно, только если точно нужно снять
    ограничение (не рекомендуется), либо свой набор — как для фото гаражей.
    """
    if not file_storage or not file_storage.filename:
        return None
    ext = os.path.splitext(file_storage.filename)[1].lower()
    if allowed_ext is not None and ext not in allowed_ext:
        return None
    stored_name = f"{uuid.uuid4().hex}{ext}"
    path = os.path.join(upload_folder, stored_name)
    file_storage.save(path)
    # Фото с телефона — до MAX_SIDE px и пережать (app/images.py).
    shrink_image(path)
    return stored_name


DOWNLOAD_MAX_BYTES = 20 * 1024 * 1024  # больше Telegram боту и не отдаёт
DOWNLOAD_SECONDS = 30
_IMAGE_FORMAT_EXT = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp", "GIF": ".gif"}


def _download(url: str, max_bytes: int, **request_kwargs) -> bytes:
    data = bytearray()
    deadline = time.monotonic() + DOWNLOAD_SECONDS
    with requests.get(url, timeout=10, stream=True, **request_kwargs) as resp:
        if resp.status_code != 200:
            raise ValueError(f"HTTP {resp.status_code}")
        for chunk in resp.iter_content(64 * 1024):
            data += chunk
            if len(data) > max_bytes or time.monotonic() > deadline:
                raise ValueError("файл слишком большой или долго качается")
    return bytes(data)


def download_pdf(url: str, upload_folder: str, **request_kwargs) -> str | None:
    """Как download_image, но PDF для чата (с превью, до PDF_MAX_BYTES)."""
    from .chat_files import PDF_MAX_BYTES, save_pdf
    try:
        stored_name = save_pdf(_download(url, PDF_MAX_BYTES, **request_kwargs), upload_folder)
        if stored_name is None:
            raise ValueError("не PDF")
    except (requests.RequestException, OSError, ValueError) as exc:
        log.warning("PDF не скачан: %s", mask_secrets_in_text(str(exc)))
        return None
    return stored_name


def download_image(url: str, upload_folder: str, **request_kwargs) -> str | None:
    """Скачивает картинку в upload_folder -> имя файла. Не вышло (сеть, не
    картинка, слишком большая) — None и строка в логе: вызывающий обходится
    без картинки. Тип — по содержимому, адресу и заголовкам не верим."""
    try:
        data = _download(url, DOWNLOAD_MAX_BYTES, **request_kwargs)
        with Image.open(io.BytesIO(data)) as img:
            ext = _IMAGE_FORMAT_EXT.get(img.format)
            img.verify()
        if ext is None:
            raise ValueError("формат не поддерживается")
    except (requests.RequestException, OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        log.warning("картинка не скачана: %s", mask_secrets_in_text(str(exc)))
        return None
    stored_name = f"{uuid.uuid4().hex}{ext}"
    path = os.path.join(upload_folder, stored_name)
    with open(path, "wb") as fh:
        fh.write(data)
    shrink_image(path)
    return stored_name
