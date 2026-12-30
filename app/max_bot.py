"""
Бот мессенджера MAX — дублирование новостей сайта в канал/группу
(app/news.py, очередь app/messenger_outbox.py) и уведомления людям
(app/notifications.py).

Привязка аккаунта — как у Telegram: в профиле «Привязать MAX» даёт
одноразовый диплинк https://max.ru/<бот>?start=<токен> (cabinet.max_link_start),
человек открывает его и нажимает «Начать» — бот получает апдейт bot_started
с payload=<токен>, poll_updates находит Person по токену и запоминает
user.user_id: по нему (POST /messages?user_id=…) бот пишет в личный диалог.

Bot API (dev.max.ru/docs-api, ноябрь 2026):
  - адрес https://platform-api2.max.ru, токен — заголовком Authorization
    (без «Bearer»); сертификат сервера выдан НУЦ Минцифры — корня нет в
    certifi, см. Config.MAX_API_CA_BUNDLE и _verify();
  - POST /messages?chat_id=… — {"text", "format": "html", "attachments",
    "notify"}; текст до 4000 символов, до 12 картинок в одном сообщении,
    файл — только отдельным сообщением (с картинками не сочетается);
  - вложение: POST /uploads?type=image|file -> {"url"}, файл туда полем
    multipart "data" -> токен; сразу после загрузки MAX его ещё
    обрабатывает (ошибка attachment.not.ready) — повторяем с паузой;
  - не больше 2 сообщений в секунду в один чат;
  - список чатов бота (GET /chats) API больше не отдаёт: ID канала
    узнаём из апдейта bot_added (GET /updates, scripts/poll_messengers.py ->
    poll_updates) и показываем на странице настроек (app/max_settings.py).
Бот должен быть администратором канала/группы.
"""
import contextlib
import datetime as dt
import hashlib
import json
import mimetypes
import os
import tempfile
import time

import certifi
import requests
from flask import current_app, has_app_context
from markupsafe import escape

from . import database
from .api_log import mask_secrets_in_text
from .bank_api import crypto
from .messenger_errors import MessengerError, MessengerUncertain, is_connect_stage
from .models import MaxSettings, News, Person
from .chat_files import clean_file_name
from .uploads import download_image, download_pdf

API_BASE = "https://platform-api2.max.ru"
REQUEST_TIMEOUT = 10
UPLOAD_TIMEOUT = 60

TEXT_LIMIT = 4000
# С запасом: как MAX считает длину HTML-текста, не документировано. Длиннее —
# обрезаем по абзацу, полная версия по ссылке.
NEWS_TEXT_LIMIT = 3500
NEWS_EXCERPT_LENGTH = 1500
IMAGES_PER_MESSAGE = 12
PHOTO_MAX_BYTES = 50 * 1024 * 1024
DOCUMENT_MAX_BYTES = 4 * 1024 * 1024 * 1024
# Паузы (секунды) перед повтором отправки, пока MAX обрабатывает только что
# загруженный файл (attachment.not.ready).
NOT_READY_DELAYS = (1, 2, 4, 8)
# Между сообщениями одной новости — лимит 2 сообщения в секунду на чат.
SEND_PAUSE = 0.6
_sleep = time.sleep  # подменяется в тестах


class MaxError(MessengerError):
    """Ошибка MAX (см. MessengerError). code — код ошибки из ответа API
    ("attachment.not.ready", "verify.token", …), если он был."""

    def __init__(self, message: str, status_code: int | None = None, transport: bool = False,
                 code: str | None = None):
        super().__init__(message, status_code=status_code, transport=transport)
        self.code = code


class MaxUncertain(MaxError, MessengerUncertain):
    """Запрос ушёл, но ответа нет — MAX мог его принять."""


def get_settings() -> MaxSettings | None:
    return database.db_session.query(MaxSettings).first()


def is_configured(settings: MaxSettings | None) -> bool:
    return bool(settings and settings.bot_token_encrypted)


def news_group_enabled(settings: MaxSettings | None) -> bool:
    return bool(is_configured(settings) and settings.news_chat_id)


def _token(settings: MaxSettings) -> str:
    token = crypto.decrypt(settings.bot_token_encrypted) if settings.bot_token_encrypted else None
    if not token:
        raise MaxError("Токен бота MAX не задан", status_code=0)
    return token


_bundle_cache: dict[str, str] = {}


def _verify():
    """Набор корней для проверки TLS: certifi + корень Минцифры
    (Config.MAX_API_CA_BUNDLE). requests принимает один файл, поэтому
    склеиваем их во временный файл. Имя — по хешу содержимого: cron
    (poll_messengers раз в минуту) запускает новый процесс, и каждый
    находит готовый файл, а не плодит свой в /tmp. Файла корня нет —
    certifi (тогда platform-api2.max.ru не откроется: SSLError в журнале
    очереди)."""
    path = current_app.config.get("MAX_API_CA_BUNDLE") if has_app_context() else None
    if not path or not os.path.isfile(path):
        return True
    if path not in _bundle_cache or not os.path.isfile(_bundle_cache[path]):
        with open(certifi.where(), "rb") as base, open(path, "rb") as extra:
            data = base.read() + b"\n" + extra.read()
        digest = hashlib.sha256(data).hexdigest()[:16]
        combined = os.path.join(tempfile.gettempdir(), f"max-ca-{os.getuid()}-{digest}.pem")
        if not (os.path.isfile(combined) and os.path.getsize(combined) == len(data)):
            # Пишем рядом и переименовываем: недописанный файл (нет места)
            # не должен оказаться под итоговым именем.
            fd, tmp = tempfile.mkstemp(prefix="max-ca-", suffix=".part")
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(data)
                os.replace(tmp, combined)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
                raise
        _bundle_cache[path] = combined
    return _bundle_cache[path]


def _request_error(exc: requests.RequestException, idempotent: bool) -> MaxError:
    message = f"MAX: {mask_secrets_in_text(str(exc))}"
    if is_connect_stage(exc) or idempotent:
        return MaxError(message, transport=True)
    return MaxUncertain(message, transport=True)


def _status_error(resp) -> MaxError:
    code = None
    detail = resp.text[:200]
    try:
        data = resp.json()
        code = data.get("code")
        detail = f"{code}: {data.get('message', '')}" if code else detail
    except ValueError:
        pass
    return MaxError(f"MAX: HTTP {resp.status_code}: {detail}", status_code=resp.status_code, code=code)


def _request(settings: MaxSettings, method: str, path: str, *, idempotent: bool,
             params: dict | None = None, payload: dict | None = None) -> dict:
    try:
        resp = requests.request(
            method, API_BASE + path, params=params, json=payload,
            headers={"Authorization": _token(settings)},
            timeout=REQUEST_TIMEOUT, verify=_verify(),
        )
    except requests.RequestException as exc:
        raise _request_error(exc, idempotent) from exc
    if resp.status_code != 200:
        raise _status_error(resp)
    try:
        return resp.json()
    except ValueError:
        return {}


def get_me(settings: MaxSettings) -> dict:
    """Страница настроек — «Проверить подключение»."""
    return _request(settings, "GET", "/me", idempotent=True)


def get_chat(settings: MaxSettings, chat_id: int | str) -> dict:
    return _request(settings, "GET", f"/chats/{chat_id}", idempotent=True)


def get_membership(settings: MaxSettings, chat_id: int | str) -> dict:
    """Членство бота в чате/канале: is_admin, permissions (только у админа)."""
    return _request(settings, "GET", f"/chats/{chat_id}/members/me", idempotent=True)


# Без этих прав бот не может публиковать в канал/группу (POST /messages
# отвечает 403 chat.denied); write выдаётся только вместе с read_all_messages.
POST_PERMISSIONS = ("read_all_messages", "write")


def check_news_chat(settings: MaxSettings) -> list[str]:
    """Проверка канала новостей для «Проверить подключение»: -> список
    проблем на русском (пустой — всё в порядке)."""
    chat_id = settings.news_chat_id
    try:
        chat = get_chat(settings, chat_id)
    except MaxError as exc:
        return [f"канал {chat_id} недоступен боту: {exc}"]
    problems = []
    if chat.get("status") not in (None, "active"):
        problems.append(f"бот не состоит в канале (статус {chat.get('status')})")
    try:
        member = get_membership(settings, chat_id)
    except MaxError as exc:
        return problems + [f"не удалось узнать права бота: {exc}"]
    if not member.get("is_admin"):
        problems.append("бот не администратор канала")
    else:
        missing = [p for p in POST_PERMISSIONS if p not in (member.get("permissions") or [])]
        if missing:
            problems.append("у бота нет прав: " + ", ".join(missing))
    return problems


def upload(settings: MaxSettings, kind: str, filename: str, path: str) -> str:
    """Загружает файл (kind — "image" или "file") -> токен вложения.
    Повторная загрузка безвредна, поэтому любой сетевой сбой — повторяемый."""
    info = _request(settings, "POST", "/uploads", idempotent=True, params={"type": kind})
    url = info.get("url")
    if not url:
        raise MaxError(f"MAX: не выдан адрес загрузки ({info})")
    try:
        with open(path, "rb") as fh:
            # Без Content-Type у части сервер загрузки MAX отвечает 403.
            mime = mimetypes.guess_type(filename)[0] or "application/octet-stream"
            resp = requests.post(url, files={"data": (filename, fh, mime)},
                                 headers={"Authorization": _token(settings)},
                                 timeout=UPLOAD_TIMEOUT, verify=_verify())
    except requests.RequestException as exc:
        raise _request_error(exc, idempotent=True) from exc
    except OSError as exc:
        raise MaxError(f"Файл вложения недоступен: {exc}", status_code=0) from exc
    if resp.status_code != 200:
        raise _status_error(resp)
    try:
        data = resp.json()
    except ValueError:
        data = {}
    token = data.get("token") or info.get("token")
    if not token and isinstance(data.get("photos"), dict):
        # картинка: {"photos": {"<id>": {"token": "…"}}}
        token = next((p.get("token") for p in data["photos"].values() if isinstance(p, dict)), None)
    if not token:
        raise MaxError(f"MAX: не получен токен загруженного файла {filename}")
    return token


def send_message(settings: MaxSettings, chat_id: int | str | None, text: str | None,
                 attachments: list | None = None, html: bool = False, notify: bool = True,
                 disable_link_preview: bool = False, user_id: int | str | None = None,
                 reply_to: str | None = None) -> dict:
    """POST /messages. Пока MAX обрабатывает загруженные вложения
    (attachment.not.ready), ждём и повторяем — сообщение при этом ещё не
    создано, повтор не задвоит. Не дождались — повторяемая ошибка, очередь
    попробует позже (файл загрузится заново)."""
    body: dict = {"notify": notify}
    if text:
        body["text"] = text
    if html:
        body["format"] = "html"
    if attachments:
        body["attachments"] = attachments
    if reply_to is not None:
        body["link"] = {"type": "reply", "mid": reply_to}
    params = {"user_id": user_id} if user_id is not None else {"chat_id": chat_id}
    if disable_link_preview:
        params["disable_link_preview"] = "true"
    for delay in (*NOT_READY_DELAYS, None):
        try:
            return _request(settings, "POST", "/messages", idempotent=False, params=params, payload=body)
        except MaxError as exc:
            if exc.code != "attachment.not.ready":
                raise
            if delay is None:
                raise MaxError("MAX ещё обрабатывает вложения — повторим позже", code=exc.code) from exc
            _sleep(delay)


def send_notification(settings: MaxSettings, user_id: int | str, text: str) -> None:
    """Уведомление человеку в личный диалог (очередь, kind="message")."""
    send_message(settings, None, text, user_id=user_id)


def send_group_message(settings: MaxSettings, chat_id: int | str, text: str,
                       reply_to: str | None = None, quote: str | None = None,
                       photo: str | None = None, document: tuple[str, str] | None = None) -> str | None:
    """Сообщение в группу (мост чата правления, очередь kind="group");
    reply_to — mid сообщения, на которое это ответ; photo — путь к картинке,
    document — (имя, путь) файла.
    -> mid отправленного сообщения (для удаления/закрепа/правки потом)."""
    if quote:  # нативной частичной цитаты в Bot API MAX нет — блоком в тексте
        text = f"<blockquote>{escape(quote)}</blockquote>{text}"
    attachments = None
    if photo is not None:
        attachments = [{"type": "image",
                        "payload": {"token": upload(settings, "image", os.path.basename(photo), photo)}}]
    elif document is not None:
        attachments = [{"type": "file", "payload": {"token": upload(settings, "file", *document)}}]
    result = send_message(settings, chat_id, text, attachments=attachments, html=True, reply_to=reply_to) or {}
    return ((result.get("message") or {}).get("body") or {}).get("mid")


def edit_group_message(settings: MaxSettings, chat_id, external_id: str, text: str, caption: bool = False) -> None:
    """Правка копии (очередь kind="group_edit"): PUT /messages. caption (текст
    у фото) для MAX не важен: без attachments картинка остаётся как была."""
    _request(settings, "PUT", "/messages", idempotent=True, params={"message_id": external_id},
             payload={"text": text, "format": "html"})


def edit_news(settings: MaxSettings, chat_id, external_id: str, item: News, url: str) -> None:
    """Правка новости на сайте -> новый текст поста (очередь kind="news_edit").
    attachments не передаём — картинки поста остаются как были."""
    _request(settings, "PUT", "/messages", idempotent=True, params={"message_id": external_id},
             payload={"text": news_text(item.title, item.body, url), "format": "html"})


def delete_group_message(settings: MaxSettings, chat_id, external_id: str) -> None:
    _request(settings, "DELETE", "/messages", idempotent=True, params={"message_id": external_id})


def pin_group_message(settings: MaxSettings, chat_id, external_id: str) -> None:
    _request(settings, "PUT", f"/chats/{chat_id}/pin", idempotent=True,
             payload={"message_id": external_id, "notify": False})


def unpin_group_message(settings: MaxSettings, chat_id, external_id: str) -> None:
    """В MAX закреп в чате один — снимается без указания сообщения."""
    _request(settings, "DELETE", f"/chats/{chat_id}/pin", idempotent=True)


def link_url(settings: MaxSettings | None, token: str) -> str | None:
    """Диплинк привязки; имени бота ещё нет (не проверяли подключение) — None."""
    if not settings or not settings.bot_username:
        return None
    from . import max_router
    return f"https://max.ru/{settings.bot_username}?start={max_router.link_payload(token)}"


def _link_account(settings: MaxSettings, update: dict) -> bool:
    """bot_started с токеном привязки -> Person.max_user_id. Неизвестный
    токен молча игнорируем (как у Telegram — не помогать перебору)."""
    token = (update.get("payload") or "").strip()
    user_id = (update.get("user") or {}).get("user_id")
    if not token or user_id is None:
        return False
    person = database.db_session.query(Person).filter_by(max_link_token=token).first()
    if person is None:
        return False
    person.max_user_id = user_id
    person.max_link_token = None
    # Как у Telegram: имя пользователя MAX — в пустое поле контактов карточки.
    username = (update.get("user") or {}).get("username")
    if username and not person.max_messenger:
        person.max_messenger = f"@{username}"
    # autoflush выключен (app/database.py): без flush следующее сообщение
    # того же человека в той же пачке апдейтов (команда боту сразу после
    # «Начать») не нашло бы привязку.
    database.db_session.flush()
    try:
        send_notification(settings, user_id, "Готово! Теперь вы будете получать здесь уведомления с сайта "
                                             "кооператива (если включите их в настройках профиля).")
    except MaxError:
        pass  # привязка уже сохранена, приветствие — best-effort
    return True


# ---------------------------------------------------------------------------
# Чаты бота (апдейты bot_added / bot_removed)
# ---------------------------------------------------------------------------

def known_chats(settings: MaxSettings | None) -> list[dict]:
    if not settings or not settings.known_chats:
        return []
    try:
        chats = json.loads(settings.known_chats)
    except ValueError:
        return []
    return chats if isinstance(chats, list) else []


def _remember_chat(settings: MaxSettings, chat_id, is_channel: bool) -> None:
    chats = [c for c in known_chats(settings) if str(c.get("chat_id")) != str(chat_id)]
    title = None
    try:
        title = get_chat(settings, chat_id).get("title")
    except MaxError:
        pass  # название — для удобства выбора, без него тоже можно
    chats.append({"chat_id": chat_id, "is_channel": bool(is_channel), "title": title,
                  "added_at": dt.datetime.utcnow().isoformat(timespec="seconds")})
    settings.known_chats = json.dumps(chats, ensure_ascii=False)


def _forget_chat(settings: MaxSettings, chat_id) -> None:
    chats = [c for c in known_chats(settings) if str(c.get("chat_id")) != str(chat_id)]
    settings.known_chats = json.dumps(chats, ensure_ascii=False)


def _ingest_board_chat(message: dict, edited: bool = False) -> None:
    """Сообщение из группы правления (MaxSettings.board_chat_id) -> чат
    правления на сайте (app/board_chat.py: ingest_external; edited — правка,
    ingest_external_edit). Свои сообщения бота (и других ботов) и команды
    пропускаем."""
    from . import board_chat, chat_markup
    recipient = message.get("recipient") or {}
    if not board_chat.is_board_chat(board_chat.SOURCE_MAX, recipient.get("chat_id")):
        return
    sender = message.get("sender") or {}
    if sender.get("is_bot"):
        return
    body = message.get("body") or {}
    # Форматирование (body.markup) — в разметку чата (app/chat_markup.py).
    text = chat_markup.from_max(body.get("text") or "", body.get("markup")).strip()
    if text.startswith("/"):
        return
    attachments = body.get("attachments") or []
    mark, fetch_image, file_name = "", None, None
    if attachments and all(a.get("type") == "sticker" for a in attachments):
        text = f"[стикер] {text}".strip()
    elif attachments:
        mark = "[вложение в MAX]"
        image_url = next((a["payload"]["url"] for a in attachments
                          if a.get("type") == "image" and (a.get("payload") or {}).get("url")), None)
        pdf = None if image_url else next(
            (a for a in attachments if a.get("type") == "file" and (a.get("payload") or {}).get("url")
             and str(a.get("filename") or "").lower().endswith(".pdf")), None)
        if image_url or pdf:
            # У сообщения на сайте одно вложение — об остальных только пометка.
            if len(attachments) > 1:
                text = f"{text}\n[ещё вложений в MAX: {len(attachments) - 1}]".strip()

            if pdf:
                file_name = clean_file_name(pdf["filename"])

            def fetch_image():
                folder = current_app.config["UPLOAD_FOLDER"]
                return download_pdf(pdf["payload"]["url"], folder) if pdf else download_image(image_url, folder)
    if not text and not mark:
        return
    name = sender.get("name") or " ".join(
        p for p in (sender.get("first_name"), sender.get("last_name")) if p) or sender.get("username")
    if edited:
        board_chat.ingest_external_edit(board_chat.SOURCE_MAX, body.get("mid"), text, mark=mark)
        return
    reply_to = None
    link = message.get("link") or {}
    if link.get("type") == "reply":
        mid = (link.get("message") or {}).get("mid")
        if mid:
            reply_to = board_chat.find_external(board_chat.SOURCE_MAX, original_id=mid, copy_id=mid)
    board_chat.ingest_external(board_chat.SOURCE_MAX, body.get("mid"), sender.get("user_id"), name, text,
                               reply_to=reply_to, mark=mark, fetch_image=fetch_image, file_name=file_name)


def poll_updates() -> tuple[int, int]:
    """GET /updates (без ожидания — cron раз в минуту): привязывает аккаунты
    (bot_started с токеном), запоминает чаты и каналы, куда бота добавили
    (bot_added) или где он увидел сообщение, и забывает те, откуда убрали.
    -> (число апдейтов, привязано аккаунтов). Бот не настроен — (0, 0).

    Один бот на несколько кооперативов сервера (app/max_router.py): опрашивает
    только основной кооператив и пересылает остальным их апдейты; у них
    (MAX_RECEIVE=forwarded) опроса нет — апдейты приходят в handle_updates."""
    from . import max_router

    if max_router.receives_forwarded():
        return 0, 0
    settings = get_settings()
    if not is_configured(settings):
        return 0, 0
    params = {"timeout": 0, "limit": 100}
    if settings.last_marker is not None:
        params["marker"] = settings.last_marker
    try:
        data = _request(settings, "GET", "/updates", idempotent=True, params=params)
    except MaxError as exc:
        settings.last_error = str(exc)
        database.db_session.commit()
        raise
    updates = data.get("updates") or []
    local = max_router.dispatch(updates, settings)
    linked = len(handle_updates(settings, local))
    if data.get("marker") is not None:
        settings.last_marker = data["marker"]
    settings.last_error = None
    settings.last_polled_at = dt.datetime.utcnow()
    database.db_session.commit()
    return len(updates), linked


def handle_updates(settings: MaxSettings, updates: list[dict]) -> list:
    """Разобрать апдейты этого кооператива (свои из опроса или пересланные
    основным кооперативом). -> user_id привязанных аккаунтов. Не коммитит."""
    from . import max_router

    seen = {str(c.get("chat_id")) for c in known_chats(settings)}
    linked = []
    for update in updates:
        kind = update.get("update_type")
        if kind == "bot_started":
            update = dict(update, payload=max_router.strip_payload(update.get("payload")))
            if _link_account(settings, update):
                linked.append((update.get("user") or {}).get("user_id"))
        elif kind == "bot_added" and update.get("chat_id") is not None:
            _remember_chat(settings, update["chat_id"], update.get("is_channel", False))
            seen.add(str(update["chat_id"]))
        elif kind == "bot_removed" and update.get("chat_id") is not None:
            _forget_chat(settings, update["chat_id"])
            seen.discard(str(update["chat_id"]))
        elif kind == "message_created":
            recipient = (update.get("message") or {}).get("recipient") or {}
            chat_id, chat_type = recipient.get("chat_id"), recipient.get("chat_type")
            if chat_id is not None and chat_type in ("chat", "channel") and str(chat_id) not in seen:
                _remember_chat(settings, chat_id, chat_type == "channel")
                seen.add(str(chat_id))
            if chat_type == "chat":
                _ingest_board_chat(update["message"])
            elif chat_type == "dialog":
                from . import max_commands
                max_commands.handle_message(settings, update)
        elif kind == "message_callback":
            from . import max_commands
            max_commands.handle_callback(settings, update)
        elif kind == "message_edited" and update.get("message"):
            _ingest_board_chat(update["message"], edited=True)
    return linked


# ---------------------------------------------------------------------------
# Новости
# ---------------------------------------------------------------------------

def news_text(title: str, body: str, url: str) -> str:
    from .news_format import max_html, excerpt
    from .telegram_bot import _truncate_blocks, _visible_length

    rendered = max_html(body, base_url=url)
    if _visible_length(rendered) > NEWS_TEXT_LIMIT:
        rendered = _truncate_blocks(rendered, NEWS_TEXT_LIMIT) or str(escape(excerpt(body, NEWS_EXCERPT_LENGTH)[0]))
    return f"<b>{escape(title)}</b>\n\n{rendered}\n\n<a href=\"{escape(url)}\">Читать на сайте</a>"


def split_attachments(item: News, upload_folder: str):
    """-> (картинки, файлы, пропущенные). Картинки до 50 МБ идут в сообщение
    с текстом, остальное — файлами."""
    photos, documents, skipped = [], [], []
    for att in item.attachments:
        path = os.path.join(upload_folder, att.stored_filename)
        try:
            size = os.path.getsize(path)
        except OSError:
            skipped.append(att.original_filename)
            continue
        if att.is_image and size <= PHOTO_MAX_BYTES:
            photos.append((att, path))
        elif size <= DOCUMENT_MAX_BYTES:
            documents.append((att, path))
        else:
            skipped.append(att.original_filename)
    return photos, documents, skipped


def news_steps(settings: MaxSettings, item: News, url: str, upload_folder: str,
               album_first: bool = False, silent: bool = False) -> tuple[list, list[str]]:
    """Отправка новости в MaxSettings.news_chat_id по шагам (одно сообщение —
    один шаг, см. app/messenger_outbox.py): текст вместе с первыми 12
    картинками, остальные картинки — следующими сообщениями по 12, каждый
    файл — отдельным сообщением (MAX не сочетает файл с картинками).
    album_first не нужен: текст всегда в одном сообщении с картинками.
    silent — notify=false (в канале MAX, по документации, уведомляет всегда).
    -> (шаги, пропущенные файлы)."""
    chat_id = settings.news_chat_id
    text = news_text(item.title, item.body, url)
    photos, documents, skipped = split_attachments(item, upload_folder)
    chunks = [photos[i:i + IMAGES_PER_MESSAGE] for i in range(0, len(photos), IMAGES_PER_MESSAGE)] or [[]]

    def send(chunk, with_text: bool, pause: bool):
        if pause:
            _sleep(SEND_PAUSE)
        attachments = [{"type": "image", "payload": {"token": upload(settings, "image", att.original_filename, path)}}
                       for att, path in chunk]
        result = send_message(settings, chat_id, text if with_text else None, attachments=attachments,
                              html=with_text, notify=not silent, disable_link_preview=with_text) or {}
        # mid сообщения с текстом — по нему правка новости (edit_news)
        return ((result.get("message") or {}).get("body") or {}).get("mid") if with_text else None

    steps = [lambda n=n, chunk=chunk: send(chunk, with_text=(n == 0), pause=(n > 0))
             for n, chunk in enumerate(chunks)]

    def send_document(att, path):
        _sleep(SEND_PAUSE)
        token = upload(settings, "file", att.original_filename, path)
        send_message(settings, chat_id, None, attachments=[{"type": "file", "payload": {"token": token}}],
                     notify=not silent)

    for att, path in documents:
        steps.append(lambda att=att, path=path: send_document(att, path))
    return steps, skipped
