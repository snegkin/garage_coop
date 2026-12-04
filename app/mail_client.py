"""
Протокольная логика почты правления — IMAP/POP3 (чтение) и SMTP (отправка).
Ничего не знает про Flask/шаблоны — принимает уже расшифрованные параметры
через MailboxSettings, отдаёт простые датаклассы. См. app/mailbox.py
(роуты) и app/mail_html.py (санитайзинг HTML-тела для показа).

Письма нигде не кэшируются — каждый вызов открывает соединение, делает
запрос, закрывает соединение (см. IncomingMailClient.__enter__/__exit__).
Для маленького ящика правления это проще и надёжнее синхронизации в свою
таблицу (нет конфликтов чтения-после-записи, нет второй копии почты).

IMAP и POP3 объединены общим интерфейсом IncomingMailClient, но
принципиально разные по возможностям: IMAP поддерживает папки/флаги
(прочитано), POP3 — нет (плоский единственный ящик, без флагов на
сервере) — см. supports_folders/supports_flags, UI (mailbox/inbox.html)
их учитывает (бейдж "непрочитано" только для IMAP).

Три отдельные функции подключения (_connect_imap/_connect_pop3/_connect_smtp)
специально не объединены в одну "фабрику" — так их проще всего подменять в
тестах (monkeypatch одной функции), при этом вся бизнес-логика разбора
писем/пагинации остаётся настоящей и реально тестируется.
"""
from __future__ import annotations

import abc
import base64
import dataclasses
import datetime as dt
import email
import email.errors
import email.header
import email.policy
import email.utils
import imaplib
import poplib
import re
import smtplib
from email.message import EmailMessage

from .bank_api import crypto
from .models import MailboxSettings, MailEncryption, MailProtocol

CONNECT_TIMEOUT = 15  # секунд — иначе зависший сервер повесит HTTP-воркер на неопределённое время
DEFAULT_FOLDER = "INBOX"

# Поиск/сортировка списка писем (см. _filter_sort_paginate) — умышленно
# считаются на стороне приложения по ужё полученным заголовкам ВСЕХ писем
# папки, а не через серверный IMAP SEARCH/SORT: во-первых, это одинаково
# работает для IMAP и POP3 (у POP3 нет ни того, ни другого расширения);
# во-вторых, не нужно экранировать пользовательский текст поиска в сырую
# команду протокола (риск инъекции в IMAP-команду). Для маленького ящика
# правления (см. докстринг модуля) fetch заголовков всех писем на каждой
# странице — приемлемая цена простоты, как и общий принцип "не кэшируем".
SORT_FIELDS = ("date", "from", "to", "subject")
SORT_DIRS = ("asc", "desc")


class MailError(Exception):
    """Любая ошибка связи с почтовым сервером (соединение/логин/протокол).
    Роуты ловят именно этот тип и кладут str(e) в MailboxSettings.last_error."""


@dataclasses.dataclass
class MessageSummary:
    uid: str                    # IMAP UID или номер сообщения POP3 — оба как str
    subject: str
    from_name: str | None
    from_addr: str | None
    to_addr: str | None         # первый адресат (для отображения в папке "Отправленные" — там свой from почти всегда одинаков и малополезен в списке)
    date: dt.datetime | None
    seen: bool | None           # None у POP3 — там нет флагов вовсе
    flagged: bool | None        # "важное" (IMAP \Flagged) — None у POP3, там же, где и seen
    has_attachments: bool | None  # эвристика по BODYSTRUCTURE (см. _ATTACHMENT_DISPOSITION_RE) — None у POP3
    uidl: str | None = None       # POP3 UIDL (RFC 1939) — устойчивый номер письма, в отличие от uid (см. Pop3MailClient); не используется для IMAP


@dataclasses.dataclass
class MessagePage:
    messages: list[MessageSummary]
    total: int
    page: int
    page_size: int

    @property
    def has_prev(self) -> bool:
        return self.page > 1

    @property
    def has_next(self) -> bool:
        return self.page * self.page_size < self.total


def _matches_search(m: MessageSummary, term: str) -> bool:
    term = term.casefold()
    haystacks = (m.subject, m.from_name, m.from_addr, m.to_addr)
    return any(term in (h or "").casefold() for h in haystacks)


def _sort_key(m: MessageSummary, sort: str):
    if sort == "subject":
        return m.subject.casefold()
    if sort == "from":
        return (m.from_name or m.from_addr or "").casefold()
    if sort == "to":
        return (m.to_addr or "").casefold()
    # "date" (и любое неизвестное значение — подстраховка тем же, что и по
    # умолчанию). None (письмо без заголовка Date) считается самым старым.
    # Наивные datetime (редкость — письмо без указания часового пояса)
    # приводятся к UTC, иначе sorted() падает при сравнении с aware-датами.
    d = m.date
    if d is None:
        return dt.datetime.min.replace(tzinfo=dt.timezone.utc)
    return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)


def _filter_sort_paginate(
    messages: list[MessageSummary], page: int, page_size: int,
    search: str | None, sort: str, sort_dir: str,
) -> MessagePage:
    """Общая для IMAP и POP3 часть list_messages — сама пагинация и (новые)
    поиск/сортировка происходят здесь, уже после того как конкретная
    реализация получила заголовки ВСЕХ писем папки (см. комментарий у
    SORT_FIELDS выше про то, почему не через серверный SEARCH/SORT).
    sorted() устойчив (stable) — порядок пришедшего списка (по умолчанию
    "новые письма первыми", см. list_messages обеих реализаций) сохраняется
    для писем с одинаковым ключом сортировки (напр. одинаковая дата)."""
    if search:
        messages = [m for m in messages if _matches_search(m, search)]
    messages = sorted(messages, key=lambda m: _sort_key(m, sort), reverse=(sort_dir == "desc"))
    total = len(messages)
    start = (page - 1) * page_size
    return MessagePage(messages=messages[start:start + page_size], total=total, page=page, page_size=page_size)


@dataclasses.dataclass
class AttachmentPart:
    index: int                       # порядковый номер среди вложений письма — стабилен для одного и того же сообщения
    filename: str
    content_type: str
    size: int
    content_id: str | None = None    # заполнено для inline-частей (multipart/related, referenced как cid:...)


@dataclasses.dataclass
class MessageDetail:
    uid: str
    subject: str
    from_name: str | None
    from_addr: str | None
    to_addrs: list[str]
    date: dt.datetime | None
    body_text: str | None
    body_html: str | None
    attachments: list[AttachmentPart]
    inline_images: dict[str, tuple[AttachmentPart, bytes]]  # content_id (без <>) -> (метаданные, байты)
    message_id: str | None = None   # заголовок Message-ID как есть (с <>) — для In-Reply-To/References ответа
    references: str | None = None   # заголовок References оригинала — цепочка, к которой добавляется ответ


# ---------------------------------------------------------------------------
# Разбор письма — общий для IMAP и POP3: обе реализации в итоге получают
# сырые байты целого письма и парсят их одной и той же функцией.
# ---------------------------------------------------------------------------

def decode_idn_address(addr: str | None) -> str:
    """Отображение адреса с раскодированным IDN-доменом: почтовые сервера
    отдают заголовки From/To в ASCII (punycode) для кириллических/юникодных
    доменов — "pravlenie@xn----dtbbg1boax0b.xn--p1ai" вместо
    "pravlenie@гм-восход.рф". Для показа человеку декодируем через
    стандартный кодек "idna"; сам адрес в модели/форме (то, что реально
    уходит на SMTP) не трогаем — используется только там, где строка идёт
    в текст, а не в атрибут формы (см. mailbox.py: _reply_prefill — "to" не
    декодируется, это реальный адрес получателя, а не подпись).
    Молча возвращает исходную строку, если декодировать не удалось (не
    punycode-домен, кривой ввод и т.п.) — не должно ронять показ письма."""
    if not addr or "@" not in addr:
        return addr or ""
    local, _, domain = addr.rpartition("@")
    try:
        decoded_domain = domain.encode("ascii").decode("idna")
    except (UnicodeError, LookupError):
        return addr
    return f"{local}@{decoded_domain}"


# Подряд идущие encoded-word (RFC 2047) — «=?UTF-8?B?…?= =?UTF-8?B?…?=».
_ENCODED_WORD = r"=\?[^?\s]+\?[BbQq]\?[^?\s]*\?="
_ENCODED_WORD_RUN_RE = re.compile(rf"{_ENCODED_WORD}(?:\s+{_ENCODED_WORD})+")


def _merge_encoded_words(value: str) -> str:
    """Склеивает подряд идущие encoded-word в одно. Рассылки режут длинное
    имя на куски, и парсер адресов email.policy.default оставляет пробел
    между ними («Технолог ии добра» вместо «Технологии добра»), а кусок,
    разрезанный посреди UTF-8-символа, превращает в «�». decode_header
    склеивает байты соседних кусков одной кодировки до декодирования —
    результат перекодируем обратно в одно encoded-word, чтобы дальше
    заголовок разбирался как обычно (запятые/кавычки в имени не мешают)."""
    def merge(match: re.Match) -> str:
        try:
            text = str(email.header.make_header(email.header.decode_header(match.group(0))))
        except (UnicodeError, LookupError, email.errors.HeaderParseError):
            return match.group(0)
        return "=?utf-8?b?" + base64.b64encode(text.encode("utf-8")).decode("ascii") + "?="

    return _ENCODED_WORD_RUN_RE.sub(merge, value)


def _header(msg: email.message.Message, name: str):
    """msg[name], но с склеенными encoded-word (см. _merge_encoded_words)."""
    for key, value in msg.raw_items():
        if key.lower() == name:
            unfolded = re.sub(r"\r?\n(?=[ \t])", "", value)
            return email.policy.default.header_factory(key, _merge_encoded_words(unfolded))
    return None


def _subject(msg: email.message.Message) -> str:
    return str(_header(msg, "subject") or "").strip() or "(без темы)"


def _address_from_header(msg: email.message.Message, header: str) -> tuple[str | None, str | None]:
    raw = _header(msg, header)
    if not raw:
        return None, None
    addresses = email.utils.getaddresses([str(raw)])
    if not addresses:
        return None, None
    name, addr = addresses[0]
    return (name or None), (addr or None)


def _addr_list_from_header(msg: email.message.Message, header: str) -> list[str]:
    raw = _header(msg, header)
    if not raw:
        return []
    return [addr for _name, addr in email.utils.getaddresses([str(raw)]) if addr]


def _parse_date(msg: email.message.Message) -> dt.datetime | None:
    raw = msg["date"]
    if not raw:
        return None
    try:
        parsed = email.utils.parsedate_to_datetime(str(raw))
    except (TypeError, ValueError):
        return None
    # В местное время сервера (как garage_map/backup_status): иначе в списке
    # время в поясе отправителя — письмо Ozon в 22:08 МСК показывалось «19:08»
    # и сортировка выглядела перепутанной. Без пояса в заголовке — как есть.
    return parsed.astimezone() if parsed.tzinfo else parsed


def _get_content(part: email.message.Message) -> str:
    """get_content() падает на некорректно объявленной/отсутствующей
    кодировке — тогда декодируем сырой payload вручную с заменой
    нечитаемых байт, лишь бы не ронять весь просмотр письма."""
    try:
        return part.get_content()
    except (UnicodeDecodeError, LookupError, KeyError):
        payload = part.get_payload(decode=True) or b""
        charset = part.get_content_charset() or "utf-8"
        try:
            return payload.decode(charset, errors="replace")
        except LookupError:
            return payload.decode("utf-8", errors="replace")


def _body_parts(msg: email.message.Message) -> tuple[object | None, object | None]:
    """(html_part, plain_part) — оба через get_body(), а не только "основной"
    body_part: у HTML-письма с multipart/alternative это два РАЗНЫХ объекта
    (html — то, что показываем; plain — текстовый fallback), и оба должны
    быть исключены из списка вложений ниже."""
    return msg.get_body(preferencelist=("html",)), msg.get_body(preferencelist=("plain",))


def _walk_non_body_parts(msg: email.message.Message):
    """Все конечные (не multipart) части письма, КРОМЕ самого тела
    (html/plain-альтернативы) — то есть вложения и inline-картинки, где бы
    они ни были вложены в дереве MIME.

    Важно: msg.iter_attachments() тут НЕ подходит — она не рекурсирует
    внутрь multipart/related, вложенного в multipart/alternative (типичная
    структура HTML-писем с inline-картинками: mixed( alternative(plain,
    related(html, image)), attachment )) — inline-картинка в такой
    структуре была бы молча потеряна. msg.walk() обходит дерево целиком,
    поэтому используется он, с явным исключением частей тела по identity."""
    html_part, plain_part = _body_parts(msg)
    body_ids = {id(p) for p in (html_part, plain_part) if p is not None}
    for part in msg.walk():
        if part.is_multipart() or id(part) in body_ids:
            continue
        yield part


def _extract_attachment(raw: bytes, index: int) -> tuple[AttachmentPart, bytes] | None:
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    i = 0
    for part in _walk_non_body_parts(msg):
        i += 1
        if i != index:
            continue
        filename = part.get_filename() or f"attachment-{i}"
        payload = part.get_payload(decode=True) or b""
        return AttachmentPart(
            index=i, filename=filename, content_type=part.get_content_type(), size=len(payload),
        ), payload
    return None


# Рассылки кладут HTML и в text/plain-альтернативу (или отдают HTML как
# text/plain вовсе) — тогда «Ответить» цитировал голую разметку. Признак —
# теги документа/вёрстки, которых в обычном тексте письма не бывает.
_HTML_IN_TEXT_RE = re.compile(r"<(?:!doctype|html|head|body|table|div|p|br|span|td)\b[^>]*>", re.IGNORECASE)


def _parse_message(uid: str, raw: bytes) -> MessageDetail:
    msg = email.message_from_bytes(raw, policy=email.policy.default)

    from_name, from_addr = _address_from_header(msg, "from")
    to_addrs = _addr_list_from_header(msg, "to")
    date = _parse_date(msg)

    html_part, plain_part = _body_parts(msg)
    body_html = _get_content(html_part) if html_part is not None else None
    body_text = _get_content(plain_part) if plain_part is not None else None
    if body_html is None and body_text is None:
        # Ни html, ни text/plain по преференции не нашлось (нестандартное
        # письмо) — берём что найдёт универсальный body_part как есть.
        body_part = msg.get_body(preferencelist=("html", "plain"))
        if body_part is not None:
            content = _get_content(body_part)
            if body_part.get_content_type() == "text/html":
                body_html = content
            else:
                body_text = content
    if body_text is not None and _HTML_IN_TEXT_RE.search(body_text):
        # Разметка в text/plain: показывать её надо как HTML, а «текстовой»
        # версии для цитаты у такого письма фактически нет.
        if body_html is None:
            body_html = body_text
        body_text = None

    attachments: list[AttachmentPart] = []
    inline_images: dict[str, tuple[AttachmentPart, bytes]] = {}
    index = 0
    for part in _walk_non_body_parts(msg):
        index += 1
        filename = part.get_filename() or f"attachment-{index}"
        content_type = part.get_content_type()
        payload = part.get_payload(decode=True) or b""
        content_id_raw = part.get("Content-ID")
        content_id = content_id_raw.strip("<>") if content_id_raw else None
        disposition = part.get_content_disposition()  # "inline" | "attachment" | None
        att = AttachmentPart(index=index, filename=filename, content_type=content_type, size=len(payload), content_id=content_id)
        if content_id and content_type.startswith("image/") and disposition != "attachment":
            inline_images[content_id] = (att, payload)
            continue  # inline-картинки подставляются в тело письма (см. mail_html.py), в списке вложений не дублируются
        attachments.append(att)

    subject = _subject(msg)

    return MessageDetail(
        uid=uid, subject=subject, from_name=from_name, from_addr=from_addr,
        to_addrs=to_addrs, date=date, body_text=body_text, body_html=body_html,
        attachments=attachments, inline_images=inline_images,
        message_id=str(msg.get("message-id", "")).strip() or None,
        references=" ".join(str(msg.get("references", "")).split()) or None,
    )


# ---------------------------------------------------------------------------
# Подключение — единственные точки, где вызываются классы стандартной
# библиотеки (imaplib/poplib/smtplib) — подменяются в тестах.
# ---------------------------------------------------------------------------

def _decrypted_password(settings: MailboxSettings) -> str:
    return crypto.decrypt(settings.password_encrypted) or ""


def _connection_error_message(exc: Exception) -> str:
    """UnicodeError (в т.ч. UnicodeEncodeError — ПОДКЛАСС ValueError) — если
    в логине/пароле есть нелатинские символы (например кириллический домен
    в адресе почты). imaplib/poplib/smtplib кодируют команды протокола в
    ASCII и падают с сырым UnicodeEncodeError — без этого except он бы
    проскочил мимо MailError и попал в общий обработчик форм
    (app/errors.py: _bad_form_input ловит ValueError НА УРОВНЕ ПРИЛОЖЕНИЯ),
    показывая пользователю бесполезное "проверьте правильность заполнения
    формы" вместо объяснения, что именно не так."""
    if isinstance(exc, UnicodeError):
        return (
            "логин или пароль содержат символы, которые нельзя передать по протоколу — "
            "используйте латиницу (для кириллического домена почты — его punycode-вариант, xn--...)"
        )
    return str(exc)


def _connect_imap(settings: MailboxSettings) -> imaplib.IMAP4:
    if not settings.incoming_host:
        raise MailError("IMAP: сервер не настроен")
    try:
        if settings.incoming_encryption == MailEncryption.SSL:
            conn = imaplib.IMAP4_SSL(settings.incoming_host, settings.incoming_port, timeout=CONNECT_TIMEOUT)
        else:
            conn = imaplib.IMAP4(settings.incoming_host, settings.incoming_port, timeout=CONNECT_TIMEOUT)
            if settings.incoming_encryption == MailEncryption.STARTTLS:
                conn.starttls()
        conn.login(settings.username or "", _decrypted_password(settings))
        return conn
    except (OSError, imaplib.IMAP4.error, UnicodeError) as exc:
        raise MailError(f"IMAP: {_connection_error_message(exc)}") from exc


def _connect_pop3(settings: MailboxSettings) -> poplib.POP3:
    if not settings.incoming_host:
        raise MailError("POP3: сервер не настроен")
    try:
        if settings.incoming_encryption == MailEncryption.SSL:
            conn = poplib.POP3_SSL(settings.incoming_host, settings.incoming_port, timeout=CONNECT_TIMEOUT)
        else:
            conn = poplib.POP3(settings.incoming_host, settings.incoming_port, timeout=CONNECT_TIMEOUT)
            if settings.incoming_encryption == MailEncryption.STARTTLS:
                conn.stls()
        conn.user(settings.username or "")
        conn.pass_(_decrypted_password(settings))
        return conn
    except (OSError, poplib.error_proto, UnicodeError) as exc:
        raise MailError(f"POP3: {_connection_error_message(exc)}") from exc


def _connect_smtp(settings: MailboxSettings) -> smtplib.SMTP:
    if not settings.smtp_host:
        raise MailError("SMTP: сервер не настроен")
    try:
        if settings.smtp_encryption == MailEncryption.SSL:
            conn = smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, timeout=CONNECT_TIMEOUT)
        else:
            conn = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=CONNECT_TIMEOUT)
            if settings.smtp_encryption == MailEncryption.STARTTLS:
                conn.starttls()
        conn.login(settings.username or "", _decrypted_password(settings))
        return conn
    except (OSError, smtplib.SMTPException, UnicodeError) as exc:
        raise MailError(f"SMTP: {_connection_error_message(exc)}") from exc


# ---------------------------------------------------------------------------
# Единый интерфейс чтения
# ---------------------------------------------------------------------------

# Три состояния письма, которые различает точка-индикатор в списке (см.
# mailbox/inbox.html) — упрощение относительно реальных независимых IMAP-
# флагов \Seen/\Flagged: "важное" в этом UI главенствует над прочитанностью
# (письмо, помеченное важным, показывается красным независимо от \Seen), а
# клик по точке всегда циклически переводит в СЛЕДУЮЩЕЕ из этих трёх
# состояний, не пытаясь угадать все 4 комбинации флагов.
STATE_UNREAD = "unread"
STATE_READ = "read"
STATE_IMPORTANT = "important"
MESSAGE_STATES = (STATE_UNREAD, STATE_READ, STATE_IMPORTANT)


class IncomingMailClient(abc.ABC):
    supports_folders: bool = False
    supports_flags: bool = False
    # Можно ли переключать статус письма (точка в списке, см.
    # mailbox/inbox.html) — для IMAP всегда True (совпадает с supports_flags,
    # свои настоящие флаги на сервере). Для POP3 — отдельно от supports_flags
    # (тот остаётся False, протокольно флагов нет вовсе): True, только если
    # СЕРВЕР поддерживает необязательное расширение UIDL (см.
    # Pop3MailClient.get_uidl_map) — тогда статус эмулируется в своей
    # таблице MailboxPop3MessageState, персонально для каждого пользователя
    # (в отличие от общих для всех IMAP-флагов). Известно только после
    # попытки реального запроса — по умолчанию False, list_messages()
    # POP3-реализации выставляет True при успехе.
    supports_message_state: bool = False

    def __enter__(self) -> "IncomingMailClient":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    @abc.abstractmethod
    def close(self) -> None: ...

    @abc.abstractmethod
    def list_messages(
        self, page: int, page_size: int = 25, folder: str = DEFAULT_FOLDER,
        search: str | None = None, sort: str = "date", sort_dir: str = "desc",
    ) -> MessagePage: ...

    @abc.abstractmethod
    def get_message(self, uid: str, folder: str = DEFAULT_FOLDER) -> MessageDetail: ...

    @abc.abstractmethod
    def get_attachment(self, uid: str, index: int, folder: str = DEFAULT_FOLDER) -> tuple[AttachmentPart, bytes]: ...

    @abc.abstractmethod
    def get_raw(self, uid: str, folder: str = DEFAULT_FOLDER) -> bytes:
        """Исходный текст письма (RFC 822) — для сохранения в .eml."""

    @abc.abstractmethod
    def delete_message(self, uid: str, folder: str = DEFAULT_FOLDER) -> None: ...

    def set_state(self, uid: str, state: str, folder: str = DEFAULT_FOLDER) -> None:
        """Прочитано/непрочитано/важное — по умолчанию не поддерживается
        (POP3: нет флагов вовсе, см. supports_flags), переопределено в
        ImapMailClient."""
        raise MailError("Изменение статуса письма не поддерживается этим протоколом")

    def move_message(self, uid: str, folder: str, target_folder: str) -> str | None:
        """Перемещение в другую папку (для «Корзины») — по умолчанию не
        поддерживается (POP3: папок нет вовсе), переопределено в ImapMailClient.
        Возвращает UID письма в целевой папке, если сервер его сообщил."""
        raise MailError("Перемещение писем между папками не поддерживается этим протоколом")

    def count_unread(self, folder: str = DEFAULT_FOLDER) -> int:
        """Число непрочитанных — дёшево (один SEARCH, без FETCH заголовков),
        см. scripts/poll_mailbox.py и mailbox.inbox(): используется и в
        cron-опросе, и опортунистически при заходе в веб-интерфейс (там
        соединение и так уже открыто). По умолчанию не поддерживается
        (POP3: нет флага "прочитано" вовсе, см. supports_flags),
        переопределено в ImapMailClient."""
        raise MailError("Подсчёт непрочитанных не поддерживается этим протоколом")


_FLAGS_RE = re.compile(rb"FLAGS \(([^)]*)\)")
# Эвристика "есть вложение" по BODYSTRUCTURE (см. list_messages ниже) — ищем
# буквально disposition-токен "attachment" в ответе FETCH, не разбирая
# структуру полностью (полноценный парсер вложенных списков BODYSTRUCTURE —
# заметно больше кода ради списка писем, где точность не критична, в
# отличие от _parse_message для открытого письма, который видит письмо
# целиком). Известное ограничение: письмо с вложением БЕЗ явного
# Content-Disposition: attachment (редко, но бывает у старых/автоматических
# отправителей) скрепку не покажет — как и _html_to_text, не претендует на
# 100% точность, только на пользу в типичном случае.
_ATTACHMENT_DISPOSITION_RE = re.compile(rb'"attachment"', re.IGNORECASE)


def _split_fetch_response(fdata) -> tuple[bytes, bytes | None]:
    """Ответ FETCH (FLAGS BODYSTRUCTURE BODY.PEEK[HEADER.FIELDS ...]) —
    в общую строку метаданных и байты заголовков. imaplib режет ответ по
    literal-блокам {n}: обычно это один кортеж (мета, заголовки), но если
    сервер передал literal'ом что-то внутри BODYSTRUCTURE (Beget так шлёт
    8-битное имя вложения — «Счет-оферта на заказ.pdf» от Ozon), кортежей
    несколько и первый — уже не заголовки. Заголовки — literal после
    «BODY[HEADER...]», остальное (флаги, «attachment») собираем в одну строку
    без содержимого прочих literal'ов — имя файла «attachment» не должно
    сработать как disposition."""
    meta_parts: list[bytes] = []
    header_bytes = None
    for part in fdata:
        if isinstance(part, tuple):
            meta, literal = part[0], part[1]
            meta_parts.append(meta)
            if header_bytes is None and re.search(rb"BODY\[HEADER[^\]]*\] \{\d+\}$", meta):
                header_bytes = literal
            else:
                meta_parts.append(b'""')  # literal внутри BODYSTRUCTURE (имя файла) — само содержимое не нужно
        elif isinstance(part, bytes):
            meta_parts.append(part)
    return b" ".join(meta_parts), header_bytes


class ImapMailClient(IncomingMailClient):
    supports_folders = True
    supports_flags = True
    supports_message_state = True

    def __init__(self, settings: MailboxSettings):
        self.settings = settings
        self.conn = _connect_imap(settings)
        self._selected_folder: str | None = None
        self._ensure_selected(DEFAULT_FOLDER)  # заодно проверка, что подключение реально работает, не только login

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass
        try:
            self.conn.logout()
        except Exception:
            pass

    def _ensure_selected(self, folder: str) -> None:
        """SELECT нужен один раз на папку за время жизни соединения — эта
        функция не даёт слать лишний SELECT, если предыдущая операция уже
        открыла ту же папку (список/письмо/вложение/удаление на одной
        странице обычно работают с одной и той же папкой)."""
        if self._selected_folder == folder:
            return
        try:
            typ, _data = self.conn.select(f'"{folder}"')
        except imaplib.IMAP4.error as exc:
            raise MailError(f"IMAP: не удалось открыть папку «{folder}»: {exc}") from exc
        if typ != "OK":
            raise MailError(f"IMAP: не удалось открыть папку «{folder}» — возможно, она не существует")
        self._selected_folder = folder

    def list_messages(
        self, page: int, page_size: int = 25, folder: str = DEFAULT_FOLDER,
        search: str | None = None, sort: str = "date", sort_dir: str = "desc",
    ) -> MessagePage:
        """Заголовки получаем для ВСЕХ писем папки, не только текущей
        страницы — поиск/сортировка (см. _filter_sort_paginate) применяются
        по всему набору уже на стороне приложения, значит и общее число
        "прошедших фильтр" писем для пагинации не узнать раньше, чем
        получены заголовки всех. Для маленького ящика правления это
        приемлемо (см. комментарий у SORT_FIELDS)."""
        self._ensure_selected(folder)
        try:
            typ, data = self.conn.uid("search", None, "ALL")
        except imaplib.IMAP4.error as exc:
            raise MailError(f"IMAP SEARCH: {exc}") from exc
        if typ != "OK":
            raise MailError("IMAP: не удалось получить список писем")

        uid_bytes = data[0].split() if data and data[0] else []
        uid_bytes = list(reversed(uid_bytes))  # новые первыми (UID растут по мере поступления) — базовый порядок и тай-брейк при сортировке

        messages = [m for m in (self._fetch_summary(uid) for uid in uid_bytes) if m is not None]
        return _filter_sort_paginate(messages, page, page_size, search, sort, sort_dir)

    def _fetch_summary(self, uid: bytes) -> MessageSummary | None:
        """Заголовки одного письма для списка — BODY.PEEK, чтобы сам просмотр
        списка (и cron-опрос новых писем) не помечал письмо прочитанным."""
        try:
            typ, fdata = self.conn.uid("fetch", uid, "(FLAGS BODYSTRUCTURE BODY.PEEK[HEADER.FIELDS (SUBJECT FROM TO DATE)])")
        except imaplib.IMAP4.error as exc:
            raise MailError(f"IMAP FETCH: {exc}") from exc
        if typ != "OK" or not fdata or not isinstance(fdata[0], tuple):
            return None
        meta_line, header_bytes = _split_fetch_response(fdata)
        if header_bytes is None:
            return None
        flags_match = _FLAGS_RE.search(meta_line)
        flags = flags_match.group(1).split() if flags_match else []
        msg = email.message_from_bytes(header_bytes, policy=email.policy.default)
        from_name, from_addr = _address_from_header(msg, "from")
        to_addrs = _addr_list_from_header(msg, "to")
        return MessageSummary(
            uid=uid.decode(), subject=_subject(msg),
            from_name=from_name, from_addr=from_addr, to_addr=(to_addrs[0] if to_addrs else None),
            date=_parse_date(msg), seen=b"\\Seen" in flags, flagged=b"\\Flagged" in flags,
            has_attachments=bool(_ATTACHMENT_DISPOSITION_RE.search(meta_line)),
        )

    def message_summaries(self, uids, folder: str = DEFAULT_FOLDER) -> list[MessageSummary]:
        """Заголовки конкретных писем по UID — для уведомления о новых
        письмах (mailbox.refresh_unread_counts), без выборки всей папки."""
        self._ensure_selected(folder)
        return [m for m in (self._fetch_summary(str(uid).encode()) for uid in uids) if m is not None]

    def _fetch_raw(self, uid: str, folder: str) -> bytes:
        self._ensure_selected(folder)
        try:
            typ, data = self.conn.uid("fetch", uid.encode(), "(RFC822)")
        except imaplib.IMAP4.error as exc:
            raise MailError(f"IMAP FETCH: {exc}") from exc
        if typ != "OK" or not data or not isinstance(data[0], tuple):
            raise MailError("Письмо не найдено — возможно, было удалено на сервере")
        return data[0][1]

    def get_message(self, uid: str, folder: str = DEFAULT_FOLDER) -> MessageDetail:
        return _parse_message(uid, self._fetch_raw(uid, folder))

    def get_raw(self, uid: str, folder: str = DEFAULT_FOLDER) -> bytes:
        """BODY.PEEK — сохранение в .eml и разбор счетов из писем
        (app/mail_invoices.py) не помечают письмо прочитанным."""
        self._ensure_selected(folder)
        try:
            typ, data = self.conn.uid("fetch", uid.encode(), "(BODY.PEEK[])")
        except imaplib.IMAP4.error as exc:
            raise MailError(f"IMAP FETCH: {exc}") from exc
        if typ != "OK" or not data or not isinstance(data[0], tuple):
            raise MailError("Письмо не найдено — возможно, было удалено на сервере")
        return data[0][1]

    def get_attachment(self, uid: str, index: int, folder: str = DEFAULT_FOLDER) -> tuple[AttachmentPart, bytes]:
        result = _extract_attachment(self._fetch_raw(uid, folder), index)
        if result is None:
            raise MailError("Вложение не найдено")
        return result

    def delete_message(self, uid: str, folder: str = DEFAULT_FOLDER) -> None:
        self._ensure_selected(folder)
        try:
            typ, _data = self.conn.uid("store", uid.encode(), "+FLAGS", "(\\Deleted)")
            if typ != "OK":
                raise MailError("IMAP: не удалось пометить письмо к удалению")
            self.conn.expunge()
        except imaplib.IMAP4.error as exc:
            raise MailError(f"IMAP: {exc}") from exc

    def set_state(self, uid: str, state: str, folder: str = DEFAULT_FOLDER) -> None:
        """Устанавливает ТОЧНОЕ целевое состояние (не переключает
        относительно текущего) — см. MESSAGE_STATES: "unread" снимает оба
        флага, "read" снимает \\Flagged и ставит \\Seen, "important" только
        добавляет \\Flagged, не трогая \\Seen (чтобы прочитанное важное
        письмо, отмеченное важным без предварительного прочтения через этот
        же UI, не считалось прочитанным без явного действия правления)."""
        self._ensure_selected(folder)
        if state not in MESSAGE_STATES:
            raise MailError(f"IMAP: неизвестное состояние письма «{state}»")

        def store(store_cmd: str, flags: str) -> None:
            typ, _data = self.conn.uid("store", uid.encode(), store_cmd, flags)
            if typ != "OK":
                raise MailError("IMAP: не удалось изменить статус письма")

        try:
            if state == STATE_UNREAD:
                store("-FLAGS", "(\\Seen \\Flagged)")
            elif state == STATE_READ:
                store("-FLAGS", "(\\Flagged)")
                store("+FLAGS", "(\\Seen)")
            else:
                store("+FLAGS", "(\\Flagged)")
        except imaplib.IMAP4.error as exc:
            raise MailError(f"IMAP: {exc}") from exc

    def move_message(self, uid: str, folder: str, target_folder: str) -> str | None:
        """COPY в целевую папку (создавая её при отсутствии — как в
        _save_to_sent_folder) + пометка оригинала к удалению — обычной IMAP
        MOVE не пользуемся, чтобы не зависеть от необязательного расширения
        протокола (RFC 6851), COPY+STORE+EXPUNGE поддерживает любой сервер.

        Возвращает UID копии в целевой папке из ответа COPYUID (расширение
        UIDPLUS, RFC 4315 — есть у Dovecot и большинства серверов), иначе
        None — для ссылки на письмо в корзине из журнала."""
        self._ensure_selected(folder)
        try:
            self._pop_copyuid()  # не спутать с ответом прошлой команды
            typ, _data = self.conn.uid("copy", uid.encode(), f'"{target_folder}"')
            if typ != "OK":
                self.conn.create(f'"{target_folder}"')
                typ, _data = self.conn.uid("copy", uid.encode(), f'"{target_folder}"')
                if typ != "OK":
                    raise MailError(f"IMAP: не удалось скопировать письмо в «{target_folder}»")
            new_uid = self._pop_copyuid()
            typ, _data = self.conn.uid("store", uid.encode(), "+FLAGS", "(\\Deleted)")
            if typ != "OK":
                raise MailError("IMAP: не удалось пометить письмо к удалению")
            self.conn.expunge()
        except imaplib.IMAP4.error as exc:
            raise MailError(f"IMAP: {exc}") from exc
        return new_uid

    def _pop_copyuid(self) -> str | None:
        """«[COPYUID <uidvalidity> <старые> <новые>]» из ответа на COPY —
        imaplib складывает коды ответа в untagged_responses."""
        response = getattr(self.conn, "response", None)
        if response is None:
            return None
        _code, data = response("COPYUID")
        for item in reversed(data or []):
            if not item:
                continue
            parts = (item.decode() if isinstance(item, bytes) else str(item)).split()
            if len(parts) == 3 and parts[2].isdigit():
                return parts[2]
        return None

    def count_unread(self, folder: str = DEFAULT_FOLDER) -> int:
        return len(self.search_uids("UNSEEN", folder))

    def search_uids(self, criterion: str = "ALL", folder: str = DEFAULT_FOLDER) -> set[str]:
        """UID писем папки по критерию SEARCH ("ALL"/"UNSEEN") — один запрос,
        без заголовков."""
        self._ensure_selected(folder)
        try:
            typ, data = self.conn.uid("search", None, criterion)
        except imaplib.IMAP4.error as exc:
            raise MailError(f"IMAP SEARCH: {exc}") from exc
        if typ != "OK":
            raise MailError("IMAP: не удалось получить список писем")
        return {uid.decode() for uid in data[0].split()} if data and data[0] else set()


class Pop3MailClient(IncomingMailClient):
    supports_folders = False
    supports_flags = False

    def __init__(self, settings: MailboxSettings):
        self.settings = settings
        self.conn = _connect_pop3(settings)
        self._supports_top = True
        self._supports_uidl = True  # см. get_uidl_map — необязательное расширение (RFC 1939)

    def close(self) -> None:
        # DELE (см. delete_message) помечает письмо к удалению, но реально
        # удаляет только успешный QUIT в этой же сессии (RFC 1939) — именно
        # поэтому close() здесь ровно один раз за время жизни клиента.
        try:
            self.conn.quit()
        except Exception:
            pass

    def _check_folder(self, folder: str) -> None:
        if folder != DEFAULT_FOLDER:
            raise MailError("POP3: папки не поддерживаются протоколом — доступен только единственный ящик")

    def _fetch_raw(self, num: int) -> bytes:
        try:
            _resp, lines, _octets = self.conn.retr(num)
        except poplib.error_proto as exc:
            raise MailError(f"POP3 RETR: {exc}") from exc
        return b"\r\n".join(lines)

    def get_uidl_map(self) -> dict[int, str] | None:
        """{номер письма в ТЕКУЩЕЙ сессии -> UIDL} — один запрос на весь
        ящик (в отличие от TOP/RETR ниже, по одному на письмо). UIDL
        (RFC 1939) — устойчивый идентификатор письма, не меняется, пока
        письмо не удалено с сервера, в отличие от номера (сдвигается при
        удалении других писем) — на нём строится эмуляция "прочитано"/
        "важное" для POP3 (см. app/mailbox.py, app/models.py:
        MailboxPop3MessageState). None — сервер не поддерживает UIDL
        (необязательное расширение), эмуляция для этого соединения
        недоступна."""
        if not self._supports_uidl:
            return None
        try:
            _resp, lines, _octets = self.conn.uidl()
        except poplib.error_proto:
            self._supports_uidl = False
            return None
        result: dict[int, str] = {}
        for line in lines:
            num_str, _sep, uidl = line.decode().partition(" ")
            result[int(num_str)] = uidl
        return result

    def list_current_uidls(self, folder: str = DEFAULT_FOLDER) -> set[str] | None:
        """Только текущий набор UIDL — без заголовков писем, для дешёвого
        подсчёта непрочитанных (см. app/mailbox.py: inbox(),
        scripts/poll_mailbox.py) без похода TOP/RETR по каждому письму."""
        self._check_folder(folder)
        uidl_map = self.get_uidl_map()
        return set(uidl_map.values()) if uidl_map is not None else None

    def list_messages(
        self, page: int, page_size: int = 25, folder: str = DEFAULT_FOLDER,
        search: str | None = None, sort: str = "date", sort_dir: str = "desc",
    ) -> MessagePage:
        """Заголовки — для ВСЕХ писем ящика, не только страницы, по той же
        причине, что и в ImapMailClient.list_messages (см. там и комментарий
        у SORT_FIELDS): поиск/сортировка иначе не построить."""
        self._check_folder(folder)
        try:
            count, _size = self.conn.stat()
        except poplib.error_proto as exc:
            raise MailError(f"POP3 STAT: {exc}") from exc

        numbers = list(range(count, 0, -1))  # новые первыми (обычно совпадает с порядком поступления) — базовый порядок и тай-брейк при сортировке

        uidl_map = self.get_uidl_map()
        self.supports_message_state = uidl_map is not None

        messages = [self._fetch_summary(num, uidl_map.get(num) if uidl_map else None) for num in numbers]
        return _filter_sort_paginate(messages, page, page_size, search, sort, sort_dir)

    def _fetch_summary(self, num: int, uidl: str | None) -> MessageSummary:
        header_bytes = None
        if self._supports_top:
            try:
                _resp, lines, _octets = self.conn.top(num, 0)
                header_bytes = b"\r\n".join(lines)
            except poplib.error_proto:
                self._supports_top = False  # сервер не поддерживает TOP — дальше сразу RETR
        if header_bytes is None:
            header_bytes = self._fetch_raw(num)
        msg = email.message_from_bytes(header_bytes, policy=email.policy.default)
        from_name, from_addr = _address_from_header(msg, "from")
        to_addrs = _addr_list_from_header(msg, "to")
        return MessageSummary(
            uid=str(num), subject=_subject(msg),
            from_name=from_name, from_addr=from_addr, to_addr=(to_addrs[0] if to_addrs else None),
            date=_parse_date(msg), seen=None, flagged=None, has_attachments=None, uidl=uidl,
        )

    def message_summaries(self, uidls, folder: str = DEFAULT_FOLDER) -> list[MessageSummary]:
        """Заголовки конкретных писем по UIDL — для уведомления о новых
        письмах (mailbox.refresh_unread_counts)."""
        self._check_folder(folder)
        num_by_uidl = {uidl: num for num, uidl in (self.get_uidl_map() or {}).items()}
        return [self._fetch_summary(num_by_uidl[uidl], uidl) for uidl in uidls if uidl in num_by_uidl]

    def get_message(self, uid: str, folder: str = DEFAULT_FOLDER) -> MessageDetail:
        self._check_folder(folder)
        return _parse_message(uid, self._fetch_raw(int(uid)))

    def get_raw(self, uid: str, folder: str = DEFAULT_FOLDER) -> bytes:
        self._check_folder(folder)
        return self._fetch_raw(int(uid))

    def get_attachment(self, uid: str, index: int, folder: str = DEFAULT_FOLDER) -> tuple[AttachmentPart, bytes]:
        self._check_folder(folder)
        result = _extract_attachment(self._fetch_raw(int(uid)), index)
        if result is None:
            raise MailError("Вложение не найдено")
        return result

    def delete_message(self, uid: str, folder: str = DEFAULT_FOLDER) -> None:
        self._check_folder(folder)
        try:
            self.conn.dele(int(uid))
        except poplib.error_proto as exc:
            raise MailError(f"POP3 DELE: {exc}") from exc


def get_incoming_client(settings: MailboxSettings) -> IncomingMailClient:
    if settings.incoming_protocol == MailProtocol.POP3:
        return Pop3MailClient(settings)
    return ImapMailClient(settings)


# Проверка подключения (кнопка в настройках) — пошагово, app/mail_diagnostics.py.


# ---------------------------------------------------------------------------
# Отправка
# ---------------------------------------------------------------------------

def _save_to_sent_folder(settings: MailboxSettings, raw: bytes) -> None:
    """SMTP сам не сохраняет копию отправленного письма никуда (это не его
    задача — сохранением в "Отправленные" в обычном почтовом клиенте
    занимается IMAP APPEND отдельным запросом после успешной отправки).
    Только для IMAP (POP3 не пишущий протокол, папок у него нет вовсе) и
    только если председатель указал имя папки в настройках.

    Best-effort: ошибка здесь НЕ должна ронять всю отправку — письмо уже
    реально ушло получателю к этому моменту, отсутствие копии в
    "Отправленные" — второстепенная проблема, не повод показывать
    пользователю "не удалось отправить письмо"."""
    if settings.incoming_protocol != MailProtocol.IMAP or not settings.sent_folder:
        return
    try:
        conn = _connect_imap(settings)
    except MailError:
        return
    try:
        folder = settings.sent_folder
        typ, _data = conn.append(f'"{folder}"', "(\\Seen)", None, raw)
        if typ != "OK":
            # Папки ещё нет — создаём и пробуем ещё раз один раз.
            conn.create(f'"{folder}"')
            conn.append(f'"{folder}"', "(\\Seen)", None, raw)
    except Exception:
        pass
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def send_message(
    settings: MailboxSettings,
    to_addrs: list[str],
    subject: str,
    body_text: str,
    body_html: str | None = None,
    attachments: list[tuple[str, str, bytes]] | None = None,
    in_reply_to: str | None = None,
    references: str | None = None,
) -> None:
    """attachments — список (filename, content_type, data). Поднимает MailError.
    in_reply_to/references — для ответа (RFC 5322 3.6.4): почтовый клиент
    получателя по ним ставит письмо в ту же цепочку, что и оригинал.

    body_html — отрендеренная разметка тулбара формы письма (см. mailbox.py:
    compose, app/news_format.py: render_html, тот же приём, что и у
    новостей/вики). set_content()+add_alternative() после него — стандартный
    способ EmailMessage собрать multipart/alternative (текст — fallback для
    клиентов без HTML, html — то, что покажет обычный почтовый клиент)."""
    msg = EmailMessage()
    from_addr = settings.username or ""
    msg["From"] = email.utils.formataddr((settings.from_name or "", from_addr))
    msg["To"] = ", ".join(to_addrs)
    msg["Subject"] = subject
    msg["Date"] = email.utils.formatdate(localtime=True)
    msg["Message-ID"] = email.utils.make_msgid()
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
    if references:
        msg["References"] = references
    msg.set_content(body_text)
    if body_html:
        msg.add_alternative(body_html, subtype="html")

    for filename, content_type, data in (attachments or []):
        maintype, _sep, subtype = (content_type or "application/octet-stream").partition("/")
        msg.add_attachment(data, maintype=maintype or "application", subtype=subtype or "octet-stream", filename=filename)

    conn = _connect_smtp(settings)
    try:
        conn.send_message(msg)
    except (smtplib.SMTPException, UnicodeError) as exc:
        raise MailError(f"SMTP: {_connection_error_message(exc)}") from exc
    finally:
        try:
            conn.quit()
        except Exception:
            pass

    _save_to_sent_folder(settings, msg.as_bytes())
