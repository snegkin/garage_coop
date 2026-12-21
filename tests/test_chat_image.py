"""
Картинка в сообщении чата (вставка из буфера обмена): отправка, доступ к
файлу и копия в группы Telegram/MAX (app/board_chat.py, app/revision_chat.py).
"""
import io
import json

from PIL import Image

from app import messenger_outbox, telegram_bot
from app.models import BoardChatMessage, MessengerOutbox, RevisionChatMessage, RoleEnum

from tests.conftest import login, make_person, make_user
from tests.test_board_chat_bridge import MAX_GROUP, TG_GROUP, _board_user, _bridges
from tests.test_max_news import FakeMax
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
