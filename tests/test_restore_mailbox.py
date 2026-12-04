"""scripts/restore_mailbox.py — восстановление архива почты на IMAP-сервер."""
import importlib.util
import os
import pathlib

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "restore_mailbox", pathlib.Path(__file__).resolve().parent.parent / "scripts" / "restore_mailbox.py")
rm = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(rm)


def _eml(mid, subject, date="Thu, 26 Nov 2026 19:44:50 +0000"):
    head = f"Message-ID: <{mid}>\r\n" if mid else ""
    return (head + f"From: a@example.com\r\nTo: b@example.com\r\nSubject: {subject}\r\nDate: {date}\r\n\r\nтело\r\n"
            ).encode("utf-8")


def _archive(tmp_path, folders):
    root = tmp_path / "mail_backup"
    for folder, messages in folders.items():
        d = root / "imap" / folder / "1700000000"
        d.mkdir(parents=True)
        for uid, raw in enumerate(messages, 1):
            (d / f"{uid}.eml").write_bytes(raw)
    return str(root)


class FakeImap:
    def __init__(self, folders, delim):
        self.delim = delim
        self.boxes = {name: [] for name in folders}
        self.flags = dict(folders)
        self.appended = []
        self.selected = None

    def list(self):
        return "OK", [f'({self.flags[n]}) "{self.delim}" "{n}"'.encode() for n in self.boxes]

    def select(self, name, readonly=False):
        name = name.strip('"')
        if name not in self.boxes:
            return "NO", [b"no such"]
        self.selected = name
        return "OK", [str(len(self.boxes[name])).encode()]

    def uid(self, command, *args):
        box = self.boxes[self.selected]
        if command == "SEARCH":
            return "OK", [" ".join(str(i + 1) for i in range(len(box))).encode() or b""]
        uids = [int(u) for u in args[0].split(",")]
        return "OK", [(f"{u} (UID {u} BODY[] {{1}}".encode(), box[u - 1]) for u in uids]

    def create(self, name):
        self.boxes[name.strip('"')] = []
        self.flags[name.strip('"')] = ""
        return "OK", [b""]

    def subscribe(self, name):
        return "OK", [b""]

    def append(self, name, flags, date_time, raw):
        self.boxes[name.strip('"')].append(raw)
        self.appended.append((name.strip('"'), flags))
        return "OK", [b""]


def test_mutf7_roundtrip():
    assert rm.mutf7_encode("Отправленные") == "&BB4EQgQ,BEAEMAQyBDsENQQ9BD0ESwQ1-"
    for name in ("Отправленные", "INBOX.Отчёты ТНС", "A&B", "Архив/2026"):
        assert rm.mutf7_decode(rm.mutf7_encode(name)) == name


def test_restore_back_to_beget_like_server_skips_existing(tmp_path):
    root = _archive(tmp_path, {
        "INBOX": [_eml("1@x", "Счёт"), _eml("2@x", "Акт"), _eml(None, "без id")],
        "INBOX.Sent": [_eml("3@x", "Ответ")],
        "INBOX.Drafts": [],
    })
    server = FakeImap({"INBOX": "\\HasChildren", "INBOX.Sent": "\\Sent", "INBOX.Trash": "\\Trash"}, ".")
    server.boxes["INBOX"].append(_eml("1@x", "Счёт"))  # уже на сервере

    total = rm.restore(server, root, {}, dry_run=False, seen=True, log=lambda m: None)
    assert total == {"uploaded": 3, "skipped": 1, "failed": 0}
    assert len(server.boxes["INBOX"]) == 3 and len(server.boxes["INBOX.Sent"]) == 1
    assert all(flags == "(\\Seen)" for _f, flags in server.appended)

    # Повторный запуск ничего не добавляет, даже письмо без Message-ID.
    again = rm.restore(server, root, {}, dry_run=False, seen=True, log=lambda m: None)
    assert again["uploaded"] == 0 and again["skipped"] == 4


def test_restore_to_yandex_like_server_maps_special_folders_and_nesting(tmp_path):
    sent = rm.mutf7_encode("Отправленные")
    root = _archive(tmp_path, {
        "INBOX": [_eml("1@x", "a")],
        "INBOX.Sent": [_eml("2@x", "b")],
        "INBOX.Trash": [_eml("3@x", "c")],
        rm.mutf7_encode("INBOX.ТНС"): [_eml("4@x", "d")],
    })
    server = FakeImap({"INBOX": "", sent: "\\Sent", "Trash": "\\Trash"}, "|")
    lines = []
    rm.restore(server, root, {}, dry_run=True, seen=True, log=lines.append)
    assert "Sent → Отправленные" in "\n".join(lines).replace("INBOX.", "")
    assert server.appended == []  # dry-run ничего не грузит

    rm.restore(server, root, {}, dry_run=False, seen=True, log=lambda m: None)
    assert len(server.boxes[sent]) == 1 and len(server.boxes["Trash"]) == 1
    assert len(server.boxes[rm.mutf7_encode("ТНС")]) == 1  # без INBOX. — Яндекс не вкладывает в INBOX


def test_map_option_overrides_target(tmp_path):
    root = _archive(tmp_path, {"INBOX.Sent": [_eml("1@x", "a")]})
    server = FakeImap({"INBOX": "", "Sent": "\\Sent"}, "/")
    rm.restore(server, root, {"INBOX.Sent": "Архив/Отправленные Beget"}, dry_run=False, seen=False,
               log=lambda m: None)
    target = rm.mutf7_encode("Архив/Отправленные Beget")
    assert len(server.boxes[target]) == 1
    assert server.appended[0][1] is None  # --unseen


def test_empty_archive_is_an_error(tmp_path):
    os.makedirs(tmp_path / "mail_backup")
    with pytest.raises(SystemExit):
        rm.restore(FakeImap({"INBOX": ""}, "/"), str(tmp_path / "mail_backup"), {}, False, True, log=lambda m: None)
