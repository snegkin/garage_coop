"""
Очередь исходящих сообщений в мессенджеры (модель MessengerOutbox):
Telegram (app/telegram_bot.py) — новости и уведомления, MAX
(app/max_bot.py) — тоже. channel записи выбирает модуль бота;
у каждого одинаковый набор: get_settings, is_configured, news_steps,
ошибки — app/messenger_errors.py.

Зачем: до api.telegram.org с сервера в РФ ходим через ретранслятор/прокси
(TelegramSettings.api_base_url/proxy_url_encrypted), и любая из этих точек
может на минуту-другую пропасть. Без очереди новость в группу или
уведомление в такой момент просто терялись. Теперь:
  - news.create / notifications._send ставят сообщение в очередь
    (enqueue_news/enqueue_message) и сразу возвращаются — сохранение новости
    не ждёт загрузку фото;
  - scripts/poll_messengers.py (cron раз в минуту) вызывает process():
    отправляет всё, чему подошёл срок, при сбое — повтор с нарастающей
    паузой (RETRY_DELAYS), через MAX_AGE — отказ.

Пост новости можно отправить без звука (silent) и отложенно (scheduled_at —
первая попытка не раньше этого момента; на /telegram/ виден как
«запланировано», там же отменяется).

Новость отправляется по шагам (telegram_bot.news_steps: текст, альбомы,
документы), steps_done — сколько уже ушло: повтор продолжает с места сбоя.

Повтор только там, где он безопасен:
  - запрос не дошёл до сервиса (MessengerError.transport) — повтор, а
    остальные записи этого мессенджера в этот запуск не трогаем (сеть
    явно лежит), другой мессенджер отправляется как обычно;
  - сервис ответил 429/5xx — повтор;
  - сервис ответил 400/403/404 (неверный chat_id, бота убрали из группы,
    ошибка разметки) — сразу отказ: повтор не поможет;
  - запрос ушёл, ответа нет (MessengerUncertain) — статус «неизвестно»,
    решает правление на странице настроек мессенджера: автоматический
    повтор мог бы задвоить пост в группе.
"""
from __future__ import annotations

import datetime as dt
import logging
import os

from . import database
from . import max_bot
from . import telegram_bot
from .messenger_errors import MessengerError, MessengerUncertain
from .models import News, MessengerOutbox, MessengerOutboxStatus

logger = logging.getLogger(__name__)

# Паузы между попытками (минуты): 1, 2, 5, 10, 30, дальше — раз в час.
RETRY_DELAYS = [1, 2, 5, 10, 30, 60]
# Дольше суток не доставили — отказ (уведомление «завтра» уже не нужно,
# новость — правление увидит в списке на /telegram/ и повторит руками).
MAX_AGE = dt.timedelta(hours=24)
# За один запуск cron — не больше стольких записей (запуск раз в минуту,
# остальное — в следующий).
BATCH = 30
PERMANENT_STATUS_CODES = {0, 400, 403, 404}

KIND_MESSAGE = "message"
KIND_NEWS = "news"
# Правка новости на сайте: новый текст во все отправленные посты этой
# новости в мессенджере (external_id поста — у записи kind="news").
KIND_NEWS_EDIT = "news_edit"
# Сообщение в группу (мост чата правления, app/board_chat.py) — не в
# личный диалог: MAX различает user_id и chat_id получателя.
KIND_GROUP = "group"
# Повтор действий чата правления в группе: удалить/закрепить/открепить копию
# сообщения board_message (id копии берётся при отправке — см. _board_target).
KIND_GROUP_DELETE = "group_delete"
KIND_GROUP_PIN = "group_pin"
KIND_GROUP_UNPIN = "group_unpin"
# Правка копии: новый текст — в item.text (см. enqueue_group_edit).
KIND_GROUP_EDIT = "group_edit"
GROUP_ACTIONS = {
    KIND_GROUP_DELETE: "delete_group_message",
    KIND_GROUP_PIN: "pin_group_message",
    KIND_GROUP_UNPIN: "unpin_group_message",
}

CHANNEL_TELEGRAM = "telegram"
CHANNEL_MAX = "max"
BOTS = {CHANNEL_TELEGRAM: telegram_bot, CHANNEL_MAX: max_bot}
LABELS = {CHANNEL_TELEGRAM: "Telegram", CHANNEL_MAX: "MAX"}


def enqueue_message(chat_id: int | str, text: str, channel: str = CHANNEL_TELEGRAM) -> MessengerOutbox:
    """Уведомление человеку: chat_id — Person.telegram_chat_id или (MAX)
    Person.max_user_id. Без commit — вызывающий коммитит вместе со своим
    изменением."""
    item = MessengerOutbox(kind=KIND_MESSAGE, channel=channel, chat_id=str(chat_id), text=text)
    database.db_session.add(item)
    return item


def enqueue_group_message(chat_id: int | str, text: str, channel: str = CHANNEL_TELEGRAM,
                          board_message=None) -> MessengerOutbox:
    """Сообщение в группу/чат (chat_id группы). board_message — сообщение
    чата правления, копией которого оно является (для удаления/закрепа
    потом). Без commit — как enqueue_message."""
    item = MessengerOutbox(kind=KIND_GROUP, channel=channel, chat_id=str(chat_id), text=text,
                           board_message=board_message)
    database.db_session.add(item)
    return item


def enqueue_group_action(kind: str, chat_id: int | str, board_message, channel: str) -> MessengerOutbox:
    """Удалить/закрепить/открепить в группе копию board_message (kind —
    один из GROUP_ACTIONS). text — только для списка «Очередь отправки»."""
    labels = {KIND_GROUP_DELETE: "Удалить", KIND_GROUP_PIN: "Закрепить", KIND_GROUP_UNPIN: "Открепить"}
    item = MessengerOutbox(kind=kind, channel=channel, chat_id=str(chat_id), board_message=board_message,
                           text=f"{labels[kind]}: {(board_message.body or '[фото]')[:60]}")
    database.db_session.add(item)
    return item


def enqueue_group_edit(chat_id: int | str, board_message, channel: str, text: str) -> MessengerOutbox:
    """Новый текст копии board_message в группе. Копия ещё ждёт отправки —
    просто уйдёт с новым текстом, отдельной правки не нужно. Без commit."""
    pending = (
        database.db_session.query(MessengerOutbox)
        .filter_by(kind=KIND_GROUP, channel=channel, board_message_id=board_message.id,
                   status=MessengerOutboxStatus.PENDING)
        .order_by(MessengerOutbox.id.desc())
        .first()
    )
    if pending is not None:
        pending.text = text
        return pending
    item = MessengerOutbox(kind=KIND_GROUP_EDIT, channel=channel, chat_id=str(chat_id),
                           board_message=board_message, text=text)
    database.db_session.add(item)
    return item


def _last_copy(message, channel: str) -> MessengerOutbox | None:
    return (
        database.db_session.query(MessengerOutbox)
        .filter_by(kind=KIND_GROUP, channel=channel, board_message_id=message.id)
        .order_by(MessengerOutbox.id.desc())
        .first()
    )


def _reply_target(message, channel: str) -> str | None:
    """id сообщения в группе channel, на которое ответить: оригинал, если
    оно оттуда, иначе уже отправленная копия. None — ответить не на что."""
    if message.deleted_at is not None:
        return None
    if message.source == channel:
        return message.external_message_id
    copy = _last_copy(message, channel)
    return copy.external_id if copy is not None else None


def _quote(message, fragment: str | None = None) -> str:
    """Цитата вместо ответа, когда сообщения, на которое отвечают, в группе
    нет (написано до моста, не дошло)."""
    from markupsafe import escape
    from .board_chat import author_name, plain_text
    plain = fragment or plain_text(message)
    body = plain if len(plain) <= 60 else plain[:60] + "…"
    return f"↩ {escape(author_name(message))}: «{escape(body)}»\n"  # копия — HTML, см. board_chat.copy_text


def _board_target(item: MessengerOutbox) -> str | None:
    """id копии board_message в группе item.channel, к которой применить
    действие. None — копии нет (сообщение туда не ушло) — делать нечего.
    Копия ещё в очереди: удаление просто отменяет её отправку, закрепу и
    правке — подождать (повторяемая ошибка)."""
    message = item.board_message
    if message is None:
        return None
    if message.source == item.channel:
        return message.external_message_id
    copy = _last_copy(message, item.channel)
    if copy is None:
        return None
    if copy.external_id:
        return copy.external_id
    if copy.status == MessengerOutboxStatus.PENDING:
        if item.kind == KIND_GROUP_DELETE:
            copy.status = MessengerOutboxStatus.CANCELLED
            return None
        raise MessengerError("Сообщение ещё не отправлено в группу — повторим позже", status_code=503)
    return None


def enqueue_news(news: News, url: str, album_first: bool = False, silent: bool = False,
                 send_at: dt.datetime | None = None, channel: str = CHANNEL_TELEGRAM) -> MessengerOutbox:
    """send_at (UTC) — отложенная отправка; None или прошедший момент — с
    ближайшим запуском cron."""
    now = dt.datetime.utcnow()
    scheduled = send_at if send_at and send_at > now else None
    item = MessengerOutbox(
        kind=KIND_NEWS, channel=channel, news=news, url=url, album_first=album_first, silent=silent,
        scheduled_at=scheduled, next_attempt_at=scheduled or now,
    )
    database.db_session.add(item)
    return item


def _news_copies(news: News, channel: str) -> list[MessengerOutbox]:
    return (
        database.db_session.query(MessengerOutbox)
        .filter(MessengerOutbox.kind == KIND_NEWS, MessengerOutbox.channel == channel,
                MessengerOutbox.news_id == news.id,
                MessengerOutbox.status.in_([MessengerOutboxStatus.PENDING, MessengerOutboxStatus.SENT,
                                            MessengerOutboxStatus.UNCERTAIN]))
        .order_by(MessengerOutbox.id)
        .all()
    )


def enqueue_news_edit(news: News) -> list[str]:
    """Новость изменили на сайте — поправить её посты в мессенджерах. Пост
    ещё ждёт отправки целиком — уйдёт уже с новым текстом, правка не
    нужна. Текст берётся при отправке правки, поэтому повторное сохранение
    до неё новой записи не добавляет. Без commit.
    -> мессенджеры, где пост есть, но поправить его нельзя (отправлен до
    того, как сайт стал запоминать id поста)."""
    stale = []
    for channel in BOTS:
        copies = [c for c in _news_copies(news, channel)
                  if c.external_id or c.steps_done or c.status != MessengerOutboxStatus.PENDING]
        if not copies:
            continue
        if not any(c.external_id or c.status == MessengerOutboxStatus.PENDING for c in copies):
            stale.append(LABELS[channel])
            continue
        pending_edit = (
            database.db_session.query(MessengerOutbox)
            .filter_by(kind=KIND_NEWS_EDIT, channel=channel, news_id=news.id,
                       status=MessengerOutboxStatus.PENDING)
            .first()
        )
        if pending_edit is None:
            database.db_session.add(MessengerOutbox(kind=KIND_NEWS_EDIT, channel=channel, news=news,
                                                    text=news.title))
    return stale


def _edit_news(bot, settings, item: MessengerOutbox) -> None:
    """Новый текст во все отправленные посты новости. Пост ещё
    отправляется (текст не ушёл) — подождать: повторяемая ошибка."""
    for copy in _news_copies(item.news, item.channel):
        if copy.external_id:
            bot.edit_news(settings, copy.chat_id or settings.news_chat_id, copy.external_id,
                          item.news, copy.url)
        elif copy.status == MessengerOutboxStatus.PENDING and copy.steps_done:
            raise MessengerError("Новость ещё отправляется в группу — поправим позже", status_code=503)


def _retry_delay(attempts: int) -> dt.timedelta:
    return dt.timedelta(minutes=RETRY_DELAYS[min(attempts, len(RETRY_DELAYS)) - 1])


def _send(bot, settings, item: MessengerOutbox, upload_folder: str) -> None:
    if item.kind == KIND_MESSAGE:
        bot.send_notification(settings, item.chat_id, item.text)
        return
    if item.kind == KIND_GROUP:
        text, reply_to, quote = item.text, None, None
        replied = item.board_message.reply_to if item.board_message is not None else None
        if replied is not None and replied.deleted_at is None:
            reply_to = _reply_target(replied, item.channel)
            if reply_to is None:
                text = _quote(replied, item.board_message.reply_quote) + text
            else:
                quote = item.board_message.reply_quote
        extra = {}
        if item.board_message is not None and item.board_message.image_filename:
            path = os.path.join(upload_folder, item.board_message.image_filename)
            if item.board_message.file_name:
                extra["document"] = (item.board_message.file_name, path)
            else:
                extra["photo"] = path
        item.external_id = bot.send_group_message(settings, item.chat_id, text, reply_to=reply_to, quote=quote, **extra)
        return
    if item.kind == KIND_GROUP_EDIT:
        target = _board_target(item)
        if target is not None:
            extra = {"caption": True} if item.board_message.image_filename else {}
            bot.edit_group_message(settings, item.chat_id, target, item.text, **extra)
        return
    if item.kind in GROUP_ACTIONS:
        target = _board_target(item)
        if target is not None:
            getattr(bot, GROUP_ACTIONS[item.kind])(settings, item.chat_id, target)
        return
    if item.news is None:
        raise MessengerError("Новость удалена с сайта", status_code=0)
    if item.kind == KIND_NEWS_EDIT:
        _edit_news(bot, settings, item)
        return
    if not settings.news_chat_id:
        raise MessengerError("Группа для новостей не задана в настройках", status_code=0)
    item.chat_id = str(settings.news_chat_id)  # куда ушёл пост — для правки, даже если группу потом сменят
    steps, _skipped = bot.news_steps(
        settings, item.news, item.url, upload_folder, item.album_first, item.silent,
    )
    for step in steps[item.steps_done:]:
        external_id = step()
        if external_id:
            item.external_id = str(external_id)
        item.steps_done += 1
        database.db_session.commit()  # шаг ушёл — при сбое следующего не повторять его


def process(upload_folder: str, now: dt.datetime | None = None) -> tuple[int, int]:
    """Отправляет записи, которым подошёл срок. -> (отправлено, не удалось).
    Записи мессенджера, бот которого не настроен, ждут настройки."""
    now = now or dt.datetime.utcnow()
    items = (
        database.db_session.query(MessengerOutbox)
        .filter(MessengerOutbox.status == MessengerOutboxStatus.PENDING, MessengerOutbox.next_attempt_at <= now)
        .order_by(MessengerOutbox.id)
        .limit(BATCH)
        .all()
    )
    settings_by_channel: dict = {}
    down: set[str] = set()  # сервис недоступен — его записи до следующего запуска не трогаем
    sent = failed = 0
    for item in items:
        bot = BOTS.get(item.channel)
        if bot is None or item.channel in down:
            continue
        if item.channel not in settings_by_channel:
            settings_by_channel[item.channel] = bot.get_settings()
        settings = settings_by_channel[item.channel]
        if not bot.is_configured(settings):
            continue
        item.attempts += 1
        try:
            _send(bot, settings, item, upload_folder)
        except MessengerUncertain as exc:
            item.status = MessengerOutboxStatus.UNCERTAIN
            item.last_error = str(exc)
            failed += 1
        except MessengerError as exc:
            item.last_error = str(exc)
            failed += 1
            due_since = max(item.created_at, item.scheduled_at or item.created_at)
            if exc.status_code in PERMANENT_STATUS_CODES or now - due_since > MAX_AGE:
                item.status = MessengerOutboxStatus.FAILED
            else:
                item.next_attempt_at = now + _retry_delay(item.attempts)
            if exc.transport:
                down.add(item.channel)
        else:
            item.status = MessengerOutboxStatus.SENT
            item.sent_at = dt.datetime.utcnow()
            item.last_error = None
            sent += 1
        database.db_session.commit()
    return sent, failed


def problems(channel: str, limit: int = 50) -> list[MessengerOutbox]:
    """Для страниц настроек (/telegram/, /max/): всё, что ещё не доставлено
    или требует решения."""
    return (
        database.db_session.query(MessengerOutbox)
        .filter(MessengerOutbox.channel == channel, MessengerOutbox.status.in_([
            MessengerOutboxStatus.PENDING, MessengerOutboxStatus.UNCERTAIN, MessengerOutboxStatus.FAILED,
        ]))
        .order_by(MessengerOutbox.id.desc())
        .limit(limit)
        .all()
    )


def retry(item: MessengerOutbox) -> None:
    """«Отправить повторно»: для новости — с того шага, на котором
    оборвалось (шаг с неизвестным исходом отправится ещё раз — правление
    так решило)."""
    item.status = MessengerOutboxStatus.PENDING
    item.next_attempt_at = dt.datetime.utcnow()
    item.created_at = dt.datetime.utcnow()  # заново отсчитывать MAX_AGE
    item.scheduled_at = None  # «повторно» — значит сейчас, а не в старое запланированное время


def mark_sent(item: MessengerOutbox) -> None:
    item.status = MessengerOutboxStatus.SENT
    item.sent_at = dt.datetime.utcnow()


def cancel(item: MessengerOutbox) -> None:
    item.status = MessengerOutboxStatus.CANCELLED
