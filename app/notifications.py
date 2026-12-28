"""
Уведомления о событиях сайта по подписке пользователя (настройки — см.
app/cabinet.py: notification_settings, шаблон cabinet/profile.html).
Способы доставки — независимые галочки, можно несколько сразу
(User.notify_via_email/notify_via_telegram/notify_via_max/notify_via_webpush), и отдельные подписки на
события (User.notify_charge/notify_payment/notify_news/notify_forum/
notify_vote/notify_meeting/notify_my_requests/notify_documents/notify_board_chat/notify_member_chat).
Правлению, кроме того, — уведомления о действиях на сайте по группам
событий журнала аудита (User.notify_board_events, см. раздел
«Уведомления правлению» ниже).

Четыре реально работающих канала:
  - EMAIL — через уже существующий ящик правления (MailboxSettings/
    app/mail_client.py, тот же, что и у /mailbox/), готовность — заполненный
    Person.email.
  - TELEGRAM — через бота (TelegramSettings/app/telegram_bot.py),
    готовность — Person.telegram_chat_id (привязка через /start, см.
    telegram_bot.py, НЕ то же самое, что свободный текст Person.telegram).
  - MAX — через бота MAX (MaxSettings/app/max_bot.py), готовность —
    Person.max_user_id (привязка по диплинку, см. max_bot.py; не путать со
    свободным текстом Person.max_messenger).
  - WEBPUSH — push-уведомления браузера (WebPushSettings/app/webpush.py),
    готовность — хотя бы одна WebPushSubscription (в отличие от email/
    telegram, подписок может быть несколько — разные браузеры/устройства,
    рассылается во все разом, а не в одну).

Уведомление уходит по КАЖДОМУ отмеченному и готовому каналу; отмеченный,
но не готовый (контакт стёрли, привязку сбросили) просто пропускается.

VK в списке каналов нет (по решению пользователя) — Bot API VK не
позволяет писать первым произвольным пользователям без их явного опт-ина
через сообщество.
"""
import datetime as dt
import json
from urllib.parse import urlsplit

from flask import current_app, has_request_context, request

from . import database
from .auth import ROLE_LEVEL, access_role
from .i18n import translate as _
from .mail_client import MailError, send_message
from .models import (
    BoardChatMessage, FailureNotification, MailboxSettings, MemberChatMessage, NotificationChannel, NotificationGroup, RoleEnum, TelegramSettings, WebPushSettings,
    WebPushSubscription, User,
)
from . import max_bot
from . import telegram_bot
from . import messenger_outbox
from . import webpush

BOARD_CHAT_UNREAD_THRESHOLD = dt.timedelta(minutes=10)


def user_for_person(person_id: int | None) -> User | None:
    """Учётная запись, привязанная к этому человеку — Person не хранит
    обратной ссылки на User (relationship объявлена только от User),
    поэтому ищем по person_id напрямую. None, если у человека нет
    учётной записи для входа (тогда и уведомлять некого)."""
    if person_id is None:
        return None
    return database.db_session.query(User).filter_by(person_id=person_id).first()


def enabled_channels(user: User) -> list[NotificationChannel]:
    """Отмеченные в профиле способы доставки (без проверки готовности)."""
    flags = {
        NotificationChannel.EMAIL: user.notify_via_email,
        NotificationChannel.TELEGRAM: user.notify_via_telegram,
        NotificationChannel.MAX: user.notify_via_max,
        NotificationChannel.WEBPUSH: user.notify_via_webpush,
    }
    return [channel for channel, on in flags.items() if on]


def channel_is_ready(user: User, channel: NotificationChannel) -> bool:
    """Готов ли канал к реальной отправке (используется и при сохранении
    формы настроек — нельзя включить неподтверждённый канал, и здесь же,
    при отправке — контакт/привязка могли быть сброшены позже)."""
    if user is None or user.person is None:
        return False
    if channel == NotificationChannel.EMAIL:
        return bool(user.person.email)
    if channel == NotificationChannel.TELEGRAM:
        return bool(user.person.telegram_chat_id)
    if channel == NotificationChannel.MAX:
        return bool(user.person.max_user_id)
    if channel == NotificationChannel.WEBPUSH:
        return database.db_session.query(WebPushSubscription).filter_by(user_id=user.id).first() is not None
    return False


def path_for(endpoint: str, _anchor: str | None = None, **values) -> str:
    """Путь на сайте для поля url уведомлений (куда ведёт клик по push,
    см. webpush.send) — как url_for, но работает и вне запроса (cron-
    скрипты: разнесение выписки, опрос почты), где url_for без SERVER_NAME
    падает. Путь, а не полный адрес: хост из cron неизвестен, а service
    worker сам достраивает его до адреса своего сайта."""
    path = current_app.url_map.bind("localhost").build(endpoint, values)
    return f"{path}#{_anchor}" if _anchor else path


def _push_url(url: str | None, body_text: str) -> str | None:
    """Куда вести по клику на push. Явный url вызывающего кода — в
    приоритете; иначе — ссылка последней строкой текста, если она там
    есть (так уже устроены уведомления правлению о действиях из журнала,
    о заявлениях, справках, голосованиях, документах). Полный адрес
    сводится к пути — см. path_for."""
    if not url:
        lines = [line.strip() for line in (body_text or "").splitlines() if line.strip()]
        last = lines[-1] if lines else ""
        if last.startswith(("http://", "https://")) and " " not in last:
            url = last
    if not url:
        return None
    parts = urlsplit(url)
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    if parts.fragment:
        path += "#" + parts.fragment
    return path


def back_path(path: str | None) -> str | None:
    """Куда ведёт «Назад» со страницы, открытой по клику на push:
    раздел, к которому она относится (письмо → входящие, карточка
    человека → «Люди», журнал → страница раздела, чей это журнал), а не
    то, что было в истории вкладки до уведомления (см. pushBack в
    base.html). Ближайший вышестоящий адрес, который сам — страница без
    параметров; для журналов (/logs/<раздел>/…) — страница раздела из
    system_logs.SECTIONS. None — сама главная, назад некуда."""
    from werkzeug.exceptions import HTTPException
    from werkzeug.routing import RequestRedirect
    from .system_logs import SECTIONS

    parts = urlsplit(path or "/")
    segments = [seg for seg in parts.path.split("/") if seg]
    if not segments:
        return None
    if segments[0] == "logs" and len(segments) >= 2 and segments[1] in SECTIONS:
        sec = SECTIONS[segments[1]]
        if sec["back"]:
            return path_for(sec["back"])
        return path_for("system_logs.index", section=segments[1]) if len(segments) > 2 else "/"
    adapter = current_app.url_map.bind("localhost")
    for depth in range(len(segments) - 1, 0, -1):
        candidate = "/" + "/".join(segments[:depth])
        for attempt in (candidate, candidate + "/"):
            try:
                endpoint, args = adapter.match(attempt, method="GET")
            except RequestRedirect as redirect:
                attempt = urlsplit(redirect.new_url).path
                try:
                    endpoint, args = adapter.match(attempt, method="GET")
                except HTTPException:
                    continue
            except HTTPException:
                continue
            if not args and endpoint != "static":
                return attempt
    return "/"


def notify_subscribers(event: str, subject: str, body_text: str, exclude_user_id: int | None = None,
                       board_group: str | None = None, url: str | None = None) -> None:
    """Рассылка всем, кто подписан на это событие (notify_<event>=True) —
    новости/объявления доски (всем) и новая тема форума (всем, кроме
    автора). Кооператив небольшой — цикл по всем подписчикам, без
    отдельной оптимизации на массовую рассылку.

    board_group — группа уведомлений правления, в которую это же событие
    уже уходит через журнал аудита (см. queue_board_event): члены
    правления, подписанные на неё, второе такое же сообщение не получают."""
    column = getattr(User, f"notify_{event}")
    users = database.db_session.query(User).filter(column.is_(True)).all()
    board_ids = group_recipient_ids(board_group) if board_group is not None else set()
    for user in users:
        if exclude_user_id is not None and user.id == exclude_user_id:
            continue
        if user.id in board_ids:
            continue
        notify(user, event, subject, body_text, url=url)


def notify_users(user_ids, event: str, subject: str, body_text: str, exclude_user_id: int | None = None,
                 board_group: str | None = None, url: str | None = None) -> None:
    """Как notify_subscribers, но только для конкретного набора user_id —
    участники темы форума при ответе (в отличие от новой темы, которая
    уходит ВСЕМ подписчикам)."""
    ids = {uid for uid in user_ids if uid is not None and uid != exclude_user_id}
    if not ids:
        return
    column = getattr(User, f"notify_{event}")
    users = database.db_session.query(User).filter(User.id.in_(ids), column.is_(True)).all()
    board_ids = group_recipient_ids(board_group) if board_group is not None else set()
    for user in users:
        if user.id in board_ids:
            continue
        notify(user, event, subject, body_text, url=url)


def notify_persons(person_ids, event: str, subject: str, body_text: str, exclude_user_id: int | None = None,
                   board_group: str | None = None, url: str | None = None) -> None:
    """Как notify_users, но по id людей — учётные записи тех из них, у кого
    они есть (участники голосования считаются по людям-собственникам)."""
    ids = [pid for pid in person_ids if pid is not None]
    if not ids:
        return
    user_ids = [uid for (uid,) in database.db_session.query(User.id).filter(User.person_id.in_(ids))]
    notify_users(user_ids, event, subject, body_text, exclude_user_id=exclude_user_id, board_group=board_group,
                 url=url)


def notify(user: User | None, event: str, subject: str, body_text: str, url: str | None = None) -> None:
    """event — один из "charge"/"payment"/"news"/"forum"/"board_chat"/"member_chat"/
    "vote"/"meeting"/"my_requests"/"documents",
    соответствует колонке notify_<event> на User. Ничего не делает, если
    событие/канал не включены подпиской или канал не готов к отправке —
    вызывающему коду не нужно проверять это самому. Ошибка отправки
    логируется и не пробрасывается — уведомление не должно ронять
    транзакцию, породившую событие (начисление, платёж и т.п. к этому
    моменту уже сохранены). url — куда ведёт клик по push-уведомлению
    (path_for(...)); без него — ссылка из последней строки текста, если
    есть, иначе главная (см. _push_url)."""
    if user is None or not getattr(user, f"notify_{event}", False):
        return
    _deliver(user, event, subject, body_text, url=url)


def _deliver(user: User, event: str, subject: str, body_text: str, url: str | None = None,
             back_url: str | None = None) -> None:
    """Отправка по всем отмеченным и готовым каналам без проверки подписки
    на событие — её делает вызывающий код: notify() по колонке
    notify_<event>, _dispatch_board_event() по группе в notify_board_events."""
    for channel in enabled_channels(user):
        if not channel_is_ready(user, channel):
            continue
        # Страховка поверх перехвата ошибок конкретных каналов ниже: любое
        # непредвиденное исключение (кривой ключ VAPID давал ValueError из
        # pywebpush) иначе откатывало загрузку выписки целиком — и не
        # должно мешать доставке по остальным каналам.
        try:
            _send(user, channel, event, subject, body_text, url=url, back_url=back_url)
        except Exception:
            current_app.logger.exception(
                "Не удалось отправить уведомление user_id=%s канал=%s событие=%s", user.id, channel.value, event,
            )


def _send(user: User, channel: NotificationChannel, event: str, subject: str, body_text: str,
          url: str | None = None, back_url: str | None = None) -> None:
    if channel == NotificationChannel.EMAIL:
        settings = database.db_session.query(MailboxSettings).first()
        if settings is None:
            return
        try:
            send_message(settings, [user.person.email], subject, body_text)
        except MailError:
            current_app.logger.exception(
                "Не удалось отправить email-уведомление user_id=%s событие=%s", user.id, event,
            )
    elif channel == NotificationChannel.TELEGRAM:
        settings = database.db_session.query(TelegramSettings).first()
        if settings is None or not telegram_bot.is_configured(settings):
            return
        # Через очередь (app/messenger_outbox.py) — доставит cron с повторами,
        # если Telegram/ретранслятор сейчас недоступен.
        messenger_outbox.enqueue_message(user.person.telegram_chat_id, f"{subject}\n\n{body_text}")
        database.db_session.commit()
    elif channel == NotificationChannel.MAX:
        if not max_bot.is_configured(max_bot.get_settings()):
            return
        messenger_outbox.enqueue_message(user.person.max_user_id, f"{subject}\n\n{body_text}",
                                         channel=messenger_outbox.CHANNEL_MAX)
        database.db_session.commit()
    elif channel == NotificationChannel.WEBPUSH:
        settings = database.db_session.query(WebPushSettings).first()
        if settings is None or not settings.public_key:
            return
        subscriptions = database.db_session.query(WebPushSubscription).filter_by(user_id=user.id).all()
        for subscription in subscriptions:
            try:
                push_url = _push_url(url, body_text)
                webpush.send(settings, subscription, subject, body_text, url=push_url,
                             back=back_url or back_path(push_url))
            except webpush.WebPushError as exc:
                if webpush.is_expired(exc):
                    database.db_session.delete(subscription)
                    database.db_session.commit()
                else:
                    current_app.logger.exception(
                        "Не удалось отправить webpush-уведомление user_id=%s событие=%s", user.id, event,
                    )


CHANNEL_LABELS = {
    NotificationChannel.EMAIL: "Email",
    NotificationChannel.TELEGRAM: "Telegram",
    NotificationChannel.MAX: "MAX",
    NotificationChannel.WEBPUSH: "Push",
}


def send_test_notification(user: User, progress=None) -> tuple[bool, str]:
    """Тестовая отправка по кнопке «Проверить уведомления» (cabinet/profile.html) —
    тем же путём, что и notify(), но по ЯВНОМУ действию пользователя, а не
    событию сайта: без проверки notify_<event> (тестируем сами каналы, а не
    подписку на конкретное событие) и с пробросом результата вызывающему
    коду (notify() ошибки только логирует и работает молча — тут наоборот,
    ошибку нужно показать самому пользователю, зачем и звали кнопку).
    Проверяет каждый отмеченный способ доставки по отдельности.
    Возвращает (все ли дошли, текст для flash). progress — окно прогресса
    (app/progress.py): по шагу на канал."""
    from . import progress as progress_ui

    progress = progress or progress_ui.NULL
    channels = enabled_channels(user) if user is not None else []
    if not channels:
        return False, _("Сначала отметьте хотя бы один способ доставки и сохраните настройки.")

    subject = _("Тестовое уведомление")
    body_text = _("Это тестовое уведомление от системы учёта кооператива — если оно дошло, значит канал настроен верно.")
    results = []
    for channel in channels:
        with progress.step(CHANNEL_LABELS[channel]) as step:
            ok, message = _test_channel(user, channel, subject, body_text)
            (step.ok if ok else step.fail)(message)
        results.append((channel, ok, message))
    all_ok = all(ok for _channel, ok, _msg in results)
    if len(results) == 1:
        return all_ok, results[0][2]
    return all_ok, " ".join(f"{CHANNEL_LABELS[channel]}: {msg}" for channel, _ok, msg in results)


def _test_channel(user: User, channel: NotificationChannel, subject: str, body_text: str) -> tuple[bool, str]:
    if not channel_is_ready(user, channel):
        if channel == NotificationChannel.WEBPUSH:
            return False, _("Нет ни одной подписки браузера на push-уведомления — отметьте push и сохраните настройки в нужном браузере.")
        return False, _("Чтобы получать уведомления этим способом, сначала укажите и сохраните соответствующий контакт в профиле.")
    try:
        if channel == NotificationChannel.EMAIL:
            settings = database.db_session.query(MailboxSettings).first()
            if settings is None:
                return False, _("Почтовый ящик кооператива ещё не настроен — обратитесь в правление.")
            send_message(settings, [user.person.email], subject, body_text)
        elif channel == NotificationChannel.TELEGRAM:
            settings = database.db_session.query(TelegramSettings).first()
            if settings is None or not telegram_bot.is_configured(settings):
                return False, _("Telegram-бот кооператива ещё не настроен — обратитесь в правление.")
            telegram_bot.send_message(settings, user.person.telegram_chat_id, f"{subject}\n\n{body_text}")
        elif channel == NotificationChannel.MAX:
            settings = max_bot.get_settings()
            if not max_bot.is_configured(settings):
                return False, _("Бот MAX кооператива ещё не настроен — обратитесь в правление.")
            max_bot.send_notification(settings, user.person.max_user_id, f"{subject}\n\n{body_text}")
        elif channel == NotificationChannel.WEBPUSH:
            settings = database.db_session.query(WebPushSettings).first()
            if settings is None or not settings.public_key:
                return False, _("Push-уведомления кооператива ещё не настроены — обратитесь в правление.")
            subscriptions = database.db_session.query(WebPushSubscription).filter_by(user_id=user.id).all()
            sent = 0
            for subscription in subscriptions:
                try:
                    webpush.send(settings, subscription, subject, body_text)
                    sent += 1
                except webpush.WebPushError as exc:
                    if webpush.is_expired(exc):
                        database.db_session.delete(subscription)
                        database.db_session.commit()
                    else:
                        raise
            if sent == 0:
                return False, _("Не удалось отправить ни на одно из подписанных устройств — возможно, подписки устарели.")
    except MailError as exc:
        return False, _("Не удалось отправить письмо: {error}", error=str(exc))
    except telegram_bot.TelegramError as exc:
        return False, _("Не удалось отправить сообщение в Telegram: {error}", error=str(exc))
    except max_bot.MaxError as exc:
        return False, _("Не удалось отправить сообщение в MAX: {error}", error=str(exc))
    except webpush.WebPushError as exc:
        return False, _("Не удалось отправить push-уведомление: {error}", error=str(exc))

    return True, _("Тестовое уведомление отправлено — проверьте, что оно дошло.")


def run_board_chat_digest() -> int:
    """Уведомление членам правления о непрочитанных сообщениях в чате
    правления — см. scripts/board_chat_digest.py (тонкая cron-обёртка,
    сама логика здесь, тот же принцип, что у app/penalty.py:accrue_penalties
    и её cron-обёртки scripts/accrue_penalty.py). Возвращает число
    отправленных уведомлений.

    User.board_chat_notified_message_id хранит id последнего сообщения, о
    непрочтении которого уже уведомили — без этого повторный запуск (раз в
    5 минут, см. .sh-обёртку) слал бы письмо заново на каждый прогон, пока
    сообщение остаётся непрочитанным."""
    from .features import enabled
    if not enabled("board_chat"):
        return 0
    last_message = (
        database.db_session.query(BoardChatMessage)
        .filter(BoardChatMessage.deleted_at.is_(None))
        .order_by(BoardChatMessage.id.desc())
        .first()
    )
    if last_message is None:
        return 0
    if dt.datetime.utcnow() - last_message.created_at < BOARD_CHAT_UNREAD_THRESHOLD:
        return 0

    notified = 0
    for user in database.db_session.query(User).filter_by(notify_board_chat=True):
        if ROLE_LEVEL[user.role] < ROLE_LEVEL[RoleEnum.BOARD]:
            continue
        if user.board_chat_read_at and user.board_chat_read_at >= last_message.created_at:
            continue
        if user.board_chat_notified_message_id == last_message.id:
            continue
        notify(
            user, "board_chat", "Непрочитанные сообщения в чате правления",
            "В чате правления есть непрочитанные сообщения (более 10 минут).",
            url=path_for("main.index", _anchor="board-chat"),
        )
        user.board_chat_notified_message_id = last_message.id
        notified += 1
    database.db_session.commit()
    return notified


def run_member_chat_digest() -> int:
    """То же для общего чата (app/member_chat.py) — подписавшимся в профиле;
    запускается вместе с run_board_chat_digest. Чат большой, поэтому одно
    уведомление до следующего захода в чат, а не на каждое новое сообщение."""
    from .features import enabled
    if not enabled("member_chat"):
        return 0
    now = dt.datetime.utcnow()
    notified = 0
    for user in database.db_session.query(User).filter_by(notify_member_chat=True, is_active=True).all():
        read_at = user.member_chat_read_at or dt.datetime.min
        if user.member_chat_notified_at and user.member_chat_notified_at > read_at:
            continue
        unread = database.db_session.query(MemberChatMessage.id).filter(
            MemberChatMessage.created_at > read_at,
            MemberChatMessage.created_at <= now - BOARD_CHAT_UNREAD_THRESHOLD,
            MemberChatMessage.deleted_at.is_(None),
            MemberChatMessage.author_id != user.id,
        ).first()
        if unread is None:
            continue
        notify(
            user, "member_chat", "Непрочитанные сообщения в общем чате",
            "В общем чате кооператива есть непрочитанные сообщения.",
            url=path_for("main.index", _anchor="member-chat"),
        )
        user.member_chat_notified_at = now
        notified += 1
    database.db_session.commit()
    return notified


# ---------------------------------------------------------------------------
# Отправка после коммита
# ---------------------------------------------------------------------------
#
# Уведомление о действии должно уходить только если действие реально
# сохранилось — тот же принцип, что у журнала аудита (см. docstring
# app/audit.py). Поэтому код, порождающий событие посреди транзакции
# (audit.record, resolve_if_due в proposals.py), не отправляет сразу, а
# кладёт отправку в очередь сессии: listeners в app/database.py после
# commit переносят её в «готовые», после rollback — выбрасывают. Сама
# отправка — dispatch_after_commit(): в app.after_request (см.
# app/__init__.py) и в конце cron-скриптов, пишущих в журнал. Прямо в
# after_commit отправлять нельзя — там сессия не может выполнять SQL, а
# отправке нужны получатели и настройки каналов из БД.

PENDING_KEY = "notifications_pending"
READY_KEY = "notifications_ready"


def after_commit(fn, *args) -> None:
    """Отложить вызов fn(*args) до успешного commit текущей транзакции.
    В args — только id и строки, не ORM-объекты: к моменту отправки они
    уже expired после commit."""
    database.db_session.info.setdefault(PENDING_KEY, []).append((fn, args))


def on_session_commit(session) -> None:
    pending = session.info.pop(PENDING_KEY, None)
    if pending:
        session.info.setdefault(READY_KEY, []).extend(pending)


def on_session_rollback(session) -> None:
    session.info.pop(PENDING_KEY, None)


def dispatch_after_commit() -> None:
    """Выполнить отложенные after_commit() отправки уже закоммиченных
    транзакций. Очередь забирается целиком до отправки: _send для webpush
    сам коммитит (удаление протухшей подписки), а новые записи, попавшие
    в очередь по ходу, дождутся следующего вызова."""
    if database.db_session is None:
        return
    ready = database.db_session.info.pop(READY_KEY, None)
    for fn, args in ready or ():
        try:
            fn(*args)
        except Exception:
            current_app.logger.exception("Не удалось разослать уведомление %s", getattr(fn, "__name__", fn))


def notify_user_id(user_id: int | None, event: str, subject: str, body_text: str, url: str | None = None) -> None:
    """notify() по id учётной записи — для after_commit()."""
    if user_id is None:
        return
    notify(database.db_session.get(User, user_id), event, subject, body_text, url=url)


def deliver_to_user_id(user_id: int, event: str, subject: str, body_text: str, url: str | None = None) -> None:
    """Для after_commit(): без проверки подписки на событие — авария модуля,
    который человек сам поставил в своём гараже (app/device_api.py). Каналы
    доставки — его обычные."""
    user = database.db_session.get(User, user_id)
    if user is not None:
        _deliver(user, event, subject, body_text, url=url)


# ---------------------------------------------------------------------------
# Уведомления правлению о событиях журнала аудита
# ---------------------------------------------------------------------------
#
# Каждый audit.record() ставит событие в очередь (queue_board_event), и
# после commit оно рассылается членам правления, подписанным на группу
# этого действия (User.notify_board_events), кроме самого автора действия.
# Группа ищется по коду действия: сначала точное совпадение, потом префикс
# "раздел.*" — так garage.control_meter_attach попадает в «Электроэнергию»,
# а остальные garage.* — в «Гаражи». Действия из IGNORED_BOARD_ACTIONS не
# рассылаются вовсе. tests/test_board_notifications.py проверяет, что
# каждый код audit.record(...) в коде либо попадает в группу, либо явно
# проигнорирован — новое действие не потеряется молча.

BOARD_EVENT_GROUPS = {
    "approvals": {
        "label": "Ждёт решения правления",
        "actions": (
            "person.revision_submit", "proposal.create", "application.submit", "application.register",
            "certificate.request",
        ),
    },
    "bank": {
        "label": "Банк и выписки",
        "actions": ("bank_api.*", "bank_account.*"),
    },
    "finance": {
        "label": "Начисления, платежи, пени",
        "actions": (
            "charge.*", "charge_rules.*", "payment.*", "member_account.*", "penalty.*", "penalty_amnesty.*", "fee_type.*",
            "key_rate.*", "account_format.*", "legal.state_duty_charged", "legal.state_duty_printed",
            "sms.password_reset_charged",
        ),
    },
    "members": {
        "label": "Члены кооператива и учётные записи",
        "actions": ("person.*", "account.*", "role.*", "accountant.*"),
    },
    "garages": {
        "label": "Гаражи и владельцы",
        "actions": ("garage.*", "garage_owner.*", "garage_contact.*", "garage_document.*", "garage_photo.*",
                    "garage_map.*"),
    },
    "electricity": {
        "label": "Электроэнергия",
        "actions": (
            "electricity_reading.*", "electricity_meter.*", "power.*", "control_meter.*",
            "garage.control_meter_attach", "garage.control_meter_detach",
        ),
    },
    "documents": {
        "label": "Документы, вики, новости, письма",
        "actions": (
            "document.*", "annual_report.*", "reconciliation_act.*", "postal_letter.*", "court_section.*",
            "cooperative.default_court_section", "news.*", "news_gallery.*", "wiki.*", "bulletin.*", "certificate.*",
            "issued_document.*", "facsimile.*",
        ),
    },
    "counterparties": {
        "label": "Контрагенты и расходы",
        "actions": ("counterparty.*", "counterparty_payment.*", "expense.*", "counterparty_api.*", "budget.*", "statement_line.*", "expense_category.*"),
    },
    "governance": {
        "label": "Собрания, голосования, предложения, заявления, состав правления, кандидаты, старшие",
        "actions": ("meeting.*", "vote.*", "proposal.*", "application.*", "board_term.*", "revision_commission.*", "candidacy.*",
                    "supervisor.*"),
    },
    "settings": {
        "label": "Почта и настройки",
        "actions": ("cooperative.settings_edit", "cooperative.features", "mailbox.*", "telegram.*", "max.*", "disk_exchange.*", "external_login.*", "sms.*", "postal_api.*",
                    "notification_group.*", "module_firmware.*"),
    },
    "surveillance": {
        "label": "Видеонаблюдение: запросы видео из архива",
        "actions": ("dvr_video.*",),
    },
    "logins": {
        "label": "Входы на сайт",
        "actions": ("auth.login",),
    },
    "login_failed": {
        "label": "Неудачные попытки входа",
        "actions": ("auth.login_failed",),
    },
    # Не действия журнала, а письма, найденные cron-опросом почты — см. notify_new_mail.
    "mail": {
        "label": "Новые письма в почте правления",
        "actions": (),
    },
    # Не действия журнала, а сбои cron-синхронизаций — см. notify_failure.
    "failures": {
        "label": "Сбои синхронизации с банком, eWeLink, регистратором; фаза электропитания не на связи",
        "actions": (),
    },
}

# Группы пользователей ERP, которые можно включить в группу уведомлений
# целиком (см. NotificationGroup.roles) — состав берётся на момент
# отправки: новый член правления сразу получает то же, что остальные.
RECIPIENT_ROLES = {
    "chairman": "Председатель",
    "board": "Правление",
    "accountant": "Бухгалтер",
    "revision_commission": "Ревизионная комиссия",
}

# Кому уходит группа, которую правление ещё не настраивало (нет строки
# NotificationGroup). Входы — самое частое и наименее важное, сбои cron —
# техническое, назначают конкретных людей; обе по умолчанию никому.
DEFAULT_GROUP_ROLES = {
    code: () if code in ("logins", "failures") else ("chairman", "board", "accountant")
    for code in BOARD_EVENT_GROUPS
}

# Фоновые синхронизации баланса без изменения данных кооператива и
# действия в чужих разделах, о которых правление и так узнаёт иначе
# (форум — своя подписка notify_forum).
IGNORED_BOARD_ACTIONS = frozenset({
    "bank_api.balance_sync", "counterparty_api.balance_sync",
    "forum.topic_create", "forum.reply_create", "forum.post_edit", "forum.post_delete",
    "forum.topic_delete", "forum.topic_close", "forum.topic_reopen",
    "mailbox.message_trash", "mailbox.message_delete",
    # Удаление в чате правления — правление и так видит его в самом чате.
    "board_chat.delete", "member_chat.delete",
    # Каждый член при первом входе после введения галочки — волна однотипных
    # сообщений правлению; сам факт и так в журнале.
    "account.pd_notice",
    # Разовый импорт тетради учёта (scripts/import_notebook.py) — запускает
    # администратор из консоли, запись остаётся в журнале.
    "import.notebook",
    # Разовая загрузка фото гаражей с обхода (scripts/import_garage_photos.py) —
    # тоже из консоли, запись остаётся в журнале.
    "import.garage_photos",
    # Личная автоматика в гараже члена кооператива — не дело правления.
    "garage_module.add", "garage_module.delete",
})

# Действия, решение по которым принимает только председатель — остальным
# членам правления о них не сообщаем, даже если группа включена.
CHAIRMAN_ONLY_BOARD_ACTIONS = frozenset({"person.revision_submit", "certificate.request"})


def board_group_for_action(action: str) -> str | None:
    if action in IGNORED_BOARD_ACTIONS:
        return None
    for code, group in BOARD_EVENT_GROUPS.items():
        if action in group["actions"]:
            return code
    section = action.split(".", 1)[0] + ".*"
    for code, group in BOARD_EVENT_GROUPS.items():
        if section in group["actions"]:
            return code
    return None


def group_roles(group: NotificationGroup | None, code: str) -> set[str]:
    """Группы пользователей ERP в составе группы уведомлений (строки ещё
    нет — DEFAULT_GROUP_ROLES)."""
    if group is None:
        return set(DEFAULT_GROUP_ROLES.get(code, ()))
    try:
        roles = json.loads(group.roles or "[]")
    except ValueError:
        return set()
    return {role for role in roles if role in RECIPIENT_ROLES}


def role_members(role: str) -> list[User]:
    """Активные пользователи, входящие в группу ERP (см. RECIPIENT_ROLES).
    Ревизионная комиссия — по составу текущей комиссии, а не по User.role:
    её члены — обычные члены кооператива по роли."""
    query = database.db_session.query(User).filter(User.is_active.is_(True))
    if role == "revision_commission":
        from .governance import current_revision_commission_member_ids
        person_ids = current_revision_commission_member_ids()
        if not person_ids:
            return []
        return query.filter(User.person_id.in_(person_ids)).all()
    return query.filter(User.role == RoleEnum(role)).all()


def group_recipients(code: str) -> list[User]:
    """Активные пользователи, которым уходит группа уведомлений code:
    все из включённых групп ERP плюс отдельно добавленные люди."""
    group = database.db_session.get(NotificationGroup, code)
    recipients: dict[int, User] = {}
    for role in sorted(group_roles(group, code)):
        for user in role_members(role):
            recipients[user.id] = user
    for user in (group.users if group is not None else []):
        if user.is_active:
            recipients[user.id] = user
    return sorted(recipients.values(), key=lambda u: (u.person.full_name if u.person else u.username))


def group_recipient_ids(code: str) -> set[int]:
    return {user.id for user in group_recipients(code)}


def user_notification_groups(user: User) -> list[str]:
    """Коды групп уведомлений, которые получает пользователь (профиль)."""
    return [code for code in BOARD_EVENT_GROUPS if user.id in group_recipient_ids(code)]


def queue_board_event(action: str, summary: str, entity_type: str | None, entity_id: int | None,
                      actor_user_id: int | None, actor_name: str | None) -> None:
    """Вызывается из audit.record() — без commit, см. after_commit()."""
    group = board_group_for_action(action)
    if group is None:
        return
    link = path = None
    if has_request_context():  # entity_url строит через url_for — вне запроса (cron) не работает
        from .audit import entity_url
        path = entity_url(entity_type, entity_id)
        if path:
            link = request.host_url.rstrip("/") + path
    # Нет карточки у сущности — по клику на push хотя бы в журнал аудита,
    # где это действие видно первым.
    after_commit(_dispatch_board_event, action, group, summary, link, actor_user_id, actor_name,
                 path or path_for("governance.audit_log"))


def _dispatch_board_event(action: str, group: str, summary: str, link: str | None,
                          actor_user_id: int | None, actor_name: str | None, url: str | None = None) -> None:
    min_level = ROLE_LEVEL[RoleEnum.CHAIRMAN] if action in CHAIRMAN_ONLY_BOARD_ACTIONS else ROLE_LEVEL[RoleEnum.BOARD]
    label = BOARD_EVENT_GROUPS[group]["label"]
    subject = f"{label}: {summary}"
    if len(subject) > 120:
        subject = subject[:119] + "…"
    lines = [summary, ""]
    if actor_name:
        lines.append(f"Кто: {actor_name}")
    if link:
        lines.append(link)
    body_text = "\n".join(lines).rstrip()
    _send_to_board(group, f"board:{action}", subject, body_text, min_level=min_level, exclude_user_id=actor_user_id,
                   url=url)


def _send_to_board(group: str, event: str, subject: str, body_text: str,
                   min_level: int = ROLE_LEVEL[RoleEnum.BOARD], exclude_user_id: int | None = None,
                   url: str | None = None, back_url: str | None = None) -> int:
    """Разослать составу группы уведомлений group (см. group_recipients).
    min_level — дополнительный фильтр по роли: решения только
    председателя (CHAIRMAN_ONLY_BOARD_ACTIONS) остальным из группы не
    уходят, даже если их туда добавили."""
    sent = 0
    for user in group_recipients(group):
        if min_level > ROLE_LEVEL[RoleEnum.BOARD] and ROLE_LEVEL[access_role(user)] < min_level:
            continue
        if exclude_user_id is not None and user.id == exclude_user_id:
            continue
        _deliver(user, event, subject, body_text, url=url, back_url=back_url)
        sent += 1
    return sent


FAILURE_NOTIFY_INTERVAL = dt.timedelta(days=1)
# Для задач, которые cron запускает чаще раза в сутки (eWeLink,
# регистратор — раз в минуту): единичный сбой (сетевой таймаут, перезагрузка
# роутера) — шум, уведомляем только о сбое, повторившемся столько прогонов подряд.
FREQUENT_FAILURE_THRESHOLD = 3
# Регистратор: единичный сбой снятия кадра (камера/регистратор на минуту
# недоступны) — не повод писать правлению. Уведомляем, только если кадры не
# снимаются непрерывно не меньше этого времени (и не меньше
# FREQUENT_FAILURE_THRESHOLD прогонов подряд — см. notify_failure: min_duration).
DVR_FAILURE_MIN_DURATION = dt.timedelta(minutes=10)


def notify_failure(source: str, title: str, error: str, threshold: int = 1,
                   min_duration: dt.timedelta | None = None) -> bool:
    """Сообщить составу группы уведомлений «failures» о сбое фоновой
    синхронизации (source — см. FailureNotification.source). Каждый вызов
    — ещё один неудачный прогон подряд; уведомление уходит, только когда
    их набралось threshold (удачный прогон обнуляет счёт — reset_failure),
    и не чаще раза в FAILURE_NOTIFY_INTERVAL на источник: cron опрашивает
    eWeLink и регистратор раз в минуту, и без этого о затянувшемся сбое
    приходило бы сообщение на каждый прогон. min_duration — дополнительно
    сбой должен длиться не меньше этого времени от первой неудачи серии
    (failing_since): число прогонов само по себе зависит от расписания cron.
    Отправляет сразу, без
    after_commit — вызывается из cron-скриптов вне запроса, после их
    собственного commit. Возвращает True, если уведомление ушло."""
    now = dt.datetime.utcnow()
    mark = database.db_session.query(FailureNotification).filter_by(source=source).first()
    if mark is None:
        mark = FailureNotification(source=source, consecutive_failures=0)
        database.db_session.add(mark)
    if mark.consecutive_failures == 0 or mark.failing_since is None:
        mark.failing_since = now
    mark.consecutive_failures += 1
    due = (
        mark.consecutive_failures >= threshold
        and (min_duration is None or now - mark.failing_since >= min_duration)
        and (mark.notified_at is None or now - mark.notified_at >= FAILURE_NOTIFY_INTERVAL)
    )
    if due:
        mark.notified_at = now
    database.db_session.commit()
    if not due:
        return False

    body_text = error
    if threshold > 1 or min_duration is not None:
        body_text += f"\n\nНеудачных попыток подряд: {mark.consecutive_failures}."
    if min_duration is not None:
        minutes = int((now - mark.failing_since).total_seconds() // 60)
        body_text += f" Сбой длится уже {minutes} мин."
    body_text += "\n\nСледующее сообщение об этом сбое — не раньше чем через сутки."
    _send_to_board("failures", f"failure:{source}", f"Сбой: {title}", body_text,
                   url=failure_logs_url(source), back_url=failure_url(source))
    return True


# Раздел журналов (system_logs.SECTIONS) по источнику сбоя.
_FAILURE_LOG_SECTIONS = {
    "bank": "bank", "ewelink": "electricity", "power_phase": "electricity",
    "dvr": "surveillance", "counterparty_api": "counterparties",
}


def failure_logs_url(source: str) -> str:
    """Куда ведёт клик по push о сбое — журнал задачи, которая сбоит
    (там видна сама ошибка); «Назад» оттуда — то, что сбоит (failure_url),
    а без него — раздел этих журналов (back_path). Неизвестный источник — журналы «Сервера»."""
    kind = source.partition(":")[0]
    return path_for("system_logs.index", section=_FAILURE_LOG_SECTIONS.get(kind, "server"))


def failure_url(source: str) -> str | None:
    """Куда из журнала сбоя (failure_logs_url) ведёт «Назад» — раздел, где сбой видно и чинят:
    банк — выписка этого счёта, eWeLink и фазы электропитания — мониторинг
    электроэнергии, регистратор — страница с кадрами камер, личный кабинет
    контрагента — его карточка. Неизвестный источник — None (главная)."""
    kind, _sep, ident = source.partition(":")
    if kind == "bank" and ident.isdigit():
        return path_for("bank_sync.statement", account_id=int(ident))
    if kind in ("ewelink", "power_phase"):
        return path_for("electricity_monitor.view")
    if kind == "dvr":
        return path_for("surveillance.view")
    if kind == "counterparty_api" and ident.isdigit():
        return path_for("counterparties.detail", counterparty_id=int(ident))
    return None


NEW_MAIL_LISTED_LIMIT = 5


def notify_new_mail(messages, total: int) -> int:
    """Сообщить правлению (группа «mail») о новых письмах во «Входящих» —
    вызывается из mailbox.refresh_unread_counts (cron), сразу, без
    after_commit, как и notify_failure. messages — сводки
    (mail_client.MessageSummary) не более чем NEW_MAIL_LISTED_LIMIT писем,
    total — сколько новых всего (заголовки могли не прочитаться).
    Возвращает число получателей."""
    if total <= 0:
        return 0
    if total == 1 and messages:
        sender = messages[0].from_name or messages[0].from_addr or "неизвестного отправителя"
        subject = f"Новое письмо от {sender}: «{messages[0].subject or 'без темы'}»"
    else:
        subject = f"Новых писем в почте правления: {total}"
    if len(subject) > 120:
        subject = subject[:119] + "…"
    lines = []
    for message in messages[:NEW_MAIL_LISTED_LIMIT]:
        sender = message.from_name or message.from_addr or "—"
        lines.append(f"• {sender}: «{message.subject or 'без темы'}»")
    if total > len(lines):
        lines.append(f"…и ещё {total - len(lines)}" if lines else f"Новых писем: {total}")
    if total == 1 and messages:
        url = path_for("mailbox.view_message", uid=messages[0].uid)
    else:
        url = path_for("mailbox.inbox")
    return _send_to_board("mail", "mail:new", subject, "\n".join(lines), url=url)


def reset_failure(source: str) -> None:
    """Удачный прогон — обнулить счёт неудачных подряд (см. notify_failure).
    Отметку последнего уведомления не трогает: если сбой «мигает», новое
    сообщение всё равно не раньше чем через сутки после прошлого."""
    mark = database.db_session.query(FailureNotification).filter_by(source=source).first()
    if mark is not None and (mark.consecutive_failures or mark.failing_since is not None):
        mark.consecutive_failures = 0
        mark.failing_since = None
        database.db_session.commit()
