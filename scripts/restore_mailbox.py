#!/usr/bin/env python3
"""
Восстановление почты правления из архива на IMAP-сервер.

Архив делает scripts/backup_mailbox.py: INSTANCE_DIR/mail_backup/
  imap/<папка>/<UIDVALIDITY>/<UID>.eml   (IMAP)
  pop3/<UIDL>.eml                        (POP3 — восстанавливается во «Входящие»)
Копии лежат на сервере, во внешнем бэкапе (restic на Яндекс.Диске) и на
компьютере председателя. Скрипт заливает письма обратно в любой
IMAP-ящик: тот же после аварии хостера или новый у другого почтовика.

Только стандартная библиотека Python 3 — запускается на любом компьютере,
сайт и его зависимости не нужны.

  python3 restore_mailbox.py /tmp/coop-restore/mail_backup \\
      --host imap.beget.com --user pravlenie@gm-voshod.ru --dry-run

Пароль — переменная окружения IMAP_PASSWORD или запрос с клавиатуры.

Повторный запуск безопасен: письмо, которое уже есть в папке назначения
(по Message-ID, а без него — по отпечатку содержимого), не загружается.
Отметки «прочитано» в архиве не хранятся: по умолчанию письма ставятся
прочитанными (--unseen — оставить непрочитанными). Дата письма в ящике —
из заголовка Date.

Папки: имя берётся из архива как есть. Служебные папки (Отправленные,
Корзина, Черновики, Спам) на новом сервере могут называться иначе — их
скрипт находит по специальным флагам сервера (\\Sent, \\Trash …).
Остальное — ключом --map "Старая=Новая" (имена по-русски, как в почтовом
клиенте; вложенность через «/»). --dry-run показывает, что куда пойдёт.
"""
import argparse
import base64
import email
import email.policy
import email.utils
import getpass
import hashlib
import imaplib
import os
import re
import ssl
import sys
import time

SPECIAL_USE = {
    "\\Sent": ("sent", "sent items", "sent messages", "отправленные"),
    "\\Trash": ("trash", "deleted", "deleted items", "deleted messages", "корзина", "удалённые", "удаленные"),
    "\\Drafts": ("drafts", "черновики"),
    "\\Junk": ("junk", "spam", "спам"),
}
_LIST_RE = re.compile(rb'\((?P<flags>[^)]*)\) (?:"(?P<delim>[^"]*)"|NIL) (?P<name>.+)$')


# --- modified UTF-7 (RFC 3501, 5.1.3): имена папок IMAP ----------------------

def mutf7_decode(name: str) -> str:
    def repl(match):
        chunk = match.group(1)
        if not chunk:
            return "&"
        data = chunk.replace(",", "/")
        data += "=" * (-len(data) % 4)
        return base64.b64decode(data).decode("utf-16-be")
    return re.sub(r"&([^-]*)-", repl, name)


def mutf7_encode(name: str) -> str:
    out, buf = [], []

    def flush():
        if buf:
            raw = "".join(buf).encode("utf-16-be")
            out.append("&" + base64.b64encode(raw).decode().rstrip("=").replace("/", ",") + "-")
            buf.clear()
    for ch in name:
        if 0x20 <= ord(ch) <= 0x7E:
            flush()
            out.append("&-" if ch == "&" else ch)
        else:
            buf.append(ch)
    flush()
    return "".join(out)


def _quote(folder: str) -> str:
    return '"' + folder.replace("\\", "\\\\").replace('"', '\\"') + '"'


# --- архив ------------------------------------------------------------------

def archive_folders(root: str) -> dict[str, list[str]]:
    """{имя папки на старом сервере (mUTF-7): [пути .eml]}."""
    result: dict[str, list[str]] = {}
    imap_root = os.path.join(root, "imap")
    if os.path.isdir(imap_root):
        for folder in sorted(os.listdir(imap_root)):
            folder_dir = os.path.join(imap_root, folder)
            if not os.path.isdir(folder_dir):
                continue
            files = []
            for uidvalidity in sorted(os.listdir(folder_dir)):
                sub = os.path.join(folder_dir, uidvalidity)
                if os.path.isdir(sub):
                    names = [n for n in os.listdir(sub) if n.endswith(".eml")]
                    files += [os.path.join(sub, n) for n in sorted(names, key=lambda n: (len(n), n))]
            if files:
                result[folder] = files
    pop3 = os.path.join(root, "pop3")
    if os.path.isdir(pop3):
        files = sorted(os.path.join(pop3, n) for n in os.listdir(pop3) if n.endswith(".eml"))
        if files:
            result.setdefault("INBOX", []).extend(files)
    return result


def message_key(raw: bytes) -> str:
    """Message-ID, без него — отпечаток заголовков From/Date/Subject и тела."""
    msg = email.message_from_bytes(raw, policy=email.policy.compat32)
    mid = (msg.get("Message-ID") or "").strip()
    if mid:
        return mid.lower()
    return "sha1:" + hashlib.sha1(raw.replace(b"\r\n", b"\n").strip()).hexdigest()


def message_time(raw: bytes) -> float | None:
    msg = email.message_from_bytes(raw, policy=email.policy.compat32)
    try:
        parsed = email.utils.parsedate_to_datetime(msg.get("Date"))
    except (TypeError, ValueError, IndexError):
        return None
    return parsed.timestamp() if parsed else None


# --- сервер назначения -------------------------------------------------------

def server_folders(conn) -> tuple[dict[str, str], str]:
    """({имя mUTF-7: флаги в нижнем регистре}, разделитель)."""
    typ, data = conn.list()
    if typ != "OK":
        raise SystemExit(f"LIST не удался: {data!r}")
    folders, delim = {}, "/"
    for line in data:
        if not isinstance(line, bytes):
            continue
        match = _LIST_RE.match(line)
        if not match:
            continue
        name = match.group("name").strip()
        if name.startswith(b'"') and name.endswith(b'"'):
            name = name[1:-1].replace(b'\\"', b'"').replace(b"\\\\", b"\\")
        folders[name.decode("ascii", "replace")] = match.group("flags").decode("ascii", "replace").lower()
        if match.group("delim"):
            delim = match.group("delim").decode("ascii", "replace")
    return folders, delim


def plan_targets(source: list[str], target_folders: dict[str, str], target_delim: str,
                 mapping: dict[str, str]) -> dict[str, str]:
    """{папка архива: папка на новом сервере} (обе — mUTF-7)."""
    special = {}
    for flag in SPECIAL_USE:
        found = next((name for name, flags in target_folders.items() if flag.lower() in flags), None)
        if found:
            special[flag] = found
    nested_in_inbox = any(name.upper().startswith("INBOX" + target_delim) for name in target_folders)
    plan = {}
    for folder in source:
        human = mutf7_decode(re.sub(r"~[0-9a-f]{8}$", "", folder))
        if human in mapping:
            plan[folder] = mutf7_encode(mapping[human].replace("/", target_delim))
            continue
        if human.upper() == "INBOX":
            plan[folder] = "INBOX"
            continue
        leaf = re.split(r"[./]", human)[-1].strip().lower()
        flag = next((f for f, names in SPECIAL_USE.items() if leaf in names), None)
        if flag and flag in special:
            plan[folder] = special[flag]
            continue
        # «INBOX.Отчёты» (Beget, разделитель «.») → «Отчёты», если новый
        # сервер не держит папки внутри INBOX (Яндекс, Mail.ru); вложенность
        # сохраняется с разделителем нового сервера.
        parts = [p for p in re.split(r"[./]", human) if p]
        if len(parts) > 1 and parts[0].upper() == "INBOX" and not nested_in_inbox:
            parts = parts[1:]
        plan[folder] = mutf7_encode(target_delim.join(parts) or human)
    return plan


def existing_keys(conn, folder: str) -> set[str]:
    typ, _ = conn.select(_quote(folder), readonly=True)
    if typ != "OK":
        return set()
    typ, data = conn.uid("SEARCH", None, "ALL")
    uids = (data[0] or b"").split() if typ == "OK" and data else []
    keys = set()
    for start in range(0, len(uids), 200):
        batch = b",".join(uids[start:start + 200]).decode()
        typ, data = conn.uid("FETCH", batch, "(BODY.PEEK[])")
        if typ != "OK":
            continue
        for item in data:
            if isinstance(item, tuple) and len(item) >= 2:
                keys.add(message_key(item[1]))
    return keys


def connect(args):
    if args.starttls:
        conn = imaplib.IMAP4(args.host, args.port or 143)
        conn.starttls(ssl_context=ssl.create_default_context())
    else:
        conn = imaplib.IMAP4_SSL(args.host, args.port or 993, ssl_context=ssl.create_default_context())
    password = os.environ.get("IMAP_PASSWORD") or getpass.getpass(f"Пароль {args.user}: ")
    conn.login(args.user, password)
    return conn


def restore(conn, root: str, mapping: dict[str, str], dry_run: bool, seen: bool, log=print) -> dict:
    source = archive_folders(root)
    if not source:
        raise SystemExit(f"В {root} нет писем (ожидается imap/… или pop3/…)")
    target_folders, delim = server_folders(conn)
    plan = plan_targets(list(source), target_folders, delim, mapping)
    total = {"uploaded": 0, "skipped": 0, "failed": 0}
    for folder, files in source.items():
        target = plan[folder]
        log(f"{mutf7_decode(folder)} → {mutf7_decode(target)}: писем в архиве {len(files)}")
        if dry_run:
            continue
        if target not in target_folders:
            typ, data = conn.create(_quote(target))
            if typ != "OK":
                log(f"  не удалось создать папку: {data!r}, пропущена")
                total["failed"] += len(files)
                continue
            conn.subscribe(_quote(target))
            target_folders[target] = ""
        have = existing_keys(conn, target)
        uploaded = skipped = 0
        for path in files:
            with open(path, "rb") as fh:
                raw = fh.read()
            key = message_key(raw)
            if key in have:
                skipped += 1
                continue
            when = message_time(raw)
            typ, data = conn.append(_quote(target), "(\\Seen)" if seen else None,
                                    imaplib.Time2Internaldate(when if when else time.time()), raw)
            if typ != "OK":
                log(f"  {os.path.basename(path)}: сервер отказал: {data!r}")
                total["failed"] += 1
                continue
            have.add(key)
            uploaded += 1
        log(f"  загружено {uploaded}, уже было {skipped}")
        total["uploaded"] += uploaded
        total["skipped"] += skipped
    return total


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Восстановить почту из архива mail_backup на IMAP-сервер.")
    parser.add_argument("archive", help="каталог mail_backup (внутри — imap/ и/или pop3/)")
    parser.add_argument("--host", required=True, help="IMAP-сервер, например imap.beget.com")
    parser.add_argument("--user", required=True, help="логин ящика, обычно адрес почты")
    parser.add_argument("--port", type=int, help="порт (по умолчанию 993, со --starttls — 143)")
    parser.add_argument("--starttls", action="store_true", help="порт 143 со STARTTLS вместо SSL")
    parser.add_argument("--map", action="append", default=[], metavar="СТАРАЯ=НОВАЯ",
                        help="куда класть папку (имена как в почтовом клиенте); можно несколько раз")
    parser.add_argument("--unseen", action="store_true", help="не помечать письма прочитанными")
    parser.add_argument("--dry-run", action="store_true", help="только показать, что куда пойдёт")
    args = parser.parse_args(argv)
    mapping = {}
    for item in args.map:
        old, sep, new = item.partition("=")
        if not sep:
            parser.error(f"--map ждёт СТАРАЯ=НОВАЯ, а не {item!r}")
        mapping[old.strip()] = new.strip()
    conn = connect(args)
    try:
        total = restore(conn, args.archive, mapping, args.dry_run, seen=not args.unseen)
    finally:
        try:
            conn.logout()
        except Exception:
            pass
    if not args.dry_run:
        print(f"Готово: загружено {total['uploaded']}, уже было {total['skipped']}, ошибок {total['failed']}")
    return 1 if total["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
