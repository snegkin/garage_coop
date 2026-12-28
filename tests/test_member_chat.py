"""
Общий чат членов (app/member_chat.py) и выключатели обоих чатов в «Разделах
сайта» (app/features.py: member_chat, board_chat).
"""
import datetime as dt
import io

import pytest

from app import board_chat, notifications
from app.models import (
    AuditLog, BoardChatMessage, Cooperative, MemberChatMessage, MemberChatReaction, RoleEnum, TelegramSettings,
)

from tests.conftest import login, make_person, make_user


@pytest.fixture
def coop(db):
    item = Cooperative(full_name="ГСК «Тест»", inn="7610037501", kpp="761001001", ogrn="1027600000000",
                       disabled_features="+member_chat")
    db.add(item)
    make_user(db, "ivan", "pass1234", role=RoleEnum.MEMBER, person=make_person(db, "Иванов Иван"))
    make_user(db, "petr", "pass1234", role=RoleEnum.MEMBER, person=make_person(db, "Петров Пётр"))
    make_user(db, "boss", "pass1234", role=RoleEnum.BOARD, person=make_person(db, "Правленец"))
    db.commit()
    return item


def _send(client, body="Привет", **extra):
    resp = client.post("/member-chat/messages", data={"body": body, **extra})
    assert resp.status_code == 200
    return resp.get_json()["message"]


def _relogin(client, username):
    client.get("/auth/logout")
    login(client, username, "pass1234")


def _set(db, coop, value):
    coop.disabled_features = value
    db.commit()


def test_off_by_default(client, db, coop):
    _set(db, coop, None)
    login(client, "boss", "pass1234")
    body = client.get("/garages/").get_data(as_text=True)
    assert 'id="memberChatWidget"' not in body
    assert 'id="boardChatWidget"' in body
    assert client.get("/member-chat/messages").status_code == 404
    assert 'name="notify_member_chat"' not in client.get("/cabinet/profile").get_data(as_text=True)


def test_anonymous_has_no_access(client, db, coop):
    assert client.get("/member-chat/messages").status_code == 302
    assert 'id="memberChatWidget"' not in client.get("/").get_data(as_text=True)


def test_members_talk_and_unread_badge(client, db, coop):
    login(client, "ivan", "pass1234")
    first = _send(client, "**Здравствуйте**")
    assert first["is_mine"] and "Здравствуйте</" in first["body_html"]
    _relogin(client, "petr")
    page = client.get("/cabinet/profile").get_data(as_text=True)
    assert 'id="boardChatWidget"' not in page and "canPin: false" in page
    assert 'id="memberChatBadge" class="chat-widget-badge ">1<' in page
    data = client.get("/member-chat/messages").get_json()
    assert [m["author_name"] for m in data["messages"]] == ["ivan"]
    assert not data["messages"][0]["can_edit"] and not data["messages"][0]["can_delete"]
    assert 'class="chat-widget-badge d-none">0<' in client.get("/cabinet/profile").get_data(as_text=True)
    answer = _send(client, "И вам", reply_to_id=first["id"], reply_quote="Здрав")
    assert answer["reply_to"]["body"] == "Здрав"


def test_member_cannot_touch_others_messages(client, db, coop):
    login(client, "ivan", "pass1234")
    url = f"/member-chat/messages/{_send(client)['id']}"
    _relogin(client, "petr")
    assert client.post(f"{url}/edit", data={"body": "x"}).status_code == 403
    assert client.post(f"{url}/delete").status_code == 403
    assert client.post(f"{url}/pin").status_code == 302
    message = db.query(MemberChatMessage).one()
    assert message.deleted_at is None and message.pinned_at is None and message.body == "Привет"


def test_edit_react_delete_own(client, db, coop):
    login(client, "ivan", "pass1234")
    message = _send(client)
    url = f"/member-chat/messages/{message['id']}"
    assert client.post(f"{url}/edit", data={"body": "Правка"}).get_json()["message"]["edited"]
    assert client.post(f"{url}/react", data={"emoji": "👍"}).get_json()["reactions"][0]["mine"]
    assert client.post(f"{url}/react", data={"emoji": "x"}).status_code == 400
    changed = client.get(f"/member-chat/messages?after_id={message['id']}").get_json()["changed"]
    assert changed[0]["body"] == "Правка" and changed[0]["reactions"][0]["count"] == 1
    client.post(f"{url}/react", data={"emoji": "👍"})
    assert db.query(MemberChatReaction).count() == 0
    assert client.post(f"{url}/delete").status_code == 200
    data = client.get("/member-chat/messages").get_json()
    assert data["messages"] == [] and data["deleted_ids"] == [message["id"]]
    assert db.query(AuditLog).filter_by(action="member_chat.delete").count() == 0


def test_board_moderates(client, db, coop):
    login(client, "ivan", "pass1234")
    a, b = _send(client, "раз"), _send(client, "два")
    _relogin(client, "boss")
    page = client.get("/garages/").get_data(as_text=True)
    assert 'id="memberChatToggle" class="chat-widget-bubble chat-widget-bubble--second"' in page and "canPin: true" in page
    client.post(f"/member-chat/messages/{a['id']}/pin")
    client.post(f"/member-chat/messages/{b['id']}/pin")
    assert client.get("/member-chat/messages").get_json()["pinned"]["id"] == b["id"]
    assert db.query(MemberChatMessage).filter(MemberChatMessage.pinned_at.isnot(None)).count() == 1
    client.post(f"/member-chat/messages/{b['id']}/unpin")
    assert client.get("/member-chat/messages").get_json()["pinned"] is None
    assert client.post(f"/member-chat/messages/{a['id']}/delete").status_code == 200
    assert db.query(AuditLog).filter_by(action="member_chat.delete").count() == 1


def test_image(client, db, coop):
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (4, 4)).save(buf, "PNG")
    buf.seek(0)
    login(client, "ivan", "pass1234")
    resp = client.post("/member-chat/messages", data={"body": "", "image": (buf, "a.png")})
    url = resp.get_json()["message"]["image_url"]
    assert client.get(url).status_code == 200
    client.get("/auth/logout")
    assert client.get(url).status_code == 302


def test_digest_once_until_visit(client, db, coop, monkeypatch):
    sent = []
    monkeypatch.setattr(notifications, "notify", lambda user, event, *a, **k: sent.append((user.username, event)))
    login(client, "ivan", "pass1234")
    from app.models import User
    petr = db.query(User).filter_by(username="petr").one()
    petr.notify_member_chat = True

    def post(minutes):
        _send(client)
        message = db.query(MemberChatMessage).order_by(MemberChatMessage.id.desc()).first()
        message.created_at = dt.datetime.utcnow() - dt.timedelta(minutes=minutes)
        db.commit()

    post(5)
    assert notifications.run_member_chat_digest() == 0
    post(20)
    assert notifications.run_member_chat_digest() == 1
    post(15)
    assert notifications.run_member_chat_digest() == 0  # ещё не заходил
    petr.member_chat_read_at = dt.datetime.utcnow()
    petr.member_chat_notified_at = dt.datetime.utcnow() - dt.timedelta(hours=1)
    db.commit()
    assert notifications.run_member_chat_digest() == 0
    petr.member_chat_read_at = dt.datetime.utcnow() - dt.timedelta(minutes=30)
    db.commit()
    assert notifications.run_member_chat_digest() == 1
    assert sent == [("petr", "member_chat")] * 2
    _set(db, coop, None)
    petr.member_chat_notified_at = None
    db.commit()
    assert notifications.run_member_chat_digest() == 0


def test_board_chat_switched_off(client, db, coop, monkeypatch):
    boss_message = BoardChatMessage(author_id=1, body="старое", created_at=dt.datetime.utcnow() - dt.timedelta(hours=1))
    db.add(boss_message)
    db.add(TelegramSettings(board_chat_id="-100123"))
    db.commit()
    monkeypatch.setattr("app.telegram_bot.is_configured", lambda s: s is not None)
    monkeypatch.setattr(notifications, "notify", lambda *a, **k: None)
    assert board_chat.is_board_chat("telegram", "-100123")
    _set(db, coop, "board_chat,+member_chat")
    assert not board_chat.is_board_chat("telegram", "-100123")
    assert notifications.run_board_chat_digest() == 0
    login(client, "boss", "pass1234")
    page = client.get("/cabinet/profile").get_data(as_text=True)
    assert 'id="boardChatWidget"' not in page and 'name="notify_board_chat"' not in page
    assert 'id="memberChatToggle" class="chat-widget-bubble"' in page
    assert client.get("/board-chat/messages").status_code == 404
    # сохранение профиля не сбрасывает подписку, галочки которой на странице нет
    assert client.post("/cabinet/profile/notifications", data={}).status_code == 302
    from app.models import User
    assert db.query(User).filter_by(username="boss").one().notify_board_chat is True
    _set(db, coop, None)
    assert client.get("/board-chat/messages").status_code == 200
