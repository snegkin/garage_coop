"""
Обмен режима белых списков (/offline/) с сайтом через Яндекс Диск.

На территории ГСК мобильный интернет только по белым спискам: на Мегафоне
наш сайт не открывается совсем, на Ростелекоме — через раз, а Диск
проходит у обоих (замеры страницей /offline/connection-check). Поэтому
телефон, не достучавшись до сайта, сам кладёт файл на Диск, а сайт раз в
минуту его забирает:

  телефон   app:/exchange/<кооператив>/in/<id пользователя>__<что>-<время>-<случайное>.coop
            — записи (или пустой список — «пришлите свежие данные»), тот же
            формат и ключ, что у файла для бота MAX (app/offline_transfer.py)
  сайт      scripts/field_exchange.py (cron, раз в минуту): забирает файлы
            своего кооператива, вносит записи (offline_transfer.receive →
            offline_sync.receive_entries), кладёт ответ — итоги и свежий
            слепок — в app:/exchange/<кооператив>/out/<id>/reply.coop
            (перезаписывается: телефону нужен только последний), потом
            удаляет принятый файл
  телефон   забирает reply.coop (static/offline/store.js, diskSync)

Аккаунт Диска один на все кооперативы (Восхода, gmvoshod), приложение
Яндекса с правом только «папка приложения» — токен видит лишь app:/.
Кооперативы разделены папками (<кооператив> — max_router.coop_code, у
основного «main»). Токен вставляет админ в настройки (страница логов
проверки связи), телефоны правления получают его со слепком.

Защита — не токен, а шифрование: файл зашифрован ключом пользователя
(AES-GCM, ключ вычисляется на сайте и не хранится), подделать запись от
чужого имени без ключа нельзя, прочитать — тоже. Удалённый кем-то файл не
теряет данных: телефон держит записи до ответа с итогом и шлёт их снова;
повтор записи с тем же uuid не вносит её второй раз. Файл, который не
расшифровался (старый ключ после сброса пароля), отвечается текстом ошибки
и удаляется.

Все запросы к Яндексу со страницы — без Referer (иначе downloader.disk
отвечает 403 без CORS) и с повтором при обрыве.
"""
import datetime as dt
import re

import requests
from flask import Blueprint, abort, current_app, flash, redirect, request, url_for

from . import audit, database
from .auth import login_required
from .bank_api import crypto
from .i18n import translate as _
from .models import DiskExchangeSettings, User
from .permissions import is_admin

bp = Blueprint("disk_exchange", __name__, url_prefix="/offline/disk-exchange")

API = "https://cloud-api.yandex.net/v1/disk"
ROOT = "app:/exchange"
MAIN_FOLDER = "main"   # у основного кооператива нет кода MAX
REPLY_NAME = "reply.coop"
TIMEOUT = (10, 90)
MAX_FILES_PER_RUN = 30
# <id пользователя>__<что>-<время>-<случайное>.coop
NAME_RE = re.compile(r"^(\d{1,9})__[\w.-]{1,80}\.coop$")


class DiskError(Exception):
    """Диск не ответил как надо — текст для админа."""


# ---------------------------------------------------------------------------
# Настройки
# ---------------------------------------------------------------------------

def settings() -> DiskExchangeSettings:
    row = database.db_session.query(DiskExchangeSettings).first()
    if row is None:
        row = DiskExchangeSettings()
        database.db_session.add(row)
        database.db_session.flush()
    return row


def token() -> str | None:
    row = database.db_session.query(DiskExchangeSettings).first()
    return crypto.decrypt(row.token_encrypted) if row and row.token_encrypted else None


def status() -> dict:
    """Для страницы настроек: есть ли токен и итог последнего опроса."""
    row = database.db_session.query(DiskExchangeSettings).first()
    return {"on": bool(row and row.token_encrypted), "row": row, "folder": f"{ROOT}/{folder()}"}


def folder() -> str:
    from .max_router import coop_code
    return coop_code() or MAIN_FOLDER


def in_dir() -> str:
    return f"{ROOT}/{folder()}/in"


def out_path(user_id: int) -> str:
    return f"{ROOT}/{folder()}/out/{user_id}/{REPLY_NAME}"


def phone_config(user: User) -> dict | None:
    """Для слепка: токен и пути этого пользователя (или None — не настроено)."""
    value = token()
    if not value:
        return None
    return {"token": value, "in": in_dir(), "out": out_path(user.id), "prefix": f"{user.id}__"}


# ---------------------------------------------------------------------------
# REST API Диска
# ---------------------------------------------------------------------------

class Disk:
    def __init__(self, oauth: str):
        self.http = requests.Session()
        self.http.headers["Authorization"] = f"OAuth {oauth}"
        self.made: set[str] = set()

    def _api(self, method: str, endpoint: str, ok=(200, 201, 202, 204), **params) -> requests.Response:
        try:
            resp = self.http.request(method, API + endpoint, params=params, timeout=TIMEOUT)
        except requests.RequestException as exc:
            raise DiskError(f"Диск недоступен: {exc.__class__.__name__}")
        if resp.status_code not in ok:
            try:
                detail = resp.json().get("message") or resp.json().get("error")
            except ValueError:
                detail = resp.text[:200]
            if resp.status_code == 401:
                detail = "токен не подходит (отозван или истёк) — получите новый"
            raise DiskError(f"Диск ответил {resp.status_code}: {detail}")
        return resp

    def mkdirs(self, path: str) -> None:
        """Создать папку со всеми родителями (есть — не ошибка)."""
        prefix, _sep, rest = path.partition(":/")
        current = prefix + ":"
        for part in rest.split("/"):
            current += "/" + part
            if current in self.made:
                continue
            self._api("PUT", "/resources", ok=(201, 409), path=current)
            self.made.add(current)

    def listing(self, path: str) -> list[dict]:
        resp = self._api("GET", "/resources", ok=(200, 404), path=path, limit=200, sort="created",
                         fields="_embedded.items.name,_embedded.items.size,_embedded.items.type")
        if resp.status_code == 404:
            self.mkdirs(path)
            return []
        items = (resp.json().get("_embedded") or {}).get("items") or []
        return [i for i in items if i.get("type") == "file"]

    def download(self, path: str, limit: int) -> bytes | None:
        href = self._api("GET", "/resources/download", path=path).json()["href"]
        try:
            with requests.get(href, timeout=TIMEOUT, stream=True) as resp:  # ссылка — без токена
                resp.raise_for_status()
                data = bytearray()
                for chunk in resp.iter_content(64 * 1024):
                    data += chunk
                    if len(data) > limit:
                        return None
                return bytes(data)
        except requests.RequestException as exc:
            raise DiskError(f"Файл не скачался: {exc.__class__.__name__}")

    def upload(self, path: str, data: bytes) -> None:
        self.mkdirs(path.rsplit("/", 1)[0])
        href = self._api("GET", "/resources/upload", path=path, overwrite="true").json()["href"]
        try:
            resp = requests.put(href, data=data, timeout=TIMEOUT)  # ссылка — без токена (с ним uploader отвечает 503)
        except requests.RequestException as exc:
            raise DiskError(f"Ответ не загрузился: {exc.__class__.__name__}")
        if resp.status_code not in (201, 202):
            raise DiskError(f"Ответ не загрузился: {resp.status_code}")

    def delete(self, path: str) -> None:
        self._api("DELETE", "/resources", ok=(202, 204, 404), path=path, permanently="true")


# ---------------------------------------------------------------------------
# Опрос (cron)
# ---------------------------------------------------------------------------

def _answer(disk: Disk, user: User, data: bytes) -> tuple[int, str | None]:
    """Принять файл от user и положить ответ. -> (записей, ошибка файла)."""
    from .max_commands import _as_user
    from .offline_transfer import TransferError, receive, reply, seal, _key_bytes

    with _as_user(user):
        try:
            results, answer = receive(data, source="disk")
            problem = None
        except TransferError as exc:
            database.db_session.rollback()
            results, problem = [], str(exc)
            answer = seal(reply(error=problem), _key_bytes(user))
        database.db_session.commit()
    disk.upload(out_path(user.id), answer)
    return len(results), problem


def poll() -> int:
    """Забрать файлы своего кооператива с Диска. -> сколько файлов принято."""
    from .max_commands import _is_board
    from .offline_transfer import MAX_FILE_BYTES

    oauth = token()
    if not oauth:
        return 0
    disk = Disk(oauth)
    row = settings()
    done = 0
    try:
        for item in disk.listing(in_dir())[:MAX_FILES_PER_RUN]:
            name = item.get("name") or ""
            path = f"{in_dir()}/{name}"
            match = NAME_RE.match(name)
            user = database.db_session.get(User, int(match.group(1))) if match else None
            if user is None or not _is_board(user) or (item.get("size") or 0) > MAX_FILE_BYTES:
                current_app.logger.warning("Диск: чужой или лишний файл %s — удалён", name)
                disk.delete(path)
                continue
            data = disk.download(path, MAX_FILE_BYTES)
            if data is None:
                disk.delete(path)
                continue
            count, problem = _answer(disk, user, data)
            if problem:
                current_app.logger.warning("Диск: файл %s от %s не принят: %s", name, user.username, problem)
            disk.delete(path)  # после ответа: не дошёл ответ — файл примем ещё раз
            done += 1
            row = settings()
            row.last_file_at = dt.datetime.now()
            row.files_received = (row.files_received or 0) + 1
            database.db_session.commit()
        row = settings()
        row.last_error = None
    except DiskError as exc:
        database.db_session.rollback()
        row = settings()
        row.last_error = str(exc)
    row.last_polled_at = dt.datetime.now()
    database.db_session.commit()
    return done


# ---------------------------------------------------------------------------
# Настройка (админ, страница логов проверки связи)
# ---------------------------------------------------------------------------

@bp.route("/token", methods=["POST"])
@login_required
def save_token():
    if not is_admin():
        abort(403)
    row = settings()
    value = (request.form.get("token") or "").strip()
    if request.form.get("action") == "remove":
        row.token_encrypted = None
        audit.record("disk_exchange.token_removed", "Обмен через Яндекс Диск выключен (токен удалён)")
        database.db_session.commit()
        flash(_("Токен удалён — телефоны перестанут обмениваться через Диск после обновления данных."), "success")
        return redirect(url_for("yadisk_probe.logs"))
    if not value:
        flash(_("Вставьте токен."), "danger")
        return redirect(url_for("yadisk_probe.logs"))
    try:
        Disk(value).mkdirs(in_dir())  # заодно проверка: app_folder-токену GET / не положен
    except DiskError as exc:
        flash(_("Токен не сохранён: {error}", error=str(exc)), "danger")
        return redirect(url_for("yadisk_probe.logs"))
    row.token_encrypted = crypto.encrypt(value)
    row.last_error = None
    audit.record("disk_exchange.token_saved", "Токен обмена через Яндекс Диск сохранён")
    database.db_session.commit()
    flash(_("Токен сохранён, папка на Диске создана. Телефоны получат его со следующим обновлением данных."), "success")
    return redirect(url_for("yadisk_probe.logs"))
