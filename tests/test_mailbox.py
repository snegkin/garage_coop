"""
Тесты роутов почты правления (app/mailbox.py) — через тестовый Flask-клиент,
с замоканными _connect_imap/_connect_smtp (см. tests/test_mail_client.py —
там же сама протокольная логика). Покрывает права доступа (BOARD читает и
пишет, CHAIRMAN настраивает), обработку ошибок подключения (не 500, флеш +
last_error), паттерн «пустой пароль — не менять», аудит (settings_save/
message_sent пишутся, неудачные попытки и test-connection — нет), и то,
что почта правления не создаёт побочных денежных сущностей.
"""
import base64
import io
import json
import re
from email.message import EmailMessage
import email.policy

from app import database, mail_client, mail_diagnostics, notifications
from app.mailbox import refresh_unread_counts
from app.models import RoleEnum, MailboxSettings, MailProtocol, MailEncryption, AuditLog, Charge, Expense, MailboxPop3MessageState, User
from app.bank_api import crypto

from tests.conftest import make_person, make_user, login


def _make_board(db, username="board1"):
    person = make_person(db, full_name="Board One")
    user = make_user(db, username, "pass1234", role=RoleEnum.BOARD, person=person)
    db.commit()
    return user


def _make_chairman(db, username="chair1"):
    person = make_person(db, full_name="Chairman One")
    make_user(db, username, "pass1234", role=RoleEnum.CHAIRMAN, person=person, is_admin=True)
    db.commit()


def _make_member(db, username="member1"):
    person = make_person(db, full_name="Member One")
    user = make_user(db, username, "pass1234", role=RoleEnum.MEMBER, person=person)
    db.commit()
    return user


def _make_settings(db, **overrides):
    defaults = dict(
        incoming_protocol=MailProtocol.IMAP, incoming_host="imap.example.com", incoming_port=993,
        incoming_encryption=MailEncryption.SSL, smtp_host="smtp.example.com", smtp_port=587,
        smtp_encryption=MailEncryption.STARTTLS, username="pravlenie@example.com",
        password_encrypted=crypto.encrypt("secret123"), from_name="Правление ГСК",
    )
    defaults.update(overrides)
    settings = MailboxSettings(**defaults)
    db.add(settings)
    db.commit()
    return settings


def _test_email(subject="Тестовое письмо", with_attachment=True):
    msg = EmailMessage(policy=email.policy.default)
    msg["Subject"] = subject
    msg["From"] = "Отправитель <sender@example.com>"
    msg["To"] = "pravlenie@example.com"
    msg["Date"] = "Fri, 04 Sep 2026 12:00:00 +0300"
    msg.set_content("Текст письма")
    if with_attachment:
        msg.add_attachment(b"pdf-bytes", maintype="application", subtype="pdf", filename="act.pdf")
    return msg


class FakeImapConn:
    """messages — письма папки INBOX (uid -> raw), folders — доп. папки
    вида {"Sent": {uid: raw}} для проверки вкладки «Отправленные»/APPEND."""

    def __init__(self, messages, folders=None):
        self.mailboxes = {"INBOX": dict(messages)}
        if folders:
            self.mailboxes.update({name: dict(msgs) for name, msgs in folders.items()})
        self.selected = None
        self.expunged = False
        self.appended = []  # [(folder, raw_bytes)]
        self.flags: dict[int, set[str]] = {}  # uid -> \Seen/\Flagged/... (не разделено по папкам — тестам достаточно)
        self.has_attachment: dict[int, bool] = {}  # uid -> есть ли "attachment" в BODYSTRUCTURE

    def login(self, user, password):
        return ("OK", [b""])

    def select(self, folder):
        self.selected = folder.strip('"')
        return ("OK", [b"1"])

    def uid(self, command, *args):
        current = self.mailboxes.get(self.selected, {})
        if command == "search":
            criteria = args[-1] if args else "ALL"
            if criteria == "UNSEEN":
                matching = [u for u in current if "\\Seen" not in self.flags.get(u, set())]
            else:
                matching = list(current)
            uids = " ".join(str(u) for u in sorted(matching)).encode()
            return ("OK", [uids])
        if command == "fetch":
            uid = int(args[0].decode() if isinstance(args[0], bytes) else args[0])
            spec = args[1] if len(args) > 1 else ""
            raw = current.get(uid)
            if raw is None:
                return ("NO", [None])
            if "RFC822" in spec:
                return ("OK", [(f"{uid} (UID {uid} RFC822 {{{len(raw)}}}".encode(), raw)])
            flags_str = " ".join(sorted(self.flags.get(uid, set())))
            bodystructure = '("attachment")' if self.has_attachment.get(uid) else "()"
            meta = f"{uid} (UID {uid} FLAGS ({flags_str}) BODYSTRUCTURE {bodystructure} BODY[HEADER.FIELDS (SUBJECT FROM TO DATE)] {{999}}".encode()
            return ("OK", [(meta, raw)])
        if command == "store":
            uid = int(args[0].decode() if isinstance(args[0], bytes) else args[0])
            mode = args[1] if len(args) > 1 else "+FLAGS"
            flag_names = re.findall(r"\\\w+", args[2]) if len(args) > 2 else []
            bucket = self.flags.setdefault(uid, set())
            if mode == "+FLAGS":
                bucket.update(flag_names)
            elif mode == "-FLAGS":
                bucket.difference_update(flag_names)
            if "\\Deleted" in bucket:
                current.pop(uid, None)
            return ("OK", [b""])
        if command == "copy":
            uid = int(args[0].decode() if isinstance(args[0], bytes) else args[0])
            name = args[1].strip('"')
            raw = current.get(uid)
            if raw is None:
                return ("NO", [None])
            target = self.mailboxes.setdefault(name, {})
            next_uid = (max(target) + 1) if target else 1
            target[next_uid] = raw
            self.copyuid = f"1 {uid} {next_uid}".encode()  # как у сервера с UIDPLUS
            return ("OK", [b""])
        return ("NO", [None])

    def response(self, code):
        if code == "COPYUID":
            value, self.copyuid = getattr(self, "copyuid", None), None
            return (code, [value])
        return (code, [None])

    def expunge(self):
        self.expunged = True
        return ("OK", [b""])

    def append(self, mailbox, flags, date_time, message):
        name = mailbox.strip('"')
        self.mailboxes.setdefault(name, {})
        self.appended.append((name, message))
        return ("OK", [b""])

    def create(self, mailbox):
        self.mailboxes.setdefault(mailbox.strip('"'), {})
        return ("OK", [b""])

    def close(self):
        return ("OK", [b""])

    def logout(self):
        return ("BYE", [b""])


class FakeSmtpConn:
    def __init__(self):
        self.sent = []

    def send_message(self, msg):
        self.sent.append(msg)

    def quit(self):
        pass


def _mock_imap(monkeypatch, messages, folders=None):
    fake = FakeImapConn(messages, folders=folders)
    monkeypatch.setattr(mail_client, "_connect_imap", lambda settings: fake)
    return fake


def _mock_smtp(monkeypatch):
    fake = FakeSmtpConn()
    monkeypatch.setattr(mail_client, "_connect_smtp", lambda settings: fake)
    return fake


class FakePop3Conn:
    """messages — список сырых писем (индекс 0 -> номер 1), uidls — их
    UIDL в том же порядке (по умолчанию "uidl-<num>") — см.
    tests/test_mail_client.py:FakePop3Conn, тот же двойник, но здесь ещё
    нужен для сквозных тестов эмуляции статуса (app/mailbox.py)."""

    def __init__(self, messages, uidls=None, supports_uidl=True):
        self.messages = messages
        self._uidls = uidls
        self._supports_uidl = supports_uidl

    def user(self, name):
        pass

    def pass_(self, password):
        pass

    def stat(self):
        return (len(self.messages), 0)

    def top(self, num, lines):
        raw = self.messages[num - 1]
        return (b"+OK", raw.split(b"\r\n"), len(raw))

    def retr(self, num):
        raw = self.messages[num - 1]
        return (b"+OK", raw.split(b"\r\n"), len(raw))

    def uidl(self):
        if not self._supports_uidl:
            import poplib
            raise poplib.error_proto("ERR unsupported")
        lines = []
        for i in range(len(self.messages)):
            num = i + 1
            uidl = self._uidls[i] if self._uidls else f"uidl-{num}"
            lines.append(f"{num} {uidl}".encode())
        return (b"+OK", lines, 0)

    def dele(self, num):
        pass

    def quit(self):
        pass


def _mock_pop3(monkeypatch, messages, uidls=None, supports_uidl=True):
    fake = FakePop3Conn(messages, uidls=uidls, supports_uidl=supports_uidl)
    monkeypatch.setattr(mail_client, "_connect_pop3", lambda settings: fake)
    return fake


# ---------------------------------------------------------------------------
# Права доступа
# ---------------------------------------------------------------------------

def test_member_is_redirected_from_all_routes(db, client):
    """roles_required редиректит с флеш-сообщением, а не отдаёт 403 — см.
    app/auth.py:roles_required."""
    _make_member(db)
    _make_settings(db)
    login(client, "member1", "pass1234")

    for resp in (
        client.get("/mailbox/", follow_redirects=True),
        client.get("/mailbox/compose", follow_redirects=True),
        client.post("/mailbox/settings", data={}, follow_redirects=True),
    ):
        assert resp.status_code == 200
        assert "Недостаточно прав" in resp.get_data(as_text=True)


def test_board_can_read_and_compose_but_not_change_settings(db, client, monkeypatch):
    _make_board(db)
    _make_settings(db)
    _mock_imap(monkeypatch, {1: _test_email().as_bytes()})
    login(client, "board1", "pass1234")

    assert client.get("/mailbox/").status_code == 200
    assert client.get("/mailbox/compose").status_code == 200

    resp = client.post("/mailbox/settings", data={"incoming_host": "hacked.example.com"}, follow_redirects=True)
    assert "Недостаточно прав" in resp.get_data(as_text=True)
    db.expire_all()
    settings = db.query(MailboxSettings).first()
    assert settings.incoming_host == "imap.example.com"  # не изменилось


def test_chairman_can_save_settings(db, client):
    _make_chairman(db)
    _make_settings(db)
    login(client, "chair1", "pass1234")

    resp = client.post("/mailbox/settings", data={
        "incoming_protocol": "imap", "incoming_host": "imap.new.com", "incoming_port": "993",
        "incoming_encryption": "ssl", "smtp_host": "smtp.new.com", "smtp_port": "587",
        "smtp_encryption": "starttls", "username": "pravlenie@example.com", "password": "",
        "from_name": "Правление",
    }, follow_redirects=True)
    assert "Настройки почты сохранены" in resp.get_data(as_text=True)

    db.expire_all()
    settings = db.query(MailboxSettings).first()
    assert settings.incoming_host == "imap.new.com"


_SETTINGS_FORM = {
    "incoming_protocol": "imap", "incoming_host": "imap.example.com", "incoming_port": "993",
    "incoming_encryption": "ssl", "smtp_host": "smtp.example.com", "smtp_port": "587",
    "smtp_encryption": "starttls", "username": "pravlenie@example.com", "password": "",
}


def test_changing_account_resets_known_message_ids(db, client):
    """Переезд на другой ящик: UID там свои, без сброса ближайший опрос
    принял бы всю перенесённую историю за новые письма."""
    _make_chairman(db)
    settings = _make_settings(db)
    settings.known_message_ids = '["1", "2"]'
    settings.unread_count = 5
    db.commit()
    login(client, "chair1", "pass1234")

    client.post("/mailbox/settings", data={**_SETTINGS_FORM, "username": "pravlenie@new.example.com"})

    db.expire_all()
    settings = db.query(MailboxSettings).first()
    assert settings.known_message_ids is None
    assert settings.unread_count == 0


def test_other_settings_change_keeps_known_message_ids(db, client):
    _make_chairman(db)
    settings = _make_settings(db)
    settings.known_message_ids = '["1", "2"]'
    db.commit()
    login(client, "chair1", "pass1234")

    client.post("/mailbox/settings", data={**_SETTINGS_FORM, "from_name": "Правление ГК"})

    db.expire_all()
    settings = db.query(MailboxSettings).first()
    assert settings.known_message_ids == '["1", "2"]'


def test_chairman_can_clear_sent_folder(db, client):
    """Очистка поля через форму — это UPDATE уже существующей записи, не
    INSERT, поэтому column-level default модели ("Sent") не подставляется
    обратно (в отличие от прямого конструирования MailboxSettings(sent_folder=None)
    в тестах — см. test_sent_tab_hidden_without_sent_folder_configured)."""
    _make_chairman(db)
    _make_settings(db, sent_folder="Sent")
    login(client, "chair1", "pass1234")

    client.post("/mailbox/settings", data={
        "incoming_protocol": "imap", "incoming_host": "imap.example.com", "incoming_port": "993",
        "incoming_encryption": "ssl", "smtp_host": "smtp.example.com", "smtp_port": "587",
        "smtp_encryption": "starttls", "username": "pravlenie@example.com", "password": "",
        "sent_folder": "",
    }, follow_redirects=True)

    db.expire_all()
    settings = db.query(MailboxSettings).first()
    assert settings.sent_folder is None


# ---------------------------------------------------------------------------
# Пустой пароль — не менять
# ---------------------------------------------------------------------------

def test_empty_password_does_not_clear_existing_secret(db, client):
    _make_chairman(db)
    settings = _make_settings(db)
    original_encrypted = settings.password_encrypted
    login(client, "chair1", "pass1234")

    client.post("/mailbox/settings", data={
        "incoming_protocol": "imap", "incoming_host": "imap.example.com", "incoming_port": "993",
        "incoming_encryption": "ssl", "smtp_host": "smtp.example.com", "smtp_port": "587",
        "smtp_encryption": "starttls", "username": "pravlenie@example.com", "password": "",
    }, follow_redirects=True)

    db.expire_all()
    settings = db.query(MailboxSettings).first()
    assert settings.password_encrypted == original_encrypted
    assert crypto.decrypt(settings.password_encrypted) == "secret123"


def test_nonempty_password_replaces_secret(db, client):
    _make_chairman(db)
    _make_settings(db)
    login(client, "chair1", "pass1234")

    client.post("/mailbox/settings", data={
        "incoming_protocol": "imap", "incoming_host": "imap.example.com", "incoming_port": "993",
        "incoming_encryption": "ssl", "smtp_host": "smtp.example.com", "smtp_port": "587",
        "smtp_encryption": "starttls", "username": "pravlenie@example.com", "password": "newpass456",
    }, follow_redirects=True)

    db.expire_all()
    settings = db.query(MailboxSettings).first()
    assert crypto.decrypt(settings.password_encrypted) == "newpass456"


# ---------------------------------------------------------------------------
# Просмотр/вложения
# ---------------------------------------------------------------------------

def test_inbox_lists_messages(db, client, monkeypatch):
    _make_board(db)
    _make_settings(db)
    _mock_imap(monkeypatch, {1: _test_email(subject="Уникальная тема 42").as_bytes()})
    login(client, "board1", "pass1234")

    resp = client.get("/mailbox/")
    assert resp.status_code == 200
    assert "Уникальная тема 42" in resp.get_data(as_text=True)


# ---------------------------------------------------------------------------
# Кэш «непрочитано» для бейджа в шапке (app/__init__.py: mailbox_unread_count)
# ---------------------------------------------------------------------------

def test_visiting_inbox_refreshes_unread_count_cache(db, client, monkeypatch):
    """Открытие "Входящих" (IMAP) опортунистически освежает
    MailboxSettings.unread_count — тот же кэш, что обновляет
    scripts/poll_mailbox.py, см. mailbox.inbox()."""
    _make_board(db)
    settings = _make_settings(db, unread_count=0)
    fake = _mock_imap(monkeypatch, {1: _test_email().as_bytes(), 2: _test_email().as_bytes()})
    fake.flags[1] = {"\\Seen"}  # письмо 2 остаётся непрочитанным
    login(client, "board1", "pass1234")

    client.get("/mailbox/")

    db.expire_all()
    settings = db.query(MailboxSettings).first()
    assert settings.unread_count == 1


def test_opening_message_clears_it_from_unread_badge(db, client, monkeypatch):
    """Прочитанное письмо уходит из бейджа сразу, а не на следующем прогоне cron."""
    _make_board(db)
    _make_settings(db, unread_count=1)
    fake = _mock_imap(monkeypatch, {1: _test_email().as_bytes()})
    original_uid = fake.uid

    def uid_marking_seen(command, *args):
        # Как настоящий IMAP-сервер: обычный (не PEEK) FETCH ставит \Seen.
        if command == "fetch" and "RFC822" in (args[1] if len(args) > 1 else ""):
            fake.flags.setdefault(int(args[0]), set()).add("\\Seen")
        return original_uid(command, *args)
    fake.uid = uid_marking_seen
    login(client, "board1", "pass1234")

    client.get("/mailbox/messages/1")

    db.expire_all()
    assert db.query(MailboxSettings).first().unread_count == 0


def test_set_state_read_updates_badge_and_returns_count(db, client, monkeypatch):
    _make_board(db)
    _make_settings(db, unread_count=2)
    _mock_imap(monkeypatch, {1: _test_email().as_bytes(), 2: _test_email().as_bytes()})
    login(client, "board1", "pass1234")

    resp = client.post("/mailbox/messages/1/state", data={"state": "read", "folder": "INBOX"})

    assert resp.get_json() == {"ok": True, "state": "read", "unread_count": 1}
    db.expire_all()
    assert db.query(MailboxSettings).first().unread_count == 1


def test_pop3_opening_message_clears_it_from_users_badge(db, client, monkeypatch):
    board1 = _make_board(db)
    _make_pop3_settings(db)
    board1.pop3_mailbox_unread_count = 1
    db.commit()
    _mock_pop3(monkeypatch, [_test_email().as_bytes()])
    login(client, "board1", "pass1234")

    client.get("/mailbox/messages/1")

    db.expire_all()
    assert db.get(User, board1.id).pop3_mailbox_unread_count == 0


def test_visiting_sent_folder_does_not_touch_unread_count(db, client, monkeypatch):
    """Счётчик — про "Входящие", заход в другую папку его не трогает."""
    _make_board(db)
    _make_settings(db, sent_folder="Sent", unread_count=7)
    _mock_imap(monkeypatch, {}, folders={"Sent": {1: _test_email().as_bytes()}})
    login(client, "board1", "pass1234")

    client.get("/mailbox/?folder=Sent")

    db.expire_all()
    settings = db.query(MailboxSettings).first()
    assert settings.unread_count == 7


def test_visiting_inbox_connection_error_does_not_break_page(db, client, monkeypatch):
    """Если подсчёт непрочитанных не удался — страница всё равно
    открывается (сам список писем в этом тесте получен успешно)."""
    _make_board(db)
    _make_settings(db, unread_count=3)
    fake = _mock_imap(monkeypatch, {1: _test_email().as_bytes()})

    def boom_search(command, *args):
        if command == "search" and args and args[-1] == "UNSEEN":
            return ("NO", [None])
        return FakeImapConn.uid(fake, command, *args)
    fake.uid = boom_search
    login(client, "board1", "pass1234")

    resp = client.get("/mailbox/")
    assert resp.status_code == 200


def test_nav_badge_shows_unread_count_for_board(db, client):
    _make_board(db)
    _make_settings(db, unread_count=5)
    login(client, "board1", "pass1234")

    resp = client.get("/")
    body = resp.get_data(as_text=True)
    assert "Непрочитанные письма" in body
    assert "5" in body


def test_nav_badge_hidden_when_no_unread(db, client):
    _make_board(db)
    _make_settings(db, unread_count=0)
    login(client, "board1", "pass1234")

    resp = client.get("/")
    body = resp.get_data(as_text=True)
    # Разметка остаётся скрытой (d-none) — её показывает JS страницы почты
    # при смене статуса письма без перезагрузки.
    assert re.search(r'<li class="d-none" data-mailbox-unread-item>', body)
    assert re.search(r'badge[^"]*d-none[^"]*"[^>]*data-mailbox-unread>0<', body)


def test_nav_badge_hidden_for_non_board_member(db, client):
    _make_member(db)
    _make_settings(db, unread_count=5)
    login(client, "member1", "pass1234")

    resp = client.get("/")
    assert "Непрочитанные письма" not in resp.get_data(as_text=True)


def test_inbox_without_settings_shows_not_configured(db, client):
    _make_board(db)
    login(client, "board1", "pass1234")
    resp = client.get("/mailbox/")
    assert resp.status_code == 200
    assert "не настроена" in resp.get_data(as_text=True)


def test_connection_error_shows_flash_not_500(db, client, monkeypatch):
    _make_board(db)
    _make_settings(db)

    def boom(settings):
        raise mail_client.MailError("IMAP: Connection refused")

    monkeypatch.setattr(mail_client, "_connect_imap", boom)
    login(client, "board1", "pass1234")

    resp = client.get("/mailbox/")
    assert resp.status_code == 200
    assert "Не удалось подключиться" in resp.get_data(as_text=True)

    db.expire_all()
    settings = db.query(MailboxSettings).first()
    assert "Connection refused" in settings.last_error


def test_non_ascii_username_shows_flash_not_generic_form_error(db, client, monkeypatch):
    """Регресс: до фикса UnicodeEncodeError (подкласс ValueError) из
    login() с кириллическим логином проскакивал мимо MailError и попадал в
    общий обработчик форм (app/errors.py) — страница почты вообще
    переставала открываться, пользователь видел не относящееся к делу
    "проверьте правильность заполнения формы"."""
    _make_board(db)
    _make_settings(db, username="логин@пример.рф")

    class FakeConnBadLogin:
        def login(self, user, password):
            raise UnicodeEncodeError("ascii", user, 0, 1, "ordinal not in range(128)")

    import imaplib
    monkeypatch.setattr(imaplib, "IMAP4_SSL", lambda *a, **kw: FakeConnBadLogin())
    login(client, "board1", "pass1234")

    resp = client.get("/mailbox/", follow_redirects=True)
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "Не удалось подключиться" in body
    assert "Проверьте правильность заполнения формы" not in body


def test_view_message_and_download_attachment(db, client, monkeypatch):
    _make_board(db)
    _make_settings(db)
    _mock_imap(monkeypatch, {1: _test_email().as_bytes()})
    login(client, "board1", "pass1234")

    resp = client.get("/mailbox/messages/1")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "act.pdf" in body

    resp2 = client.get("/mailbox/messages/1/attachments/1")
    assert resp2.status_code == 200
    assert resp2.data == b"pdf-bytes"


def test_view_message_decodes_idn_domain_in_from_and_to(db, client, monkeypatch):
    """From/To в заголовках письма приходят в punycode для не-ASCII доменов
    ("xn----dtbbg1boax0b.xn--p1ai") — на странице письма показываем
    человекочитаемый вид (см. mail_client.decode_idn_address)."""
    msg = EmailMessage(policy=email.policy.default)
    msg["Subject"] = "Тест IDN"
    msg["From"] = "sender@xn----dtbbg1boax0b.xn--p1ai"
    msg["To"] = "pravlenie@xn----dtbbg1boax0b.xn--p1ai"
    msg["Date"] = "Fri, 04 Sep 2026 12:00:00 +0300"
    msg.set_content("Текст")

    _make_board(db)
    _make_settings(db)
    _mock_imap(monkeypatch, {1: msg.as_bytes()})
    login(client, "board1", "pass1234")

    resp = client.get("/mailbox/messages/1")
    body = resp.get_data(as_text=True)
    assert "гм-восход.рф" in body
    # Не просто "xn--": он есть в JS-регулярке IDN_DOMAIN_RE (редактор чата в base.html).
    assert "xn----dtbbg1boax0b" not in body


def test_external_images_shown_by_default(db, client, monkeypatch):
    """ГСК — не публичная организация, нет причин защищать правление от
    трекинг-пикселей в письмах, поэтому внешние картинки показываются сразу
    (см. mailbox.py: view_message, allow_images по умолчанию "1"), в
    отличие от типичного почтового клиента. ?allow_images=0 остаётся
    обратным переключателем — сама защита не удалена, просто дефолт другой."""
    msg = EmailMessage(policy=email.policy.default)
    msg["Subject"] = "С картинкой"
    msg["From"] = "x@example.com"
    msg["To"] = "pravlenie@example.com"
    msg["Date"] = "Fri, 04 Sep 2026 12:00:00 +0300"
    msg.add_alternative("<img src='https://tracker.example/pixel.gif'>", subtype="html")

    _make_board(db)
    _make_settings(db)
    _mock_imap(monkeypatch, {1: msg.as_bytes()})
    login(client, "board1", "pass1234")

    resp = client.get("/mailbox/messages/1")
    assert "tracker.example" in resp.get_data(as_text=True)
    assert "Показать изображения" not in resp.get_data(as_text=True)

    resp2 = client.get("/mailbox/messages/1?allow_images=0")
    assert "tracker.example" not in resp2.get_data(as_text=True)
    assert "Показать изображения" in resp2.get_data(as_text=True)


# ---------------------------------------------------------------------------
# Отправка
# ---------------------------------------------------------------------------

def test_compose_sends_with_attachment(db, client, monkeypatch):
    """Отправка идёт через fetch (JSON), не обычный submit — см.
    mailbox/compose.html: при ошибке страница не перезагружается, поэтому
    выбранный файл не сбрасывается (в отличие от обычного submit-с-
    редиректом, где браузер безусловно очищает <input type="file">)."""
    _make_board(db)
    _make_settings(db)
    fake_smtp = _mock_smtp(monkeypatch)
    login(client, "board1", "pass1234")

    resp = client.post("/mailbox/compose", data={
        "to": "someone@example.com, other@example.com",
        "subject": "Повестка",
        "body": "Текст письма",
        "attachments": (io.BytesIO(b"file content"), "report.txt"),
    }, content_type="multipart/form-data")

    assert resp.status_code == 200
    payload = resp.get_json()
    assert payload["ok"] is True
    assert payload["redirect"] == "/mailbox/"
    assert len(fake_smtp.sent) == 1
    sent = fake_smtp.sent[0]
    assert sent["Subject"] == "Повестка"
    assert "someone@example.com" in sent["To"] and "other@example.com" in sent["To"]
    assert sum(1 for _ in sent.iter_attachments()) == 1


def test_compose_send_failure_returns_json_error(db, client, monkeypatch):
    _make_board(db)
    _make_settings(db)

    def boom(settings):
        raise mail_client.MailError("SMTP: auth failed")

    monkeypatch.setattr(mail_client, "_connect_smtp", boom)
    login(client, "board1", "pass1234")

    resp = client.post("/mailbox/compose", data={
        "to": "someone@example.com", "subject": "Тема письма", "body": "Текст письма",
    })
    assert resp.status_code == 400
    payload = resp.get_json()
    assert payload["ok"] is False
    assert "Не удалось отправить письмо" in payload["error"]


def test_compose_missing_fields_returns_json_error(db, client):
    _make_board(db)
    _make_settings(db)
    login(client, "board1", "pass1234")

    resp = client.post("/mailbox/compose", data={"to": "", "subject": "", "body": ""})
    assert resp.status_code == 400
    payload = resp.get_json()
    assert payload["ok"] is False


def test_compose_preview_renders_body_without_sending(db, client, monkeypatch):
    _make_board(db)
    _make_settings(db)
    fake_smtp = _mock_smtp(monkeypatch)
    login(client, "board1", "pass1234")

    assert "/mailbox/compose/preview" in client.get("/mailbox/compose").get_data(as_text=True)

    resp = client.post("/mailbox/compose/preview", data={"body": "**Жирный** и <script>alert(1)</script>"})
    assert resp.status_code == 200
    html = resp.get_json()["html"]
    assert "<strong>Жирный</strong>" in html
    assert "<script>" not in html
    assert fake_smtp.sent == []

    assert client.post("/mailbox/compose/preview", data={"body": "  "}).get_json()["html"] == ""


def test_compose_preview_requires_board(db, client):
    _make_member(db)
    _make_settings(db)
    login(client, "member1", "pass1234")
    resp = client.post("/mailbox/compose/preview", data={"body": "текст"})
    assert resp.status_code in (302, 403)


def test_sending_mail_creates_no_charge_or_expense(db, client, monkeypatch):
    """Регрессия: почта правления не денежная операция — не должна
    затрагивать Charge/Expense ни при каких обстоятельствах."""
    _make_board(db)
    _make_settings(db)
    _mock_smtp(monkeypatch)
    login(client, "board1", "pass1234")

    charges_before = db.query(Charge).count()
    expenses_before = db.query(Expense).count()
    client.post("/mailbox/compose", data={"to": "x@example.com", "subject": "s", "body": "b"}, follow_redirects=True)
    assert db.query(Charge).count() == charges_before
    assert db.query(Expense).count() == expenses_before


# ---------------------------------------------------------------------------
# Аудит
# ---------------------------------------------------------------------------

def test_settings_save_and_message_sent_write_audit_log(db, client, monkeypatch):
    _make_chairman(db)
    _make_board(db)
    _make_settings(db)
    _mock_smtp(monkeypatch)

    login(client, "chair1", "pass1234")
    client.post("/mailbox/settings", data={
        "incoming_protocol": "imap", "incoming_host": "imap.example.com", "incoming_port": "993",
        "incoming_encryption": "ssl", "smtp_host": "smtp.example.com", "smtp_port": "587",
        "smtp_encryption": "starttls", "username": "pravlenie@example.com", "password": "",
    }, follow_redirects=True)
    client.get("/auth/logout")

    login(client, "board1", "pass1234")
    client.post("/mailbox/compose", data={"to": "x@example.com", "subject": "s", "body": "b"}, follow_redirects=True)

    actions = [a.action for a in db.query(AuditLog).all()]
    assert "mailbox.settings_save" in actions
    assert "mailbox.message_sent" in actions


def test_failed_connection_test_is_not_audited(db, client, monkeypatch):
    _make_chairman(db)
    _make_settings(db)

    monkeypatch.setattr(mail_diagnostics, "run", lambda settings: iter(
        [{"type": "done", "ok": False, "errors": ["SMTP: boom"]}]))
    login(client, "chair1", "pass1234")

    client.post("/mailbox/settings/test-connection", follow_redirects=True)
    actions = [a.action for a in db.query(AuditLog).all() if a.action.startswith("mailbox.")]
    assert actions == []


# ---------------------------------------------------------------------------
# Удаление письма
# ---------------------------------------------------------------------------

def test_delete_message_removes_it_and_redirects_to_inbox(db, client, monkeypatch):
    _make_board(db)
    _make_settings(db)
    fake = _mock_imap(monkeypatch, {1: _test_email().as_bytes()})
    login(client, "board1", "pass1234")

    resp = client.post("/mailbox/messages/1/delete", follow_redirects=True)
    assert resp.status_code == 200
    assert "Письмо удалено" in resp.get_data(as_text=True)
    assert fake.expunged is True
    assert 1 not in fake.mailboxes["INBOX"]


def test_delete_message_connection_error_shows_flash_not_500(db, client, monkeypatch):
    _make_board(db)
    _make_settings(db)

    def boom(settings):
        raise mail_client.MailError("IMAP: boom")

    monkeypatch.setattr(mail_client, "_connect_imap", boom)
    login(client, "board1", "pass1234")

    resp = client.post("/mailbox/messages/1/delete", follow_redirects=True)
    assert resp.status_code == 200
    assert "Не удалось удалить письмо" in resp.get_data(as_text=True)


def test_delete_message_writes_audit_log(db, client, monkeypatch):
    _make_board(db)
    _make_settings(db)
    _mock_imap(monkeypatch, {1: _test_email().as_bytes()})
    login(client, "board1", "pass1234")

    client.post("/mailbox/messages/1/delete", follow_redirects=True)
    actions = [a.action for a in db.query(AuditLog).all()]
    assert "mailbox.message_delete" in actions


def test_member_cannot_delete_message(db, client):
    _make_member(db)
    _make_settings(db)
    login(client, "member1", "pass1234")

    resp = client.post("/mailbox/messages/1/delete", follow_redirects=True)
    assert "Недостаточно прав" in resp.get_data(as_text=True)


# ---------------------------------------------------------------------------
# Папка «Отправленные»
# ---------------------------------------------------------------------------

def test_sent_tab_hidden_without_sent_folder_configured(db, client, monkeypatch):
    _make_board(db)
    # sent_folder="" а не None — SQLAlchemy подставляет column-level default
    # ("Sent") вместо None при INSERT (это не баг: в реальном сценарии
    # председатель очищает поле через UPDATE уже существующей записи, где
    # default не применяется — см. test_empty_password_does_not_clear_existing_secret
    # для того же паттерна с password_encrypted).
    _make_settings(db, sent_folder="")
    _mock_imap(monkeypatch, {1: _test_email().as_bytes()})
    login(client, "board1", "pass1234")

    resp = client.get("/mailbox/")
    assert "Отправленные" not in resp.get_data(as_text=True)


def test_sent_tab_hidden_for_pop3(db, client, monkeypatch):
    _make_board(db)
    _make_settings(db, incoming_protocol=MailProtocol.POP3, incoming_port=995, sent_folder="Sent")
    monkeypatch.setattr(mail_client, "_connect_pop3", lambda settings: type(
        "FakePop3", (), {"stat": lambda self: (0, 0), "quit": lambda self: None, "uidl": lambda self: (b"+OK", [], 0)},
    )())
    login(client, "board1", "pass1234")

    resp = client.get("/mailbox/")
    assert "Отправленные" not in resp.get_data(as_text=True)


def test_sent_folder_lists_messages_with_to_column(db, client, monkeypatch):
    sent_msg = _test_email(subject="Уже отправлено", with_attachment=False)
    sent_msg.replace_header("From", "pravlenie@example.com")
    sent_msg.replace_header("To", "recipient@example.com")

    _make_board(db)
    _make_settings(db, sent_folder="Sent")
    _mock_imap(monkeypatch, {}, folders={"Sent": {1: sent_msg.as_bytes()}})
    login(client, "board1", "pass1234")

    resp = client.get("/mailbox/?folder=Sent")
    body = resp.get_data(as_text=True)
    assert resp.status_code == 200
    assert "Уже отправлено" in body
    assert "recipient@example.com" in body


def test_arbitrary_folder_query_param_is_ignored(db, client, monkeypatch):
    """Нельзя зайти в произвольную папку через ?folder= — только INBOX или
    настроенная sent_folder (см. mailbox._folder_from_request)."""
    _make_board(db)
    _make_settings(db, sent_folder="Sent")
    fake = _mock_imap(monkeypatch, {1: _test_email(subject="Во входящих").as_bytes()})
    login(client, "board1", "pass1234")

    resp = client.get("/mailbox/?folder=SomeOtherFolder")
    assert resp.status_code == 200
    assert "Во входящих" in resp.get_data(as_text=True)
    assert fake.selected == "INBOX"


def test_send_message_appends_copy_to_configured_sent_folder(db, client, monkeypatch):
    _make_board(db)
    _make_settings(db, sent_folder="Sent")
    fake_imap = _mock_imap(monkeypatch, {})
    _mock_smtp(monkeypatch)
    login(client, "board1", "pass1234")

    client.post("/mailbox/compose", data={"to": "x@example.com", "subject": "s", "body": "b"})
    assert any(name == "Sent" for name, _raw in fake_imap.appended)


# ---------------------------------------------------------------------------
# Ответить / переслать / форматирование (кнопки ответа-пересылки и
# HTML-версия письма из markdown-тулбара, см. mailbox.py: compose,
# _reply_prefill/_forward_prefill)
# ---------------------------------------------------------------------------

def test_compose_reply_prefills_recipient_subject_and_quotes_body(db, client, monkeypatch):
    _make_board(db)
    _make_settings(db)
    _mock_imap(monkeypatch, {1: _test_email(subject="Собрание").as_bytes()})
    login(client, "board1", "pass1234")

    resp = client.get("/mailbox/compose?reply_to=1")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert 'value="sender@example.com"' in body
    assert 'value="Re: Собрание"' in body
    assert "&gt; Текст письма" in body


_HTML_NEWSLETTER = (
    "From: Технологии добра <news@example.com>\r\nSubject: Новости\r\n"
    "Message-ID: <orig-1@example.com>\r\nReferences: <root@example.com>\r\n"
    "Date: Fri, 04 Sep 2026 12:00:00 +0300\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n"
    # HTML в text/plain — как у реальной рассылки
    "<!DOCTYPE html><html><head><style>p{color:red}</style></head>"
    "<body><p>Добрый день!</p><p>Цена &lt; 100&nbsp;руб</p><script>alert(1)</script></body></html>"
).encode()


def test_compose_reply_to_html_message_shows_quote_preview_not_raw_html(db, client, monkeypatch):
    _make_board(db)
    _make_settings(db)
    _mock_imap(monkeypatch, {1: _HTML_NEWSLETTER})
    login(client, "board1", "pass1234")

    body = client.get("/mailbox/compose?reply_to=1").get_data(as_text=True)
    textarea = re.search(r'<textarea id="compose-body"[^>]*>(.*?)</textarea>', body, re.S).group(1)
    assert textarea == ""  # HTML-оригинал — не в поле, а превью ниже
    assert 'id="quoteFrame"' in body and 'name="quote_original"' in body
    assert 'name="in_reply_to" value="&lt;orig-1@example.com&gt;"' in body
    assert 'value="&lt;root@example.com&gt; &lt;orig-1@example.com&gt;"' in body


def test_compose_reply_sends_html_quote_and_thread_headers(db, client, monkeypatch):
    _make_board(db)
    _make_settings(db)
    _mock_imap(monkeypatch, {1: _HTML_NEWSLETTER})
    fake_smtp = _mock_smtp(monkeypatch)
    login(client, "board1", "pass1234")

    resp = client.post("/mailbox/compose?reply_to=1", data={
        "to": "news@example.com", "subject": "Re: Новости", "body": "Спасибо, **получили**.",
        "quote_original": "1", "in_reply_to": "<orig-1@example.com>",
        "references": "<root@example.com> <orig-1@example.com>",
    })
    assert resp.get_json()["ok"] is True
    sent = fake_smtp.sent[0]
    assert sent["In-Reply-To"] == "<orig-1@example.com>"
    assert sent["References"] == "<root@example.com> <orig-1@example.com>"
    html = sent.get_body(preferencelist=("html",)).get_content()
    assert "<strong>получили</strong>" in html
    assert "Технологии добра писал(а):" in html and "<blockquote" in html and "Добрый день!" in html
    assert "<script" not in html and "color:red" not in html
    text = sent.get_body(preferencelist=("plain",)).get_content()
    assert text.startswith("Спасибо, **получили**.")
    assert "> Добрый день!" in text and "> Цена < 100 руб" in text and "<p>" not in text


def test_compose_reply_without_quote_checkbox_sends_only_own_text(db, client, monkeypatch):
    _make_board(db)
    _make_settings(db)
    _mock_imap(monkeypatch, {1: _HTML_NEWSLETTER})
    fake_smtp = _mock_smtp(monkeypatch)
    login(client, "board1", "pass1234")

    client.post("/mailbox/compose?reply_to=1", data={"to": "news@example.com", "subject": "Re", "body": "Ок"})
    html = fake_smtp.sent[0].get_body(preferencelist=("html",)).get_content()
    assert "Ок" in html and "Добрый день!" not in html


def test_compose_forward_html_message_keeps_markup_without_quote_markers(db, client, monkeypatch):
    _make_board(db)
    _make_settings(db)
    _mock_imap(monkeypatch, {1: _HTML_NEWSLETTER})
    fake_smtp = _mock_smtp(monkeypatch)
    login(client, "board1", "pass1234")

    client.post("/mailbox/compose?forward=1", data={
        "to": "other@example.com", "subject": "Fwd: Новости", "body": "", "quote_original": "1",
    })
    sent = fake_smtp.sent[0]
    assert sent["In-Reply-To"] is None
    html = sent.get_body(preferencelist=("html",)).get_content()
    assert "Пересланное сообщение" in html and "<p>Добрый день!</p>" in html and "<blockquote" not in html
    text = sent.get_body(preferencelist=("plain",)).get_content()
    assert "Пересланное сообщение" in text and "Добрый день!" in text and "> " not in text


def test_compose_reply_to_plain_message_quotes_in_textarea(db, client, monkeypatch):
    _make_board(db)
    _make_settings(db)
    _mock_imap(monkeypatch, {1: _test_email(subject="Собрание").as_bytes()})
    login(client, "board1", "pass1234")

    body = client.get("/mailbox/compose?reply_to=1").get_data(as_text=True)
    assert "&gt; Текст письма" in body and 'id="quoteFrame"' not in body


def test_inbox_joins_split_encoded_words_in_sender_name(db, client, monkeypatch):
    """«=?UTF-8?B?…Технолог?= =?UTF-8?B?ии добра?=» — без склейки парсер адресов
    оставлял пробел («Технолог ии добра»), а разрез посреди буквы давал «�»."""
    name = "Технологии добра".encode()
    cut = len("Технолог".encode()) + 1  # посреди двухбайтовой «и»

    def ew(b):
        return "=?UTF-8?B?" + base64.b64encode(b).decode() + "?="

    raw = (
        f"From: {ew(name[:cut])}\r\n {ew(name[cut:])} <info@example.com>\r\n"
        f"Subject: {ew(name[:cut])} {ew(name[cut:])}\r\n\r\nТекст"
    ).encode()
    _make_board(db)
    _make_settings(db)
    _mock_imap(monkeypatch, {1: raw})
    login(client, "board1", "pass1234")

    body = client.get("/mailbox/").get_data(as_text=True)
    assert body.count("Технологии добра") >= 2 and "Технолог ии" not in body and "�" not in body


def test_compose_reply_does_not_double_prefix_subject(db, client, monkeypatch):
    _make_board(db)
    _make_settings(db)
    _mock_imap(monkeypatch, {1: _test_email(subject="Re: Собрание").as_bytes()})
    login(client, "board1", "pass1234")

    resp = client.get("/mailbox/compose?reply_to=1")
    assert 'value="Re: Собрание"' in resp.get_data(as_text=True)


def test_compose_reply_to_field_keeps_real_punycode_address(db, client, monkeypatch):
    """"to" в форме — реальный адрес, на который реально уйдёт письмо, а не
    подпись для человека: раскодировать домен в этом поле нельзя, иначе на
    отправке ушёл бы нерабочий (нераскодированный обратно) юникод-домен."""
    msg = EmailMessage(policy=email.policy.default)
    msg["Subject"] = "Тест IDN"
    msg["From"] = "sender@xn----dtbbg1boax0b.xn--p1ai"
    msg["To"] = "pravlenie@example.com"
    msg["Date"] = "Fri, 04 Sep 2026 12:00:00 +0300"
    msg.set_content("Текст")

    _make_board(db)
    _make_settings(db)
    _mock_imap(monkeypatch, {1: msg.as_bytes()})
    login(client, "board1", "pass1234")

    resp = client.get("/mailbox/compose?reply_to=1")
    body = resp.get_data(as_text=True)
    assert 'value="sender@xn----dtbbg1boax0b.xn--p1ai"' in body
    assert "гм-восход.рф" in body  # но в теле-цитате ("... писал(а):") — уже раскодированный, для человека


def test_compose_forward_prefills_subject_and_body_without_quote_markers(db, client, monkeypatch):
    _make_board(db)
    _make_settings(db)
    _mock_imap(monkeypatch, {1: _test_email(subject="Собрание").as_bytes()})
    login(client, "board1", "pass1234")

    resp = client.get("/mailbox/compose?forward=1")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert 'value="Fwd: Собрание"' in body
    assert 'value=""' in body  # получателя пересылки автор выбирает сам
    assert "Пересланное сообщение" in body
    assert "act.pdf" in body  # предупреждение про не перенесённое вложение
    assert "&gt; Текст письма" not in body  # без цитирования, в отличие от ответа


def test_compose_forward_decodes_idn_domain_in_quoted_from_and_to(db, client, monkeypatch):
    """В служебном заголовке пересланного письма (текст в теле, не поле
    формы "Кому") домены тоже раскодированы — см. mailbox.py:
    _forward_prefill."""
    msg = EmailMessage(policy=email.policy.default)
    msg["Subject"] = "Тест IDN"
    msg["From"] = "sender@xn----dtbbg1boax0b.xn--p1ai"
    msg["To"] = "pravlenie@xn----dtbbg1boax0b.xn--p1ai"
    msg["Date"] = "Fri, 04 Sep 2026 12:00:00 +0300"
    msg.set_content("Текст")

    _make_board(db)
    _make_settings(db)
    _mock_imap(monkeypatch, {1: msg.as_bytes()})
    login(client, "board1", "pass1234")

    resp = client.get("/mailbox/compose?forward=1")
    body = resp.get_data(as_text=True)
    assert "гм-восход.рф" in body
    # Не просто "xn--": он есть в JS-регулярке IDN_DOMAIN_RE (редактор чата в base.html).
    assert "xn----dtbbg1boax0b" not in body


def test_compose_reply_connection_error_shows_flash_not_500(db, client, monkeypatch):
    _make_board(db)
    _make_settings(db)

    def boom(settings):
        raise mail_client.MailError("connection refused")
    monkeypatch.setattr(mail_client, "_connect_imap", boom)
    login(client, "board1", "pass1234")

    resp = client.get("/mailbox/compose?reply_to=1", follow_redirects=True)
    assert resp.status_code == 200
    assert "Не удалось открыть письмо" in resp.get_data(as_text=True)


# ---------------------------------------------------------------------------
# Папка «Корзина» — удаление перемещает письмо, а не удаляет безвозвратно
# ---------------------------------------------------------------------------

def test_delete_message_moves_to_trash_folder_when_configured(db, client, monkeypatch):
    _make_board(db)
    _make_settings(db, trash_folder="Trash")
    fake = _mock_imap(monkeypatch, {1: _test_email().as_bytes()})
    login(client, "board1", "pass1234")

    resp = client.post("/mailbox/messages/1/delete", follow_redirects=True)
    assert resp.status_code == 200
    assert "перемещено в корзину" in resp.get_data(as_text=True)
    assert 1 not in fake.mailboxes["INBOX"]
    assert 1 in fake.mailboxes["Trash"]
    actions = [a.action for a in db.query(AuditLog).all()]
    assert "mailbox.message_trash" in actions
    assert "mailbox.message_delete" not in actions
    entry = db.query(AuditLog).filter_by(action="mailbox.message_trash").one()
    # тема и отправитель — записи об удалении разных писем различимы
    assert "«" in entry.summary and " от " in entry.summary
    assert "№1" not in entry.summary
    trash_uid = max(fake.mailboxes["Trash"])
    with client.application.test_request_context():
        from app import audit
        assert audit.entity_url(entry.entity_type, entry.entity_id) == f"/mailbox/messages/{trash_uid}?folder=Trash"


def test_delete_message_from_trash_is_permanent(db, client, monkeypatch):
    _make_board(db)
    _make_settings(db, trash_folder="Trash")
    fake = _mock_imap(monkeypatch, {}, folders={"Trash": {1: _test_email().as_bytes()}})
    login(client, "board1", "pass1234")

    resp = client.post("/mailbox/messages/1/delete?folder=Trash", follow_redirects=True)
    assert resp.status_code == 200
    assert "Письмо удалено" in resp.get_data(as_text=True)
    assert 1 not in fake.mailboxes["Trash"]
    actions = [a.action for a in db.query(AuditLog).all()]
    assert "mailbox.message_delete" in actions


def test_delete_message_without_trash_configured_is_permanent(db, client, monkeypatch):
    """Поведение по умолчанию (trash_folder не заполнен) не меняется —
    регресс для уже настроенных ящиков."""
    _make_board(db)
    _make_settings(db, trash_folder=None)
    fake = _mock_imap(monkeypatch, {1: _test_email().as_bytes()})
    login(client, "board1", "pass1234")

    resp = client.post("/mailbox/messages/1/delete", follow_redirects=True)
    assert "Письмо удалено" in resp.get_data(as_text=True)
    assert 1 not in fake.mailboxes["INBOX"]
    assert "Trash" not in fake.mailboxes


def test_trash_tab_shown_only_when_configured(db, client, monkeypatch):
    _make_board(db)
    _make_settings(db, trash_folder="Trash")
    _mock_imap(monkeypatch, {1: _test_email().as_bytes()})
    login(client, "board1", "pass1234")

    resp = client.get("/mailbox/")
    assert "Корзина" in resp.get_data(as_text=True)


def test_trash_tab_hidden_without_trash_folder_configured(db, client, monkeypatch):
    _make_board(db)
    _make_settings(db, trash_folder=None)
    _mock_imap(monkeypatch, {1: _test_email().as_bytes()})
    login(client, "board1", "pass1234")

    resp = client.get("/mailbox/")
    assert "Корзина" not in resp.get_data(as_text=True)


def test_chairman_can_set_trash_folder(db, client):
    _make_chairman(db)
    _make_settings(db)
    login(client, "chair1", "pass1234")

    client.post("/mailbox/settings", data={
        "incoming_protocol": "imap", "incoming_host": "imap.example.com", "incoming_port": "993",
        "incoming_encryption": "ssl", "smtp_host": "smtp.example.com", "smtp_port": "587",
        "smtp_encryption": "starttls", "username": "pravlenie@example.com", "password": "",
        "trash_folder": "Trash",
    }, follow_redirects=True)

    db.expire_all()
    settings = db.query(MailboxSettings).first()
    assert settings.trash_folder == "Trash"


# ---------------------------------------------------------------------------
# Папки «Черновики»/«Спам» — только просмотр
# ---------------------------------------------------------------------------

def test_drafts_and_spam_tabs_shown_when_configured(db, client, monkeypatch):
    _make_board(db)
    _make_settings(db, drafts_folder="Drafts", spam_folder="Spam")
    _mock_imap(monkeypatch, {1: _test_email().as_bytes()})
    login(client, "board1", "pass1234")

    body = client.get("/mailbox/").get_data(as_text=True)
    assert "Черновики" in body
    assert "Спам" in body


def test_drafts_and_spam_tabs_hidden_by_default(db, client, monkeypatch):
    _make_board(db)
    _make_settings(db)
    _mock_imap(monkeypatch, {1: _test_email().as_bytes()})
    login(client, "board1", "pass1234")

    body = client.get("/mailbox/").get_data(as_text=True)
    assert "Черновики" not in body
    assert "Спам" not in body


def test_spam_folder_lists_messages(db, client, monkeypatch):
    spam_msg = _test_email(subject="Не спамьте", with_attachment=False)
    _make_board(db)
    _make_settings(db, spam_folder="Spam")
    _mock_imap(monkeypatch, {}, folders={"Spam": {1: spam_msg.as_bytes()}})
    login(client, "board1", "pass1234")

    resp = client.get("/mailbox/?folder=Spam")
    body = resp.get_data(as_text=True)
    assert resp.status_code == 200
    assert "Не спамьте" in body


def test_chairman_can_set_drafts_and_spam_folders(db, client):
    _make_chairman(db)
    _make_settings(db)
    login(client, "chair1", "pass1234")

    client.post("/mailbox/settings", data={
        "incoming_protocol": "imap", "incoming_host": "imap.example.com", "incoming_port": "993",
        "incoming_encryption": "ssl", "smtp_host": "smtp.example.com", "smtp_port": "587",
        "smtp_encryption": "starttls", "username": "pravlenie@example.com", "password": "",
        "drafts_folder": "Drafts", "spam_folder": "Spam",
    }, follow_redirects=True)

    db.expire_all()
    settings = db.query(MailboxSettings).first()
    assert settings.drafts_folder == "Drafts"
    assert settings.spam_folder == "Spam"


# ---------------------------------------------------------------------------
# Поиск и сортировка списка писем
# ---------------------------------------------------------------------------

def _msg(subject, from_addr="sender@example.com", date_str="Fri, 04 Sep 2026 12:00:00 +0300"):
    msg = EmailMessage(policy=email.policy.default)
    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["To"] = "pravlenie@example.com"
    msg["Date"] = date_str
    msg.set_content("Текст")
    return msg


def test_search_filters_messages_by_subject(db, client, monkeypatch):
    _make_board(db)
    _make_settings(db)
    _mock_imap(monkeypatch, {1: _msg("Собрание правления").as_bytes(), 2: _msg("Счёт на оплату").as_bytes()})
    login(client, "board1", "pass1234")

    resp = client.get("/mailbox/?q=оплату")
    body = resp.get_data(as_text=True)
    assert "Счёт на оплату" in body
    assert "Собрание правления" not in body


def test_search_with_no_matches_shows_empty_message(db, client, monkeypatch):
    _make_board(db)
    _make_settings(db)
    _mock_imap(monkeypatch, {1: _msg("Собрание правления").as_bytes()})
    login(client, "board1", "pass1234")

    resp = client.get("/mailbox/?q=несуществующий-термин")
    assert "Ничего не найдено" in resp.get_data(as_text=True)


def test_sort_by_subject_ascending_changes_order(db, client, monkeypatch):
    _make_board(db)
    _make_settings(db)
    _mock_imap(monkeypatch, {1: _msg("Яблоко").as_bytes(), 2: _msg("Апельсин").as_bytes()})
    login(client, "board1", "pass1234")

    body = client.get("/mailbox/?sort=subject&dir=asc").get_data(as_text=True)
    assert body.index("Апельсин") < body.index("Яблоко")


def test_attachment_marker_shown_for_message_with_attachment(db, client, monkeypatch):
    _make_board(db)
    _make_settings(db)
    fake = _mock_imap(monkeypatch, {1: _test_email(with_attachment=True).as_bytes(), 2: _test_email(with_attachment=False, subject="Без вложения").as_bytes()})
    fake.has_attachment[1] = True
    login(client, "board1", "pass1234")

    resp = client.get("/mailbox/")
    body = resp.get_data(as_text=True)
    assert 'title="Есть вложение"' in body


def test_no_attachment_marker_when_no_attachments(db, client, monkeypatch):
    _make_board(db)
    _make_settings(db)
    _mock_imap(monkeypatch, {1: _test_email(with_attachment=False).as_bytes()})
    login(client, "board1", "pass1234")

    resp = client.get("/mailbox/")
    assert 'title="Есть вложение"' not in resp.get_data(as_text=True)


# ---------------------------------------------------------------------------
# Точка-индикатор статуса письма (прочитано/непрочитано/важное)
# ---------------------------------------------------------------------------

def test_set_message_state_cycles_flags(db, client, monkeypatch):
    _make_board(db)
    _make_settings(db)
    fake = _mock_imap(monkeypatch, {1: _test_email().as_bytes()})
    login(client, "board1", "pass1234")

    resp = client.post("/mailbox/messages/1/state", data={"state": "read"})
    assert resp.get_json() == {"ok": True, "state": "read", "unread_count": 0}
    assert fake.flags[1] == {"\\Seen"}

    resp = client.post("/mailbox/messages/1/state", data={"state": "important"})
    assert resp.get_json()["ok"] is True
    assert fake.flags[1] == {"\\Seen", "\\Flagged"}

    resp = client.post("/mailbox/messages/1/state", data={"state": "unread"})
    assert resp.get_json()["ok"] is True
    assert fake.flags[1] == set()


def test_set_message_state_rejects_unknown_state(db, client, monkeypatch):
    _make_board(db)
    _make_settings(db)
    _mock_imap(monkeypatch, {1: _test_email().as_bytes()})
    login(client, "board1", "pass1234")

    resp = client.post("/mailbox/messages/1/state", data={"state": "bogus"})
    assert resp.status_code == 400
    assert resp.get_json()["ok"] is False


def test_member_cannot_set_message_state(db, client):
    _make_member(db)
    _make_settings(db)
    login(client, "member1", "pass1234")

    resp = client.post("/mailbox/messages/1/state", data={"state": "read"}, follow_redirects=True)
    assert "Недостаточно прав" in resp.get_data(as_text=True)


def test_set_message_state_connection_error_returns_json_error(db, client, monkeypatch):
    _make_board(db)
    _make_settings(db)

    def boom(settings):
        raise mail_client.MailError("IMAP: boom")
    monkeypatch.setattr(mail_client, "_connect_imap", boom)
    login(client, "board1", "pass1234")

    resp = client.post("/mailbox/messages/1/state", data={"state": "read"})
    assert resp.status_code == 400
    assert resp.get_json()["ok"] is False


# ---------------------------------------------------------------------------
# Эмуляция статуса писем для POP3 (см. app/models.py: MailboxPop3MessageState)
# ---------------------------------------------------------------------------

def _make_pop3_settings(db, **overrides):
    overrides.setdefault("incoming_protocol", MailProtocol.POP3)
    overrides.setdefault("incoming_port", 995)
    return _make_settings(db, **overrides)


def test_pop3_dot_shown_unread_by_default(db, client, monkeypatch):
    _make_board(db)
    _make_pop3_settings(db)
    _mock_pop3(monkeypatch, [_test_email().as_bytes()])
    login(client, "board1", "pass1234")

    resp = client.get("/mailbox/")
    body = resp.get_data(as_text=True)
    assert "mail-dot is-unread" in body


def test_pop3_view_message_marks_seen_for_that_user_only(db, client, monkeypatch):
    board1 = _make_board(db, username="board1")
    _make_board(db, username="board2")
    _make_pop3_settings(db)
    _mock_pop3(monkeypatch, [_test_email().as_bytes()])
    login(client, "board1", "pass1234")

    client.get("/mailbox/messages/1")

    row = database.db_session.query(MailboxPop3MessageState).filter_by(user_id=board1.id, message_uidl="uidl-1").first()
    assert row is not None
    assert row.seen is True
    assert row.flagged is False
    # другой член правления письмо не открывал — для него оно всё ещё непрочитано
    assert database.db_session.query(MailboxPop3MessageState).filter_by(message_uidl="uidl-1").count() == 1


def test_pop3_dot_reflects_read_status_after_viewing(db, client, monkeypatch):
    _make_board(db)
    _make_pop3_settings(db)
    _mock_pop3(monkeypatch, [_test_email().as_bytes()])
    login(client, "board1", "pass1234")

    client.get("/mailbox/messages/1")
    body = client.get("/mailbox/").get_data(as_text=True)
    assert "mail-dot is-read" in body
    assert "mail-dot is-unread" not in body


def test_pop3_set_message_state_cycles_via_db(db, client, monkeypatch):
    board1 = _make_board(db)
    _make_pop3_settings(db)
    _mock_pop3(monkeypatch, [_test_email().as_bytes()])
    login(client, "board1", "pass1234")

    resp = client.post("/mailbox/messages/1/state", data={"state": "important"})
    assert resp.get_json() == {"ok": True, "state": "important", "unread_count": 1}
    row = database.db_session.query(MailboxPop3MessageState).filter_by(user_id=board1.id, message_uidl="uidl-1").first()
    assert row.flagged is True

    resp = client.post("/mailbox/messages/1/state", data={"state": "unread"})
    assert resp.get_json()["ok"] is True
    database.db_session.expire_all()
    row = database.db_session.query(MailboxPop3MessageState).filter_by(user_id=board1.id, message_uidl="uidl-1").first()
    assert row.seen is False
    assert row.flagged is False


def test_pop3_dot_and_state_hidden_when_uidl_unsupported(db, client, monkeypatch):
    _make_board(db)
    _make_pop3_settings(db)
    _mock_pop3(monkeypatch, [_test_email().as_bytes()], supports_uidl=False)
    login(client, "board1", "pass1234")

    body = client.get("/mailbox/").get_data(as_text=True)
    assert 'class="mail-dot' not in body  # CSS-правило .mail-dot в <style> всегда в разметке — проверяем именно отсутствие самого элемента

    resp = client.post("/mailbox/messages/1/state", data={"state": "read"})
    assert resp.status_code == 400
    assert resp.get_json()["ok"] is False


def test_pop3_badge_reads_per_user_cached_count(db, client):
    """Контекст-процессор (app/__init__.py) для POP3 берёт персональный
    счётчик пользователя, не общий MailboxSettings.unread_count."""
    board1 = _make_board(db)
    _make_pop3_settings(db)
    board1.pop3_mailbox_unread_count = 4
    db.commit()
    login(client, "board1", "pass1234")

    resp = client.get("/")
    body = resp.get_data(as_text=True)
    assert "Непрочитанные письма" in body
    assert "4" in body


# ---------------------------------------------------------------------------
# app/mailbox.py:refresh_unread_counts — логика cron-скрипта
# scripts/poll_mailbox.py (сам скрипт — тонкая обёртка, не тестируется
# отдельно, см. его докстринг)
# ---------------------------------------------------------------------------

def test_refresh_unread_counts_not_configured(db):
    assert refresh_unread_counts() == "Почта правления ещё не настроена — опрос пропущен."


def test_refresh_unread_counts_imap_updates_settings(db, monkeypatch):
    _make_settings(db)
    _mock_imap(monkeypatch, {1: _test_email().as_bytes(), 2: _test_email().as_bytes()})

    message = refresh_unread_counts()

    db.expire_all()
    settings = db.query(MailboxSettings).first()
    assert "Непрочитанных писем: 2" in message
    assert settings.unread_count == 2
    assert settings.last_error is None
    assert settings.last_checked_at is not None


def test_refresh_unread_counts_imap_connection_error(db, monkeypatch):
    _make_settings(db)

    def boom(settings):
        raise mail_client.MailError("IMAP: boom")
    monkeypatch.setattr(mail_client, "_connect_imap", boom)

    message = refresh_unread_counts()

    db.expire_all()
    settings = db.query(MailboxSettings).first()
    assert "Ошибка подключения" in message
    assert "boom" in settings.last_error


def test_refresh_unread_counts_pop3_bootstraps_existing_mail_as_read(db, monkeypatch):
    """Первый прогон для ещё не встречавшегося пользователя — вся история
    считается прочитанной задним числом (см. докстринг refresh_unread_counts)."""
    board1 = _make_board(db)
    _make_pop3_settings(db)
    _mock_pop3(monkeypatch, [_test_email().as_bytes(), _test_email().as_bytes()])

    refresh_unread_counts()

    db.expire_all()
    board1 = db.get(User, board1.id)
    assert board1.pop3_mailbox_unread_count == 0
    assert db.query(MailboxPop3MessageState).filter_by(user_id=board1.id).count() == 2


def test_refresh_unread_counts_pop3_bootstrap_race_does_not_crash(db, monkeypatch):
    """Гонка бутстрапа — параллельный прогон (второй cron, опортунистическое
    обновление) успел вставить те же строки первым: UniqueConstraint(user_id,
    message_uidl) не должен ронять весь пересчёт (см. _refresh_pop3_unread_counts)."""
    from sqlalchemy.exc import IntegrityError

    board1 = _make_board(db)
    _make_pop3_settings(db)
    _mock_pop3(monkeypatch, [_test_email().as_bytes()])

    def boom(*args, **kwargs):
        raise IntegrityError("INSERT", {}, Exception("UNIQUE constraint failed"))
    monkeypatch.setattr(database.db_session, "bulk_save_objects", boom)

    message = refresh_unread_counts()
    assert "Писем в ящике" in message  # не свалилось необработанным исключением


def test_refresh_unread_counts_pop3_counts_new_mail_after_bootstrap(db, monkeypatch):
    board1 = _make_board(db)
    _make_pop3_settings(db)
    _mock_pop3(monkeypatch, [_test_email().as_bytes()])
    refresh_unread_counts()  # бутстрап на одном письме

    _mock_pop3(monkeypatch, [_test_email().as_bytes(), _test_email().as_bytes()], uidls=["uidl-1", "uidl-2"])
    refresh_unread_counts()  # второе письмо появилось уже после бутстрапа

    db.expire_all()
    board1 = db.get(User, board1.id)
    assert board1.pop3_mailbox_unread_count == 1


def test_refresh_unread_counts_pop3_only_counts_board_plus_users(db, monkeypatch):
    board1 = _make_board(db)
    member1 = _make_member(db)
    _make_pop3_settings(db)
    _mock_pop3(monkeypatch, [_test_email().as_bytes()])

    refresh_unread_counts()

    db.expire_all()
    assert db.query(MailboxPop3MessageState).filter_by(user_id=board1.id).count() == 1
    assert db.query(MailboxPop3MessageState).filter_by(user_id=member1.id).count() == 0


def test_refresh_unread_counts_pop3_uidl_unsupported(db, monkeypatch):
    _make_board(db)
    _make_pop3_settings(db)
    _mock_pop3(monkeypatch, [_test_email().as_bytes()], supports_uidl=False)

    message = refresh_unread_counts()
    assert "не поддерживает UIDL" in message


# ---------------------------------------------------------------------------
# Уведомление правлению о новых письмах (refresh_unread_counts →
# notifications.notify_new_mail)
# ---------------------------------------------------------------------------

def _capture_new_mail(monkeypatch):
    calls = []
    monkeypatch.setattr(notifications, "notify_new_mail", lambda messages, total: calls.append((list(messages), total)))
    return calls


def test_refresh_imap_first_poll_bootstraps_without_notification(db, monkeypatch):
    _make_settings(db)
    _mock_imap(monkeypatch, {1: _test_email().as_bytes(), 2: _test_email().as_bytes()})
    calls = _capture_new_mail(monkeypatch)

    refresh_unread_counts()

    assert calls == [([], 0)]
    db.expire_all()
    assert json.loads(db.query(MailboxSettings).first().known_message_ids) == ["1", "2"]


def test_refresh_imap_notifies_about_new_unread_mail_once(db, monkeypatch):
    _make_settings(db)
    fake = _mock_imap(monkeypatch, {1: _test_email().as_bytes()})
    calls = _capture_new_mail(monkeypatch)
    refresh_unread_counts()  # бутстрап

    fake.mailboxes["INBOX"][2] = _test_email(subject="Запрос из администрации").as_bytes()
    message = refresh_unread_counts()
    refresh_unread_counts()  # то же письмо повторно не объявляется

    assert "Новых: 1" in message
    assert [total for _messages, total in calls] == [0, 1, 0]
    summaries = calls[1][0]
    assert [m.subject for m in summaries] == ["Запрос из администрации"]
    assert summaries[0].from_addr == "sender@example.com"
    assert "\\Seen" not in fake.flags.get(2, set())  # опрос не пометил письмо прочитанным


def test_refresh_imap_skips_new_mail_already_read(db, monkeypatch):
    """Письмо, которое кто-то из правления успел открыть на сайте до опроса, — не новость."""
    _make_settings(db)
    fake = _mock_imap(monkeypatch, {1: _test_email().as_bytes()})
    calls = _capture_new_mail(monkeypatch)
    refresh_unread_counts()

    fake.mailboxes["INBOX"][2] = _test_email().as_bytes()
    fake.flags[2] = {"\\Seen"}
    refresh_unread_counts()

    assert calls[-1] == ([], 0)


def test_refresh_pop3_notifies_about_new_mail(db, monkeypatch):
    _make_board(db)
    _make_pop3_settings(db)
    _mock_pop3(monkeypatch, [_test_email().as_bytes()])
    calls = _capture_new_mail(monkeypatch)
    refresh_unread_counts()  # бутстрап

    _mock_pop3(monkeypatch, [_test_email().as_bytes(), _test_email(subject="Новое").as_bytes()], uidls=["uidl-1", "uidl-2"])
    refresh_unread_counts()

    assert calls[0] == ([], 0)
    assert calls[1][1] == 1
    assert [m.subject for m in calls[1][0]] == ["Новое"]


def test_notify_new_mail_reaches_board_subscribed_to_mail_group(db, monkeypatch):
    board1 = _make_board(db, username="board1")
    board2 = _make_board(db, username="board2")
    member1 = _make_member(db)
    from app.models import NotificationGroup
    group = NotificationGroup(code="mail", roles="[]")
    group.users = [board1]
    db.add(group)
    db.commit()
    delivered = []
    monkeypatch.setattr(notifications, "_deliver", lambda user, event, subject, body, **kw: delivered.append((user.id, subject, body)))

    summary = mail_client.MessageSummary(
        uid="2", subject="Запрос", from_name="Администрация", from_addr="adm@example.com", to_addr=None,
        date=None, seen=False, flagged=False, has_attachments=False,
    )
    assert notifications.notify_new_mail([summary], 1) == 1

    assert [user_id for user_id, _s, _b in delivered] == [board1.id]
    assert delivered[0][1] == "Новое письмо от Администрация: «Запрос»"
    assert member1.id not in [user_id for user_id, _s, _b in delivered]


def test_compose_send_renders_markdown_as_html_alternative(db, client, monkeypatch):
    """Тулбар форматирования (compose.html) пишет markdown в textarea — на
    отправке (см. mailbox.py: compose) он рендерится в HTML тем же
    render_html, что и у новостей/вики, и уходит как html-альтернатива
    (см. mail_client.send_message), с исходным текстом как plain-fallback."""
    _make_board(db)
    _make_settings(db)
    fake_smtp = _mock_smtp(monkeypatch)
    login(client, "board1", "pass1234")

    resp = client.post("/mailbox/compose", data={
        "to": "someone@example.com", "subject": "Тема", "body": "**жирный** текст",
    })
    assert resp.get_json()["ok"] is True

    sent = fake_smtp.sent[0]
    html_part = sent.get_body(preferencelist=("html",))
    plain_part = sent.get_body(preferencelist=("plain",))
    assert html_part is not None
    assert "<strong>жирный</strong>" in html_part.get_content()
    assert "**жирный** текст" in plain_part.get_content()


def test_inbox_second_page_renders(db, client, monkeypatch):
    """Регрессия: «Вперёд» во «Входящих» давала 500 — шаблон считал номер
    страницы через request.args.get(..., type=int), а int в Jinja не
    определён (на первой странице параметра нет, type не вызывался)."""
    _make_board(db)
    _make_settings(db)
    _mock_imap(monkeypatch, {i: _test_email(subject=f"Письмо {i}", with_attachment=False).as_bytes() for i in range(1, 31)})
    login(client, "board1", "pass1234")

    resp = client.get("/mailbox/?page=2&page_size=25")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert "page=1&amp;" in html or "page=1&" in html  # «Назад» ведёт на первую
    assert "page=3" in html  # ссылка «Вперёд» (disabled — писем 30, страниц 2)


def test_download_eml_returns_raw_message(db, client, monkeypatch):
    _make_board(db)
    _make_settings(db)
    raw = _test_email(subject="Счёт на заказ 0161382282-0011").as_bytes()
    _mock_imap(monkeypatch, {1: raw})
    login(client, "board1", "pass1234")

    page = client.get("/mailbox/messages/1").get_data(as_text=True)
    assert "/mailbox/messages/1/eml" in page

    resp = client.get("/mailbox/messages/1/eml")
    assert resp.status_code == 200
    assert resp.mimetype == "message/rfc822"
    assert resp.get_data() == raw
    disposition = resp.headers["Content-Disposition"]
    assert disposition.startswith("attachment")
    assert ".eml" in disposition and "2026-09-04" in disposition
