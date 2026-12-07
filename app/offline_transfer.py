"""
Обмен оффлайн-страницы с сервером через бота MAX. На территории ГСК
мобильный интернет только по белым спискам: сайт недоступен, MAX работает.
Телефон и сервер напрямую не связаны, поэтому обмен — файлом в личном
диалоге с ботом:

  туда      оффлайн-страница → «Отправить через MAX» → файл записей в диалог
            с ботом → сервер вносит записи (offline_sync.receive_entries —
            то же, что POST /offline/sync)
  обратно   бот присылает файл ответа: итоги по записям и свежий слепок
            (offline.snapshot_body) → «Загрузить ответ из MAX» на
            оффлайн-странице. Команда «слепок» — только слепок.

Повтор того же файла безопасен: запись с уже известным uuid не вносится
второй раз, возвращается её прежний итог.

Файл шифруется (в переписке MAX не должно лежать ФИО и телефонов всего
кооператива): ключ AES-256 у каждого пользователя свой, телефон получает его со слепком, пока есть
интернет. Ключ не хранится, а вычисляется (_key_bytes); сброс пароля и
отключение доступа меняют его (rotate_transfer_key). Чужой файл (другой
ключ) не расшифруется.

Формат файла: MAGIC + nonce (12 байт) + AES-GCM(ключ, nonce, данные,
aad=MAGIC); данные — JSON, сжатый gzip (или без сжатия, если браузер не
умеет CompressionStream — первым байтом «{»):
  с телефона  {"type": "coop-entries", "version": 1, "coop": код, "user_id",
               "created_at", "entries": [{uuid, kind, captured_at, payload,
               photo: JPEG в base64 | null}]}
  от бота     {"type": "coop-reply", "version": 1, "coop": код, "user_id",
               "created_at", "results": [{uuid, status, message}],
               "receipt_seq", "snapshot": {...}, "etag"}
Тот же файл и тот же ответ — при обмене через Яндекс Диск (app/disk_exchange.py,
source="disk"; в ответе тогда может быть "error" — текст, почему файл не принят).

Имя файла — «<код кооператива>__<что>-<время>.coop»: при одном боте на
несколько кооперативов основной отдаёт файл нужному по метке
(app/max_router.py), не спрашивая, с каким кооперативом работаем.
"""
import base64
import binascii
import datetime as dt
import gzip
import io
import json
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from flask import current_app, g

from .models import User

MAGIC = b"COOPX1"
NONCE_BYTES = 12
FILE_EXT = ".coop"
FILE_SEPARATOR = "__"
MAX_FILE_BYTES = 30 * 1024 * 1024
MAX_JSON_BYTES = 120 * 1024 * 1024  # распакованный — защита от «zip-бомбы»
MAX_ENTRIES = 500
VERSION = 1


NO_KEY = ("Режим белых списков на телефоне ещё не получил ключ для обмена через MAX: откройте её один раз "
          "с интернетом (обновятся данные), потом отправляйте записи заново.")


class TransferError(Exception):
    """Файл не принят — текст для человека."""


def _key_bytes(user: User) -> bytes:
    """Ключ пользователя: HKDF-SHA256 от ключа шифрования секретов сайта
    (как у bank_api.crypto: BANK_API_ENCRYPTION_KEY, иначе SECRET_KEY), id и
    версии. Не хранится; ключ сайта с сервера не уходит — телефон получает
    только свой производный ключ."""
    secret = current_app.config.get("BANK_API_ENCRYPTION_KEY") or current_app.config["SECRET_KEY"]
    return HKDF(
        algorithm=hashes.SHA256(), length=32, salt=b"coop-offline-transfer",
        info=f"user:{user.id}:v{user.offline_transfer_key_version or 0}".encode("ascii"),
    ).derive(secret.encode("utf-8"))


def transfer_key(user: User) -> str:
    """Ключ пользователя для телефона (base64)."""
    return base64.b64encode(_key_bytes(user)).decode("ascii")


def rotate_transfer_key(user: User) -> None:
    """Новый ключ: файлы со старым больше не расшифруются, телефон получит
    новый со следующим слепком (коммитит вызывающий)."""
    user.offline_transfer_key_version = (user.offline_transfer_key_version or 0) + 1


def file_code(filename: str | None) -> str | None:
    """Метка кооператива из имени файла обмена (или None — не наш файл)."""
    name = os.path.basename(filename or "")
    if not name.lower().endswith(FILE_EXT):
        return None
    code, sep, _rest = name.rpartition(FILE_SEPARATOR)
    return code if sep else ""


def is_transfer_file(filename: str | None) -> bool:
    return file_code(filename) is not None


def filename(what: str, code: str | None) -> str:
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    return f"{code + FILE_SEPARATOR if code else ''}{what}-{stamp}{FILE_EXT}"


def seal(obj: dict, key: bytes) -> bytes:
    nonce = os.urandom(NONCE_BYTES)
    plain = gzip.compress(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    return MAGIC + nonce + AESGCM(key).encrypt(nonce, plain, MAGIC)


def unseal(data: bytes, key: bytes | None) -> dict:
    if not data.startswith(MAGIC) or len(data) < len(MAGIC) + NONCE_BYTES + 16:
        raise TransferError("Это не файл записей режима белых списков.")
    if key is None:
        raise TransferError(NO_KEY)
    nonce = data[len(MAGIC):len(MAGIC) + NONCE_BYTES]
    try:
        plain = AESGCM(key).decrypt(nonce, data[len(MAGIC) + NONCE_BYTES:], MAGIC)
    except InvalidTag:
        raise TransferError("Файл не расшифровался: он сделан на телефоне другого человека или со старым ключом. "
                            "Обновите данные режима белых списков с интернетом и отправьте записи заново.")
    if plain[:2] == b"\x1f\x8b":
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(plain)) as gz:
                plain = gz.read(MAX_JSON_BYTES + 1)
        except (OSError, EOFError):
            raise TransferError("Файл повреждён.")
        if len(plain) > MAX_JSON_BYTES:
            raise TransferError("Файл слишком большой.")
    try:
        obj = json.loads(plain.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise TransferError("Файл повреждён.")
    if not isinstance(obj, dict):
        raise TransferError("Файл повреждён.")
    return obj


def _photo(value) -> bytes | None:
    if not isinstance(value, str) or not value:
        return None
    if value.startswith("data:"):
        value = value.partition(",")[2]
    try:
        return base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        return None


def reply(results: list[dict] | None = None, error: str | None = None) -> dict:
    """Ответ для g.user: итоги записей и свежий слепок (error — файл не
    принят, текст для человека; так отвечает обмен через Диск)."""
    from .max_router import coop_code
    from .offline import snapshot_body
    from .offline_sync import last_receipt_seq

    body, etag = snapshot_body()
    return {
        "type": "coop-reply", "version": VERSION, "coop": coop_code() or None, "user_id": g.user.id,
        "created_at": dt.datetime.now().isoformat(timespec="seconds"),
        # мс эпохи — телефон сравнивает с временем своего слепка (обмен через Диск)
        "created_ms": int(dt.datetime.now().timestamp() * 1000),
        "results": results or [], "receipt_seq": last_receipt_seq(g.user.id),
        "snapshot": json.loads(body), "etag": etag, **({"error": error} if error else {}),
    }


def receive(data: bytes, source: str | None = None) -> tuple[list[dict], bytes]:
    """Файл записей от g.user -> (итоги, файл ответа). Записи вносятся и
    коммитятся по одной (offline_sync.receive_entries). source — пометка
    канала в записях (offline_sync.SOURCE_NOTES: «disk» — через Диск)."""
    from .max_router import coop_code
    from .offline_sync import receive_entries, save_photo_bytes

    key = _key_bytes(g.user)
    packet = unseal(data, key)
    if packet.get("type") != "coop-entries" or not isinstance(packet.get("entries"), list):
        raise TransferError("Это не файл записей режима белых списков.")
    if packet.get("version") != VERSION:
        raise TransferError("Файл другой версии: откройте режим белых списков с интернетом.")
    if packet.get("user_id") != g.user.id:
        raise TransferError("Файл сделан под другой учётной записью.")
    code = coop_code() or None
    if (packet.get("coop") or None) != code:
        raise TransferError("Файл другого кооператива.")
    entries = packet["entries"]
    if len(entries) > MAX_ENTRIES:
        raise TransferError(f"Слишком много записей в одном файле (больше {MAX_ENTRIES}).")
    if source:
        for e in entries:
            if isinstance(e, dict) and isinstance(e.get("payload"), dict):
                e["payload"]["source"] = source
    photos = {str(e.get("uuid") or "")[:36]: e.get("photo") for e in entries if isinstance(e, dict)}
    results = receive_entries(entries, lambda uid: save_photo_bytes(_photo(photos.get(uid))))
    return results, seal(reply(results), key)


def snapshot_file() -> bytes:
    """Файл ответа без записей — только свежий слепок (команда «слепок»)."""
    return seal(reply(), _key_bytes(g.user))
