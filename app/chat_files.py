"""
Вложения чатов (правления, общего, ревизионной комиссии): одна картинка или
один PDF на сообщение. Файл — в UPLOAD_FOLDER под случайным именем
(image_filename); у PDF вдобавок исходное имя (file_name) — по нему PDF и
отличается от картинки.

Превью PDF — первая страница картинкой (pdftoppm из poppler-utils) рядом с
файлом, <имя>-preview.jpg. Не получилось (нет pdftoppm, файл под паролем) —
в чате вместо превью значок.
"""
import io
import logging
import os
import re
import subprocess

from flask import abort, current_app, request, send_from_directory, url_for

from .i18n import translate as _
from .uploads import save_upload

log = logging.getLogger(__name__)

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
PDF_MAX_BYTES = 5 * 1024 * 1024
FILE_NAME_MAX = 255
PREVIEW_SIDE = 800  # px по длинной стороне
PREVIEW_SECONDS = 15


def is_pdf_data(data: bytes) -> bool:
    return b"%PDF-" in data[:1024]


def clean_file_name(name: str | None) -> str:
    """Имя файла для показа и отправки: без пути и управляющих символов."""
    name = re.sub(r"[\x00-\x1f\x7f]", "", (name or "").replace("\\", "/").rsplit("/", 1)[-1]).strip()
    stem = os.path.splitext(name)[0].strip() or "document"
    return stem[:FILE_NAME_MAX - 4] + ".pdf"


def _preview_name(stored_name: str) -> str:
    return os.path.splitext(stored_name)[0] + "-preview.jpg"


def make_pdf_preview(stored_name: str, upload_folder: str) -> bool:
    target = os.path.join(upload_folder, _preview_name(stored_name))
    try:
        # pdftoppm сам дописывает .jpg к имени результата
        result = subprocess.run(
            ["pdftoppm", "-f", "1", "-l", "1", "-singlefile", "-jpeg", "-scale-to", str(PREVIEW_SIDE),
             os.path.join(upload_folder, stored_name), target[:-len(".jpg")]],
            capture_output=True, timeout=PREVIEW_SECONDS, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.warning("превью PDF не сделано: %s", exc)
        if os.path.exists(target):  # недописанное
            os.unlink(target)
        return False
    return result.returncode == 0 and os.path.isfile(target)


def save_pdf(data: bytes, upload_folder: str) -> str | None:
    """PDF с превью -> имя файла в upload_folder; не PDF или больше
    PDF_MAX_BYTES — None."""
    if len(data) > PDF_MAX_BYTES or not is_pdf_data(data):
        return None
    from werkzeug.datastructures import FileStorage
    stored_name = save_upload(FileStorage(io.BytesIO(data), "document.pdf"), upload_folder, allowed_ext={".pdf"})
    make_pdf_preview(stored_name, upload_folder)
    return stored_name


def save_attachment() -> tuple[dict, str | None]:
    """Вложение из запроса отправки (поле image) -> (поля сообщения
    image_filename/file_name, ошибка). Без вложения — ({}, None)."""
    storage = request.files.get("image")
    if not storage or not storage.filename:
        return {}, None
    folder = current_app.config["UPLOAD_FOLDER"]
    if storage.filename.lower().endswith(".pdf"):
        data = storage.stream.read(PDF_MAX_BYTES + 1)
        if len(data) > PDF_MAX_BYTES:
            return {}, _("PDF больше {n} МБ — уменьшите файл.", n=PDF_MAX_BYTES // 1024 // 1024)
        stored_name = save_pdf(data, folder)
        if stored_name is None:
            return {}, _("Файл не похож на PDF.")
        return {"image_filename": stored_name, "file_name": clean_file_name(storage.filename)}, None
    stored_name = save_upload(storage, folder, allowed_ext=IMAGE_EXT)
    if not stored_name:
        return {}, _("Недопустимый формат файла. Разрешены: pdf, jpg, png, webp, gif.")
    return {"image_filename": stored_name}, None


def serialize(message, endpoint: str) -> dict:
    """Поля вложения в JSON сообщения: image_url — картинка, file — PDF."""
    if not message.image_filename:
        return {"image_url": None, "file": None}
    url = url_for(endpoint, message_id=message.id)
    if not message.file_name:
        return {"image_url": url, "file": None}
    folder = current_app.config["UPLOAD_FOLDER"]
    try:
        size = os.path.getsize(os.path.join(folder, message.image_filename))
    except OSError:
        size = None
    has_preview = os.path.isfile(os.path.join(folder, _preview_name(message.image_filename)))
    return {"image_url": None, "file": {
        "url": url, "name": message.file_name, "size": size,
        "preview_url": url_for(endpoint, message_id=message.id, preview=1) if has_preview else None,
    }}


def send(message):
    """Ответ с файлом вложения (доступ проверил вызывающий); ?preview=1 —
    первая страница PDF. PDF открывается во вкладке браузера."""
    if not message.image_filename:
        abort(404)
    folder = current_app.config["UPLOAD_FOLDER"]
    if not message.file_name:
        return send_from_directory(folder, message.image_filename)
    if request.args.get("preview"):
        return send_from_directory(folder, _preview_name(message.image_filename))
    return send_from_directory(folder, message.image_filename, mimetype="application/pdf",
                               as_attachment=False, download_name=message.file_name)
