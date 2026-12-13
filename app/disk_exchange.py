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
основного «main»). Подключает админ на странице логов проверки связи
кнопкой «Подключить Диск»: вход в Яндекс под аккаунтом Диска, возврат на
сайт (/offline/disk-exchange/callback), сайт получает токен и ключ
продления; у каждого сайта свой токен (device_id — по кооперативу). Токен
живёт год — cron (poll → renew) продлевает его за RENEW_BEFORE до срока;
не вышло — пункт в колокольчике админа «подключить заново». Без Client
secret в окружении (YANDEX_DISK_CLIENT_SECRET) — токен вставляется
вручную. Телефоны правления получают токен со слепком.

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
import secrets

import requests
from flask import Blueprint, abort, current_app, flash, redirect, request, session, url_for

from . import audit, database
from .auth import login_required
from .bank_api import crypto
from .i18n import translate as _
from .models import DiskExchangeSettings, User
from .permissions import is_admin

bp = Blueprint("disk_exchange", __name__, url_prefix="/offline/disk-exchange")

API = "https://cloud-api.yandex.net/v1/disk"
OAUTH_AUTHORIZE = "https://oauth.yandex.ru/authorize"
OAUTH_TOKEN = "https://oauth.yandex.ru/token"
RENEW_BEFORE = dt.timedelta(days=30)
STATE_KEY = "disk_exchange_oauth_state"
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
    return {"on": bool(row and row.token_encrypted), "row": row, "folder": f"{ROOT}/{folder()}",
            "can_connect": can_connect(), "redirect_uri": redirect_uri(), "attention": needs_attention()}


def needs_attention() -> bool:
    """Обмен был подключён, но токен не продлился или истёк — для колокольчика админа."""
    row = database.db_session.query(DiskExchangeSettings).first()
    if not row or not row.token_encrypted or not enabled():
        return False
    return bool(row.renew_error) or bool(row.expires_at and row.expires_at <= dt.datetime.now())


def folder() -> str:
    from .max_router import coop_code
    return coop_code() or MAIN_FOLDER


def in_dir() -> str:
    return f"{ROOT}/{folder()}/in"


def out_path(user_id: int) -> str:
    return f"{ROOT}/{folder()}/out/{user_id}/{REPLY_NAME}"


def enabled() -> bool:
    """Раздел «Обмен через Яндекс Диск» не отключён (features: offline_disk)."""
    from .features import enabled as feature_on
    return feature_on("offline_disk")


def phone_config(user: User) -> dict | None:
    """Для слепка: токен и пути этого пользователя (или None — не настроено
    или раздел отключён)."""
    if not enabled():
        return None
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

    def upload_file(self, path: str, local_path: str, timeout: int = 3600) -> None:
        """Большой файл (видео из архива регистратора) — потоком с диска, не в памяти."""
        self.mkdirs(path.rsplit("/", 1)[0])
        href = self._api("GET", "/resources/upload", path=path, overwrite="true").json()["href"]
        try:
            with open(local_path, "rb") as f:
                resp = requests.put(href, data=f, timeout=(TIMEOUT[0], timeout))
        except requests.RequestException as exc:
            raise DiskError(f"Файл не загрузился: {exc.__class__.__name__}")
        if resp.status_code not in (201, 202):
            raise DiskError(f"Файл не загрузился: {resp.status_code}")

    def publish(self, path: str) -> str:
        """Публичная ссылка на файл (yadi.sk/…) — скачать без входа в Яндекс.
        Токену «папка приложения» публиковать можно (проверено 13.12.2026)."""
        self._api("PUT", "/resources/publish", path=path)
        url = self._api("GET", "/resources", path=path, fields="public_url").json().get("public_url")
        if not url:
            raise DiskError("Диск не выдал публичную ссылку")
        return url


# ---------------------------------------------------------------------------
# OAuth: подключение кнопкой и продление
# ---------------------------------------------------------------------------

def can_connect() -> bool:
    return bool(current_app.config.get("YANDEX_DISK_CLIENT_SECRET"))


def redirect_uri() -> str:
    """Адрес возврата — его же нужно добавить в Redirect URI приложения Яндекса."""
    return url_for("disk_exchange.callback", _external=True)


def _device() -> dict:
    """Свой токен у каждого сайта: продление одного не трогает другие."""
    from .models import Cooperative
    coop = database.db_session.query(Cooperative).first()
    name = (coop.short_name or coop.full_name) if coop else None
    return {"device_id": f"garage-coop-{folder()}"[:50], "device_name": (name or folder())[:100]}


def _token_request(data: dict) -> dict:
    data = dict(data, client_id=current_app.config["YANDEX_DISK_CLIENT_ID"],
                client_secret=current_app.config["YANDEX_DISK_CLIENT_SECRET"])
    try:
        resp = requests.post(OAUTH_TOKEN, data=data, timeout=TIMEOUT)
        body = resp.json()
    except (requests.RequestException, ValueError) as exc:
        raise DiskError(f"Яндекс не ответил: {exc.__class__.__name__}")
    if resp.status_code >= 400 or not body.get("access_token"):
        raise DiskError("Яндекс отказал: " + str(body.get("error_description") or body.get("error") or resp.status_code))
    return body


def _store(row: DiskExchangeSettings, body: dict) -> None:
    row.token_encrypted = crypto.encrypt(body["access_token"])
    if body.get("refresh_token"):
        row.refresh_encrypted = crypto.encrypt(body["refresh_token"])
    expires_in = body.get("expires_in")
    row.expires_at = dt.datetime.now() + dt.timedelta(seconds=int(expires_in)) if expires_in else None
    row.renew_error = None
    row.last_error = None


def renew(force: bool = False) -> bool:
    """Продлить токен, если до срока меньше RENEW_BEFORE. -> продлён ли."""
    row = database.db_session.query(DiskExchangeSettings).first()
    if not row or not row.refresh_encrypted or not can_connect():
        return False
    if not force and row.expires_at and row.expires_at - dt.datetime.now() > RENEW_BEFORE:
        return False
    # не вышло — пробуем раз в час, а не каждую минуту
    if not force and row.renew_error and dt.datetime.now().minute != 0:
        return False
    try:
        body = _token_request({"grant_type": "refresh_token", "refresh_token": crypto.decrypt(row.refresh_encrypted)})
    except DiskError as exc:
        row.renew_error = str(exc)
        database.db_session.commit()
        current_app.logger.warning("Диск: токен обмена не продлился: %s", exc)
        return False
    _store(row, body)
    audit.record("disk_exchange.token_renewed", "Токен обмена через Яндекс Диск продлён")
    database.db_session.commit()
    return True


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

    if not enabled():
        return 0
    renew()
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
        row.token_encrypted = row.refresh_encrypted = row.expires_at = row.renew_error = None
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
    row.refresh_encrypted, row.expires_at, row.renew_error = None, None, None  # вручную — срок неизвестен
    row.last_error = None
    audit.record("disk_exchange.token_saved", "Токен обмена через Яндекс Диск сохранён")
    database.db_session.commit()
    flash(_("Токен сохранён, папка на Диске создана. Телефоны получат его со следующим обновлением данных."), "success")
    return redirect(url_for("yadisk_probe.logs"))


@bp.route("/connect")
@login_required
def connect():
    """Вход в Яндекс под аккаунтом Диска — вернётся на callback."""
    if not is_admin():
        abort(403)
    if not can_connect():
        flash(_("Нет Client secret приложения Яндекса (yandex_disk_client_secret в vars.yml) — вставьте токен вручную."), "danger")
        return redirect(url_for("yadisk_probe.logs"))
    state = secrets.token_urlsafe(24)
    session[STATE_KEY] = state
    params = {"response_type": "code", "client_id": current_app.config["YANDEX_DISK_CLIENT_ID"],
              "redirect_uri": redirect_uri(), "state": state, "force_confirm": "yes", **_device()}
    return redirect(requests.Request("GET", OAUTH_AUTHORIZE, params=params).prepare().url)


@bp.route("/callback")
@login_required
def callback():
    if not is_admin():
        abort(403)
    expected = session.pop(STATE_KEY, None)
    if not expected or request.args.get("state") != expected:
        flash(_("Подключение Диска не удалось: ответ Яндекса устарел — нажмите «Подключить Диск» ещё раз."), "danger")
        return redirect(url_for("yadisk_probe.logs"))
    if request.args.get("error") or not request.args.get("code"):
        flash(_("Яндекс не дал доступ: {error}", error=request.args.get("error_description") or request.args.get("error") or "—"), "warning")
        return redirect(url_for("yadisk_probe.logs"))
    try:
        body = _token_request({"grant_type": "authorization_code", "code": request.args["code"], **_device()})
        Disk(body["access_token"]).mkdirs(in_dir())
    except DiskError as exc:
        flash(_("Диск не подключён: {error}", error=str(exc)), "danger")
        return redirect(url_for("yadisk_probe.logs"))
    row = settings()
    _store(row, body)
    audit.record("disk_exchange.connected", "Обмен через Яндекс Диск подключён")
    database.db_session.commit()
    flash(_("Диск подключён, токен будет продлеваться сам. Телефоны получат его со следующим обновлением данных."), "success")
    return redirect(url_for("yadisk_probe.logs"))
