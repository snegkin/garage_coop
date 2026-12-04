"""
Правка новости на сайте -> новый текст её постов в Telegram и MAX
(messenger_outbox.enqueue_news_edit, kind="news_edit").
"""
from app import messenger_outbox, telegram_bot
from app.models import MessengerOutbox, MessengerOutboxStatus, News

from tests.test_max_news import FakeMax, _settings as _max_settings
from tests.test_telegram_news import (
    FakeResponse, _login_board, _news_with_files, _process, _settings as _tg_settings,
)

URL = "https://coop.example/news/1"


def _fake_telegram(monkeypatch):
    sent = []

    def fake_post(url, json=None, data=None, files=None, timeout=None, proxies=None):
        method = url.rsplit("/", 1)[-1]
        sent.append({"method": method, "json": json, "data": data})
        if method == "sendMediaGroup":
            result = [{"message_id": 50}, {"message_id": 51}]
        else:
            result = {"message_id": 40 + len(sent)}
        return FakeResponse(200, {"ok": True, "result": result})

    monkeypatch.setattr(telegram_bot.requests, "post", fake_post)
    return sent


def _send(app, db, item, channel="telegram"):
    out = messenger_outbox.enqueue_news(item, URL, channel=channel)
    db.commit()
    _process(app)
    db.refresh(out)
    assert out.status == MessengerOutboxStatus.SENT
    return out


def _edit(client, item, title="Новый заголовок", body="Новый текст"):
    return client.post(f"/news/{item.id}/edit", data={"title": title, "body": body})


def test_text_post_edited(app, db, client, monkeypatch):
    _tg_settings(db)
    sent = _fake_telegram(monkeypatch)
    item = News(title="Старый", body="Старый текст")
    db.add(item)
    db.commit()
    out = _send(app, db, item)
    assert out.external_id == "41" and out.chat_id == "-1001234567890"

    _login_board(db, client)
    assert _edit(client, item).status_code == 302
    _edit(client, item, body="Ещё новее")  # вторая правка до отправки — та же запись
    assert db.query(MessengerOutbox).filter_by(kind="news_edit").count() == 1
    assert _process(app) == (1, 0)

    edit = sent[-1]
    assert edit["method"] == "editMessageText"
    assert edit["json"]["message_id"] == 41 and edit["json"]["chat_id"] == "-1001234567890"
    assert "Новый заголовок" in edit["json"]["text"] and "Ещё новее" in edit["json"]["text"]


def test_album_caption_edited_and_truncated(app, db, client, monkeypatch):
    _tg_settings(db)
    sent = _fake_telegram(monkeypatch)
    item = _news_with_files(app, db, "Короткий", [("a.jpg", b"A", False), ("b.jpg", b"B", False)])
    out = _send(app, db, item)
    assert out.external_id == "c:50"

    _login_board(db, client)
    long_body = "\n\n".join(f"Абзац {n} " + "слово " * 40 for n in range(10))
    _edit(client, item, body=long_body)
    _process(app)

    edit = sent[-1]
    assert edit["method"] == "editMessageCaption" and edit["json"]["message_id"] == 50
    assert telegram_bot._visible_length(edit["json"]["caption"]) <= telegram_bot.CAPTION_LIMIT
    assert "Абзац 0" in edit["json"]["caption"] and "Читать на сайте" in edit["json"]["caption"]


def test_not_modified_is_not_error(app, db, monkeypatch):
    settings = _tg_settings(db)
    monkeypatch.setattr(telegram_bot.requests, "post", lambda *a, **kw: FakeResponse(
        400, {"ok": False}, text="Bad Request: message is not modified"))
    item = News(title="Т", body="Б")
    db.add(item)
    db.commit()
    telegram_bot.edit_news(settings, "-1", "41", item, URL)  # не падает


def test_pending_news_needs_no_edit(app, db, client, monkeypatch):
    _tg_settings(db)
    item = News(title="Старый", body="Текст")
    db.add(item)
    db.commit()
    messenger_outbox.enqueue_news(item, URL)
    db.commit()

    _login_board(db, client)
    _edit(client, item)
    assert db.query(MessengerOutbox).filter_by(kind="news_edit").count() == 0


def test_old_post_without_id_warns(app, db, client):
    _tg_settings(db)
    item = News(title="Старый", body="Текст")
    db.add(item)
    db.commit()
    db.add(MessengerOutbox(kind="news", channel="telegram", news=item, url=URL,
                           status=MessengerOutboxStatus.SENT, steps_done=1))
    db.commit()

    _login_board(db, client)
    resp = client.post(f"/news/{item.id}/edit", data={"title": "Т", "body": "Б"}, follow_redirects=True)
    assert "текст не изменится" in resp.get_data(as_text=True)
    assert db.query(MessengerOutbox).filter_by(kind="news_edit").count() == 0


def test_max_post_edited_without_touching_images(app, db, client, monkeypatch):
    _max_settings(db)
    fake = FakeMax(monkeypatch)
    item = _news_with_files(app, db, "Текст", [("a.jpg", b"A", False)])
    out = _send(app, db, item, channel="max")
    assert out.external_id == "m1"

    _login_board(db, client)
    _edit(client, item, body="Поправленный текст")
    assert _process(app) == (1, 0)

    method, path, params, body, _headers = fake.calls[-1]
    assert (method, path, params) == ("PUT", "/messages", {"message_id": "m1"})
    assert "Поправленный текст" in body["text"] and "attachments" not in body
