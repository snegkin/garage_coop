"""Общая функция сохранения загруженного файла на диск (без привязки к модели)."""
import os
import uuid

from .images import shrink_image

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
