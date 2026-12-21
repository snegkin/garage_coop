"""
Картинка в сообщении чата (вставка из буфера обмена): отправка, доступ к
файлу и копия в группы Telegram/MAX (app/board_chat.py, app/revision_chat.py).
"""
import io
import json

from PIL import Image

from app import max_bot, messenger_outbox, telegram_bot
from app.models import BoardChatMessage, MessengerOutbox, RevisionChatMessage, RoleEnum

from tests.conftest import login, make_person, make_user
from tests.test_board_chat_bridge import MAX_GROUP, TG_GROUP, _board_user, _bridges
from tests.test_max_news import FakeMax
from tests.test_max_notifications import _updates as _max_updates
from tests.test_revision_chat import _commission_member
from tests.test_telegram_notifications import FakeResponse


def _png():
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), "red").save(buf, "PNG")
    buf.seek(0)
    return buf


def _send(client, body="", name="screenshot.png", **data):
    return client.post("/board-chat/messages", data={"body": body, "image": (_png(), name), **data})


def test_image_without_text(db, client):
    _board_user(db)
    login(client, "board1", "pass1234")
    message = _send(client).get_json()["message"]
    assert (message["body"], message["body_plain"]) == ("", "[фото]")
    resp = client.get(message["image_url"])
    assert resp.status_code == 200 and resp.mimetype == "image/png"
    [shown] = client.get("/board-chat/messages").get_json()["messages"]
    assert shown["image_url"] == message["image_url"]


def test_image_closed_for_members_and_after_delete(db, client):
    _board_user(db)
    make_user(db, "member1", "pass1234", role=RoleEnum.MEMBER, person=make_person(db, full_name="Член"))
    db.commit()
    login(client, "board1", "pass1234")
    message = _send(client).get_json()["message"]
    client.post(f"/board-chat/messages/{message['id']}/delete")
    assert client.get(message["image_url"]).status_code == 404
    second = _send(client).get_json()["message"]
    client.get("/auth/logout")
    client.post("/auth/logout")
    login(client, "member1", "pass1234")
    assert client.get(second["image_url"]).status_code == 302


def test_bad_format_and_long_caption_rejected(db, client):
    _board_user(db)
    login(client, "board1", "pass1234")
    assert _send(client, name="page.svg").status_code == 400
    resp = _send(client, body="я" * 801)
    assert resp.status_code == 400 and "800" in resp.get_json()["error"]
    assert db.query(BoardChatMessage).count() == 0


def test_image_copied_to_groups_and_caption_edited(app, db, client, monkeypatch):
    _bridges(db)
    _board_user(db)
    login(client, "board1", "pass1234")
    first = client.post("/board-chat/messages", data={"body": "вопрос"}).get_json()["message"]
    fake = FakeMax(monkeypatch)
    calls = []

    def post(url, json=None, data=None, files=None, **kw):
        if "upload.example" in url:
            return fake.upload(url, files=files)
        calls.append((url.rsplit("/", 1)[-1], json or data, sorted(files or {})))
        return FakeResponse(200, {"ok": True, "result": {"message_id": 40 + len(calls)}})

    monkeypatch.setattr(telegram_bot.requests, "post", post)
    message = _send(client, body="**смотри**", reply_to_id=first["id"]).get_json()["message"]
    assert messenger_outbox.process(app.config["UPLOAD_FOLDER"]) == (4, 0)

    method, data, files = calls[1]
    assert (method, files) == ("sendPhoto", ["photo"])
    assert (data["chat_id"], data["caption"]) == (TG_GROUP, "board1: <b>смотри</b>")
    assert json.loads(data["reply_parameters"])["message_id"] == 41
    copy = db.query(MessengerOutbox).filter_by(channel="telegram", board_message_id=message["id"]).one()
    assert copy.external_id == "42"
    assert fake.messages[1]["params"] == {"chat_id": MAX_GROUP}
    assert fake.messages[1]["body"]["attachments"][0]["type"] == "image"

    # подпись можно и убрать совсем
    resp = client.post(f"/board-chat/messages/{message['id']}/edit", data={"body": ""})
    assert resp.status_code == 200
    messenger_outbox.process(app.config["UPLOAD_FOLDER"])
    assert calls[-1][0] == "editMessageCaption" and calls[-1][1]["caption"] == "board1"


def test_revision_chat_image(db, client):
    _commission_member(db, "rev1")
    login(client, "rev1", "pass1234")
    resp = client.post("/revision-chat/messages", data={"body": "", "image": (_png(), "s.png")})
    url = resp.get_json()["message"]["image_url"]
    assert client.get(url).status_code == 200
    assert db.query(RevisionChatMessage).count() == 1
    make_user(db, "member1", "pass1234", role=RoleEnum.MEMBER, person=make_person(db, full_name="Член"))
    db.commit()
    client.post("/auth/logout")
    login(client, "member1", "pass1234")
    assert client.get(url).status_code == 302


# --- Из групп на сайт ---

def _photo_message(message_id=6, **extra):
    return {"message_id": message_id, "chat": {"id": int(TG_GROUP)}, "from": {"id": 5001, "first_name": "Пётр"},
            "photo": [{"file_id": "small"}, {"file_id": "big"}], **extra}


class _Download:
    def __init__(self, content, status_code=200):
        self.content, self.status_code = content, status_code

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def iter_content(self, size):
        yield self.content


def _tg_get(monkeypatch, updates, download):
    urls = []

    def get(url, params=None, **kw):
        if url.endswith("/getUpdates"):
            return FakeResponse(200, {"ok": True, "result": updates})
        urls.append((url, params))
        if url.endswith("/getFile"):
            return FakeResponse(200, {"ok": True, "result": {"file_path": "photos/f.jpg"}})
        return download

    monkeypatch.setattr(telegram_bot.requests, "get", get)
    return urls


def test_telegram_photo_comes_to_site_and_max(app, db, client, monkeypatch):
    _bridges(db)
    _board_user(db)
    urls = _tg_get(monkeypatch, [{"update_id": 1, "message": _photo_message(caption="смотрите")},
                                 {"update_id": 2, "message": _photo_message(caption="смотрите")},
                                 {"update_id": 3, "edited_message": _photo_message(caption="правка")}],
                   _Download(_png().read()))
    telegram_bot.poll_and_link_accounts()

    message = db.query(BoardChatMessage).one()
    assert message.body == "правка" and message.image_filename.endswith(".png")
    assert urls == [("https://api.telegram.org/bot1:A/getFile", {"file_id": "big"}),
                    ("https://api.telegram.org/file/bot1:A/photos/f.jpg", None)]
    login(client, "board1", "pass1234")
    assert client.get(f"/board-chat/messages/{message.id}/image").status_code == 200
    fake = FakeMax(monkeypatch)
    messenger_outbox.process(app.config["UPLOAD_FOLDER"])
    assert fake.messages[0]["body"]["attachments"][0]["type"] == "image"


def test_failed_or_fake_photo_leaves_mark(app, db, monkeypatch):
    _bridges(db, max_=False)
    for n, download in enumerate((_Download(b"", 404), _Download(b"<script>"))):
        _tg_get(monkeypatch, [{"update_id": n + 1, "message": _photo_message(n + 1)}], download)
        telegram_bot.poll_and_link_accounts()
    assert [(m.body, m.image_filename) for m in db.query(BoardChatMessage)] == [("[вложение в Telegram]", None)] * 2


def test_max_photo_with_long_text_goes_to_telegram_separately(app, db, monkeypatch):
    _bridges(db)
    fake = FakeMax(monkeypatch)
    monkeypatch.setattr(max_bot.requests, "get", lambda url, **kw: _Download(_png().read()))
    image = {"type": "image", "payload": {"url": "https://i.example/1"}}
    text = "я" * 1500
    _max_updates(monkeypatch, fake, {"updates": [{"update_type": "message_created", "message": {
        "sender": {"user_id": 42, "name": "Иван"}, "recipient": {"chat_id": int(MAX_GROUP), "chat_type": "chat"},
        "body": {"mid": "mid.1", "text": text, "attachments": [image, image]}}}], "marker": 2})
    max_bot.poll_updates()
    message = db.query(BoardChatMessage).one()
    assert message.image_filename and message.body == text + "\n[ещё вложений в MAX: 1]"

    calls = []

    def post(url, json=None, data=None, files=None, **kw):
        calls.append((url.rsplit("/", 1)[-1], json or data))
        return FakeResponse(200, {"ok": True, "result": {"message_id": 40 + len(calls)}})

    monkeypatch.setattr(telegram_bot.requests, "post", post)
    assert messenger_outbox.process(app.config["UPLOAD_FOLDER"]) == (1, 0)
    assert [c[0] for c in calls] == ["sendMessage", "sendPhoto"]
    assert "caption" not in calls[1][1]
    assert db.query(MessengerOutbox).one().external_id == "41"
