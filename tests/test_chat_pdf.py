"""PDF в сообщениях чатов (app/chat_files.py): загрузка до 5 МБ, превью
первой страницы, копии в группы Telegram/MAX и обратно."""
import io
import shutil

import pytest

from app import chat_files, max_bot, messenger_outbox, telegram_bot
from app.models import BoardChatMessage, RevisionChatMessage

from tests.conftest import login
from tests.test_board_chat_bridge import MAX_GROUP, TG_GROUP, _board_user, _bridges
from tests.test_chat_image import _Download, _tg_get
from tests.test_max_news import FakeMax
from tests.test_max_notifications import _updates as _max_updates
from tests.test_member_chat import coop  # noqa: F401
from tests.test_revision_chat import _commission_member
from tests.test_telegram_notifications import FakeResponse


def _pdf():
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (60, 80), "white").save(buf, "PDF")
    return buf.getvalue()


def _send(client, chat="board-chat", data=None, name="Смета 2027.pdf", body=""):
    return client.post(f"/{chat}/messages", data={"body": body, "image": (io.BytesIO(data or _pdf()), name)})


@pytest.mark.skipif(shutil.which("pdftoppm") is None, reason="pdftoppm не установлен")
def test_pdf_with_preview(db, client):
    _board_user(db)
    login(client, "board1", "pass1234")
    message = _send(client).get_json()["message"]
    assert message["image_url"] is None and message["body_plain"] == "[Смета 2027.pdf]"
    file = message["file"]
    assert file["name"] == "Смета 2027.pdf" and file["size"] == len(_pdf())
    resp = client.get(file["url"])
    assert resp.mimetype == "application/pdf" and resp.headers["Content-Disposition"].startswith("inline")
    assert client.get(file["preview_url"]).mimetype == "image/jpeg"
    client.post(f"/board-chat/messages/{message['id']}/delete")
    assert client.get(file["url"]).status_code == client.get(file["preview_url"]).status_code == 404


def test_pdf_without_pdftoppm(db, client, monkeypatch):
    def missing(*args, **kwargs):
        raise FileNotFoundError("pdftoppm")
    monkeypatch.setattr(chat_files.subprocess, "run", missing)
    _board_user(db)
    login(client, "board1", "pass1234")
    file = _send(client).get_json()["message"]["file"]
    assert file["preview_url"] is None and client.get(file["url"]).status_code == 200


def test_size_limit_and_fake_pdf(db, client):
    _board_user(db)
    login(client, "board1", "pass1234")
    limit = chat_files.PDF_MAX_BYTES
    assert limit == 5 * 1024 * 1024
    resp = _send(client, data=b"%PDF-1.4" + b"0" * limit)
    assert resp.status_code == 400 and "5 МБ" in resp.get_json()["error"]
    assert _send(client, data=b"<script>alert(1)</script>").status_code == 400
    assert _send(client, name="a.docx").status_code == 400
    assert db.query(BoardChatMessage).count() == 0
    padded = _pdf()
    assert _send(client, data=padded + b"\n" * (limit - len(padded))).status_code == 200


def test_member_and_revision_chats(db, client, coop):  # noqa: F811
    _commission_member(db, "rev1")
    login(client, "ivan", "pass1234")
    file = _send(client, "member-chat").get_json()["message"]["file"]
    assert client.get(file["url"]).status_code == 200
    client.get("/auth/logout")
    assert client.get(file["url"]).status_code == 302
    login(client, "rev1", "pass1234")
    file = _send(client, "revision-chat").get_json()["message"]["file"]
    assert client.get(file["url"]).status_code == 200
    assert db.query(RevisionChatMessage).one().file_name == "Смета 2027.pdf"


def test_pdf_goes_to_groups(app, db, client, monkeypatch):
    _bridges(db)
    _board_user(db)
    login(client, "board1", "pass1234")
    fake = FakeMax(monkeypatch)
    calls = []

    def post(url, json=None, data=None, files=None, **kw):
        if "upload.example" in url:
            return fake.upload(url, files=files)
        calls.append((url.rsplit("/", 1)[-1], json or data, {k: v[0] for k, v in (files or {}).items()}))
        return FakeResponse(200, {"ok": True, "result": {"message_id": 40}})

    monkeypatch.setattr(telegram_bot.requests, "post", post)
    _send(client, body="смотрите")
    assert messenger_outbox.process(app.config["UPLOAD_FOLDER"]) == (2, 0)
    method, data, files = calls[0]
    assert (method, data["caption"], files) == ("sendDocument", "board1: смотрите", {"document": "Смета 2027.pdf"})
    assert fake.messages[0]["body"]["attachments"] == [{"type": "file", "payload": {"token": "file-Смета 2027.pdf"}}]


def test_pdf_comes_from_telegram(app, db, monkeypatch):
    _bridges(db, max_=False)

    def update(n):
        return {"update_id": n, "message": {
            "message_id": n, "chat": {"id": int(TG_GROUP)}, "from": {"id": 5001, "first_name": "Пётр"},
            "document": {"file_id": "d", "mime_type": "application/pdf", "file_name": "../акт.pdf"}}}
    _tg_get(monkeypatch, [update(1)], _Download(_pdf()))
    telegram_bot.poll_and_link_accounts()
    _tg_get(monkeypatch, [update(2)], _Download(b"%PDF-" + b"0" * chat_files.PDF_MAX_BYTES))
    telegram_bot.poll_and_link_accounts()
    first, big = db.query(BoardChatMessage).order_by(BoardChatMessage.id)
    assert (first.body, first.file_name) == ("", "акт.pdf") and first.image_filename.endswith(".pdf")
    assert (big.body, big.file_name, big.image_filename) == ("[вложение в Telegram]", None, None)


def test_pdf_comes_from_max(app, db, monkeypatch):
    _bridges(db)
    fake = FakeMax(monkeypatch)
    monkeypatch.setattr(max_bot.requests, "get", lambda url, **kw: _Download(_pdf()))
    _max_updates(monkeypatch, fake, {"updates": [{"update_type": "message_created", "message": {
        "sender": {"user_id": 42, "name": "Иван"}, "recipient": {"chat_id": int(MAX_GROUP), "chat_type": "chat"},
        "body": {"mid": "mid.1", "text": "акт", "attachments": [
            {"type": "file", "filename": "акт.pdf", "payload": {"url": "https://f.example/1"}}]}}}], "marker": 2})
    max_bot.poll_updates()
    message = db.query(BoardChatMessage).one()
    assert (message.body, message.file_name) == ("акт", "акт.pdf")
