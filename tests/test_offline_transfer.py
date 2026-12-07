"""Обмен оффлайн-страницы с сервером файлом через бота MAX (app/offline_transfer.py)."""
import base64
import datetime as dt
import gzip
import json
from decimal import Decimal

import pytest

from app import features, max_commands, max_router, offline_transfer
from app.models import ElectricityReading, FieldEntry, MaxUserRoute, MeterPhoto, RoleEnum, User
from tests.test_max_commands import BOARD_MAX, TODAY, Bot, _world
from tests.test_max_news import FakeResponse

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64


@pytest.fixture(autouse=True)
def max_transfer_on(monkeypatch):
    """Обмен файлом через MAX — запасной канал, по умолчанию выключен
    (features.DEFAULT_OFF); здесь проверяем его самого."""
    monkeypatch.setattr(features, "DEFAULT_OFF", set())


def _key(app, db, username="boarduser"):
    with app.test_request_context("/"):
        user = db.query(User).filter_by(username=username).one()
        key = offline_transfer.transfer_key(user)
        db.commit()
    return key


def _packet(key, user_id, entries, coop=None, version=1):
    return offline_transfer.seal({"type": "coop-entries", "version": version, "coop": coop, "user_id": user_id,
                                  "created_at": "2026-12-04T10:00:00", "entries": entries},
                                 base64.b64decode(key))


def _reading(uid, garage_id, value, photo=None, day=None):
    return {"uuid": uid, "kind": "reading", "captured_at": "2026-12-04T10:00:00", "photo": photo,
            "payload": {"garage_id": garage_id, "meter_number": "SN-1", "value": value,
                        "date": (day or TODAY).isoformat()}}


class FileBot(Bot):
    """Бот, которому присылают файлы: содержимое по адресу вложения."""

    def __init__(self, monkeypatch):
        super().__init__(monkeypatch)
        self.files = {}
        monkeypatch.setattr(max_commands, "_download", lambda url, limit: self.files[url])

    def send_file(self, name, data, user=BOARD_MAX, text=""):
        url = f"https://files.example/{len(self.files)}"
        self.files[url] = data
        self.batch["updates"].append({"update_type": "message_created", "message": {
            "sender": {"user_id": user}, "recipient": {"chat_id": 5, "chat_type": "dialog"},
            "body": {"text": text, "attachments": [{"type": "file", "filename": name, "payload": {"url": url}}]}}})
        from app import max_bot
        max_bot.poll_updates()

    def texts(self):
        return [m["body"].get("text") or "" for m in self.fake.messages]

    def reply(self, key):
        name, data = self.fake.uploads[-1][1], self.fake.uploads[-1][2]
        assert self.fake.messages[-1]["body"]["attachments"][0]["payload"]["token"] == f"file-{name}"
        return name, offline_transfer.unseal(data, base64.b64decode(key))


def test_seal_roundtrip_and_wrong_key():
    key = base64.b64decode(base64.b64encode(b"k" * 32))
    data = offline_transfer.seal({"a": "б"}, key)
    assert data.startswith(offline_transfer.MAGIC) and "б".encode() not in data
    assert offline_transfer.unseal(data, key) == {"a": "б"}
    try:
        offline_transfer.unseal(data, b"x" * 32)
        raise AssertionError("чужой ключ расшифровал")
    except offline_transfer.TransferError as exc:
        assert "не расшифровался" in str(exc)


def test_plain_json_inside_is_accepted():
    """Браузер без CompressionStream шифрует JSON без сжатия."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    key = b"k" * 32
    nonce = b"n" * 12
    data = offline_transfer.MAGIC + nonce + AESGCM(key).encrypt(nonce, b'{"x":1}', offline_transfer.MAGIC)
    assert offline_transfer.unseal(data, key) == {"x": 1}


def test_file_code():
    assert offline_transfer.file_code("a2__zapisi-20261204-100000.coop") == "a2"
    assert offline_transfer.file_code("zapisi-20261204-100000.coop") == ""
    assert offline_transfer.file_code("photo.jpg") is None


def test_snapshot_has_transfer_key(client, db, app):
    from tests.conftest import login, make_user
    make_user(db, "snapboard", "pw", RoleEnum.BOARD)
    db.commit()
    login(client, "snapboard", "pw")
    data = client.get("/offline/snapshot.json").get_json()
    key = data["user"]["transfer_key"]
    assert len(base64.b64decode(key)) == 32 and "code" in data["coop"]
    assert client.get("/offline/snapshot.json").get_json()["user"]["transfer_key"] == key  # вычисляется так же


def test_transfer_key_derived_and_rotated(client, db, app):
    """Ключ не хранится: свой у каждого, зависит от ключа сайта, меняется
    при сбросе пароля и отключении доступа."""
    from tests.conftest import login, make_person, make_user
    a = make_user(db, "keya", "pw", RoleEnum.BOARD)
    b = make_user(db, "keyb", "pw", RoleEnum.BOARD)
    person = make_person(db, "Ключев Пётр")
    b.person_id = person.id
    make_user(db, "chair", "pw", RoleEnum.CHAIRMAN)
    db.commit()
    with app.test_request_context("/"):
        ka, kb = offline_transfer.transfer_key(a), offline_transfer.transfer_key(b)
        assert ka != kb and len(base64.b64decode(ka)) == 32
        app.config["BANK_API_ENCRYPTION_KEY"] = "другой ключ сайта"
        try:
            assert offline_transfer.transfer_key(a) != ka
        finally:
            app.config["BANK_API_ENCRYPTION_KEY"] = None
        assert offline_transfer.transfer_key(a) == ka
        packet = offline_transfer.seal({"type": "x"}, base64.b64decode(kb))

    login(client, "chair", "pw")
    client.post(f"/persons/{person.id}/account/reset-password", data={"password": "новый-пароль"})
    db.refresh(b)
    with app.test_request_context("/"):
        kb2 = offline_transfer.transfer_key(b)
        assert kb2 != kb
        with pytest.raises(offline_transfer.TransferError):
            offline_transfer.unseal(packet, base64.b64decode(kb2))  # старый файл новым ключом не открыть

    client.post(f"/persons/{person.id}/account/toggle-active")
    db.refresh(b)
    assert not b.is_active
    with app.test_request_context("/"):
        assert offline_transfer.transfer_key(b) not in (kb, kb2)


def test_entries_by_file_applied_and_answered(app, db, monkeypatch):
    garage, meter = _world(db)
    garage_id = garage.id
    key = _key(app, db)
    user_id = db.query(User).filter_by(username="boarduser").one().id
    day = TODAY - dt.timedelta(days=3)
    data = _packet(key, user_id, [
        _reading("u-1", garage_id, "1150", photo="data:image/jpeg;base64," + base64.b64encode(JPEG).decode(), day=day),
        _reading("u-2", garage_id, "900"),  # меньше прежних — на разбор
    ])
    bot = FileBot(monkeypatch)
    with app.app_context():
        bot.send_file("zapisi-20261204-100000.coop", data)
        assert any("внесено 1" in t and "на разборе 1" in t for t in bot.texts())
        name, reply = bot.reply(key)
    assert name.endswith(".coop")
    assert reply["type"] == "coop-reply" and reply["user_id"] == user_id
    assert {r["uuid"]: r["status"] for r in reply["results"]} == {"u-1": "applied", "u-2": "review"}
    assert reply["snapshot"]["user"]["transfer_key"] == key and reply["etag"]
    snap_garage = next(g for g in reply["snapshot"]["garages"] if g["id"] == garage_id)
    assert snap_garage["meter"]["last_reading"] == "1150"
    reading = db.query(ElectricityReading).filter_by(reading=Decimal("1150")).one()
    assert reading.reading_date == day and "без сети" in reading.comment  # дата — с телефона
    assert db.query(FieldEntry).filter_by(uuid="u-1").one().photo_path

    # тот же файл ещё раз — второй раз не вносится, итоги прежние
    with app.app_context():
        bot.send_file("zapisi-20261204-100000.coop", data)
        _name, again = bot.reply(key)
    assert {r["uuid"]: r["status"] for r in again["results"]} == {"u-1": "applied", "u-2": "review"}
    assert db.query(ElectricityReading).filter_by(reading=Decimal("1150")).count() == 1


def test_foreign_or_broken_file_rejected(app, db, monkeypatch):
    from tests.conftest import make_person, make_user
    garage, _meter = _world(db)
    garage_id = garage.id
    key = _key(app, db)
    other = make_user(db, "otherboard", "pw", RoleEnum.BOARD, person=make_person(db, "Другой Правленец"))
    db.commit()
    other_key = _key(app, db, "otherboard")
    bot = FileBot(monkeypatch)
    with app.app_context():
        # сделан на телефоне другого человека — его ключом
        bot.send_file("zapisi-1.coop", _packet(other_key, other.id, [_reading("x-1", garage_id, "1200")]))
        assert "не расшифровался" in bot.last_text()
        # нашим ключом, но под другой учётной записью
        bot.send_file("zapisi-2.coop", _packet(key, other.id, [_reading("x-2", garage_id, "1200")]))
        assert "другой учётной записью" in bot.last_text()
        bot.send_file("zapisi-3.coop", _packet(key, other.id, [], coop="a2"))
        bot.send_file("zapisi-4.coop", b"garbage")
        assert "не файл записей" in bot.last_text()
        bot.send_file("zapisi-5.coop", gzip.compress(json.dumps({"x": 1}).encode()))
        assert "не файл записей" in bot.last_text()
    assert db.query(FieldEntry).count() == 0 and not bot.fake.uploads


def test_wrong_coop_and_version(app, db, monkeypatch):
    garage, _meter = _world(db)
    key = _key(app, db)
    user_id = db.query(User).filter_by(username="boarduser").one().id
    bot = FileBot(monkeypatch)
    with app.app_context():
        bot.send_file("zapisi-1.coop", _packet(key, user_id, [], coop="a2"))
        assert "другого кооператива" in bot.last_text()
        bot.send_file("zapisi-2.coop", _packet(key, user_id, [], version=99))
        assert "другой версии" in bot.last_text()


def test_snapshot_command(app, db, monkeypatch):
    _world(db)
    bot = FileBot(monkeypatch)
    key = _key(app, db)  # ключ вычисляется — заводить его заранее не нужно
    with app.app_context():
        bot.say("слепок")
        _name, reply = bot.reply(key)
    assert reply["results"] == [] and reply["snapshot"]["garages"]


def test_not_board_cannot_send_file(app, db, monkeypatch):
    from tests.conftest import make_person, make_user
    garage, _meter = _world(db)
    member = make_person(db, "Рядовой Член", max_user_id=8001)
    make_user(db, "member1", "pw", RoleEnum.MEMBER, person=member)
    db.commit()
    bot = FileBot(monkeypatch)
    with app.app_context():
        bot.send_file("zapisi-1.coop", b"whatever", user=8001)
    assert "только для правления" in bot.last_text()


def test_file_routed_to_coop_by_name(app, db, monkeypatch):
    app.config.update(MAX_ROUTE_SECRET="s", MAX_ROUTE_PEERS="a2=http://127.0.0.1:8001", MAX_COOP_CODE="voshod")
    _world(db)
    db.add(MaxUserRoute(max_user_id=BOARD_MAX, coop_code="a2"))
    db.commit()
    bot = FileBot(monkeypatch)
    forwarded = []

    def post(url, json=None, headers=None, timeout=None, **kw):
        if not json["updates"]:
            return FakeResponse(200, {"linked": [], "coop_name": "Автомотолюбитель-2"})
        forwarded.extend(json["updates"])
        return FakeResponse(200, {"linked": []})

    monkeypatch.setattr(max_router.requests, "post", post)
    with app.app_context():
        # кооператив не выбран, но файл помечен — уходит в А-2 без вопроса
        bot.send_file("a2__zapisi-1.coop", b"x")
        assert len(forwarded) == 1 and not any("С каким работаем" in t for t in bot.texts())
        # своя метка — обрабатывается здесь
        bot.send_file("voshod__zapisi-2.coop", b"x")
        assert len(forwarded) == 1 and "не файл записей" in bot.last_text()


def test_transfer_off_by_default(app, db, monkeypatch):
    """Без галочки в «Разделах сайта» бот файлы и «слепок» не принимает, а
    телефон не показывает кнопок MAX."""
    monkeypatch.setattr(features, "DEFAULT_OFF", {"offline_max"})
    garage, _meter = _world(db)
    key = _key(app, db)
    user_id = db.query(User).filter_by(username="boarduser").one().id
    bot = FileBot(monkeypatch)
    with app.app_context():
        bot.send_file("zapisi-1.coop", _packet(key, user_id, [_reading("off-1", garage.id, "1200")]))
        assert "Обмен файлом через MAX выключен" in bot.last_text()
        bot.say("слепок")
        assert "Обмен файлом через MAX выключен" in bot.last_text()
        bot.say("помощь")
        assert "слепок" not in bot.last_text()
    assert db.query(FieldEntry).count() == 0 and not bot.fake.uploads
    with app.test_request_context("/"):
        from flask import g
        from app.offline import build_snapshot
        g.user = db.query(User).filter_by(username="boarduser").one()
        assert build_snapshot()["max_transfer"] is False
