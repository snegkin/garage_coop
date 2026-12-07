"""Обмен режима белых списков через Яндекс Диск (app/disk_exchange.py)."""
import base64
import datetime as dt
from decimal import Decimal

import pytest

from app import disk_exchange, offline_transfer
from app.bank_api import crypto
from app.models import DiskExchangeSettings, ElectricityReading, FieldEntry, RoleEnum, User
from tests.test_max_commands import TODAY, _world
from tests.test_offline_transfer import _key, _packet, _reading


class FakeDisk:
    """Диск в памяти: {путь: байты}; один на все экземпляры Disk."""
    files: dict = {}
    dirs: set = set()
    tokens: list = []
    fail: str | None = None

    def __init__(self, oauth):
        FakeDisk.tokens.append(oauth)
        self.made = set()

    def mkdirs(self, path):
        if FakeDisk.fail:
            raise disk_exchange.DiskError(FakeDisk.fail)
        FakeDisk.dirs.add(path)

    def listing(self, path):
        if FakeDisk.fail:
            raise disk_exchange.DiskError(FakeDisk.fail)
        return [{"name": p.rsplit("/", 1)[1], "size": len(d), "type": "file"}
                for p, d in sorted(FakeDisk.files.items()) if p.rsplit("/", 1)[0] == path]

    def download(self, path, limit):
        data = FakeDisk.files[path]
        return None if len(data) > limit else data

    def upload(self, path, data):
        FakeDisk.files[path] = data

    def delete(self, path):
        FakeDisk.files.pop(path, None)


@pytest.fixture
def disk(monkeypatch):
    FakeDisk.files, FakeDisk.dirs, FakeDisk.tokens, FakeDisk.fail = {}, set(), [], None
    monkeypatch.setattr(disk_exchange, "Disk", FakeDisk)
    return FakeDisk


def _token_on(db, value="y0__disk"):
    db.add(DiskExchangeSettings(token_encrypted=crypto.encrypt(value)))
    db.commit()


def _poll(app):
    with app.app_context():
        return disk_exchange.poll()


def test_poll_without_token_does_nothing(app, db, disk):
    assert _poll(app) == 0 and not disk.tokens


def test_entries_from_disk_applied_and_answered(app, db, disk):
    garage, _meter = _world(db)
    garage_id = garage.id
    _token_on(db)
    key = _key(app, db)
    user_id = db.query(User).filter_by(username="boarduser").one().id
    in_dir = "app:/exchange/main/in"
    disk.files[f"{in_dir}/{user_id}__zapisi-20261207-120000-ab12cd34.coop"] = _packet(
        key, user_id, [_reading("d-1", garage_id, "1150"), _reading("d-2", garage_id, "900")])

    assert _poll(app) == 1
    assert disk.tokens == ["y0__disk"]
    assert not [p for p in disk.files if p.startswith(in_dir)]  # принятый файл удалён
    reply = offline_transfer.unseal(disk.files[f"app:/exchange/main/out/{user_id}/reply.coop"], base64.b64decode(key))
    assert {r["uuid"]: r["status"] for r in reply["results"]} == {"d-1": "applied", "d-2": "review"}
    assert reply["created_ms"] > 0 and "error" not in reply
    snap_garage = next(g for g in reply["snapshot"]["garages"] if g["id"] == garage_id)
    assert snap_garage["meter"]["last_reading"] == "1150"
    reading = db.query(ElectricityReading).filter_by(reading=Decimal("1150")).one()
    assert "через Диск" in reading.comment
    row = db.query(DiskExchangeSettings).one()
    assert row.files_received == 1 and row.last_polled_at and row.last_error is None

    # тот же файл снова (телефон не дождался ответа) — не задваивается
    disk.files[f"{in_dir}/{user_id}__zapisi-20261207-121000-ef567890.coop"] = _packet(
        key, user_id, [_reading("d-1", garage_id, "1150")])
    assert _poll(app) == 1
    assert db.query(ElectricityReading).filter_by(reading=Decimal("1150")).count() == 1
    assert db.query(FieldEntry).count() == 2


def test_empty_request_gets_snapshot(app, db, disk):
    _world(db)
    _token_on(db)
    key = _key(app, db)
    user_id = db.query(User).filter_by(username="boarduser").one().id
    disk.files[f"app:/exchange/main/in/{user_id}__zapisi-1.coop"] = _packet(key, user_id, [])
    assert _poll(app) == 1
    reply = offline_transfer.unseal(disk.files[f"app:/exchange/main/out/{user_id}/reply.coop"], base64.b64decode(key))
    assert reply["results"] == [] and reply["snapshot"]["garages"]


def test_bad_files(app, db, disk):
    """Чужие, не правления и не расшифровавшиеся файлы не вносятся."""
    from tests.conftest import make_user
    garage, _meter = _world(db)
    garage_id = garage.id
    member = make_user(db, "member", "pw", RoleEnum.MEMBER)
    _token_on(db)
    key = _key(app, db)
    user_id = db.query(User).filter_by(username="boarduser").one().id
    member_id = member.id
    in_dir = "app:/exchange/main/in"
    disk.files[f"{in_dir}/junk.txt.coop"] = b"x"
    disk.files[f"{in_dir}/999__zapisi-1.coop"] = b"x"
    disk.files[f"{in_dir}/{member_id}__zapisi-1.coop"] = _packet(key, member_id, [_reading("m-1", garage_id, "1200")])
    # чужим ключом (до сброса пароля) — ответ с текстом ошибки, нашим ключом
    disk.files[f"{in_dir}/{user_id}__zapisi-2.coop"] = _packet(
        base64.b64encode(b"o" * 32).decode(), user_id, [_reading("x-1", garage_id, "1200")])

    assert _poll(app) == 1
    assert not [p for p in disk.files if p.startswith(in_dir)]
    assert db.query(FieldEntry).count() == 0
    reply = offline_transfer.unseal(disk.files[f"app:/exchange/main/out/{user_id}/reply.coop"], base64.b64decode(key))
    assert "не расшифровался" in reply["error"] and reply["results"] == []
    assert f"app:/exchange/main/out/{member_id}/reply.coop" not in disk.files


def test_disk_error_recorded_and_files_kept(app, db, disk):
    _world(db)
    _token_on(db)
    disk.fail = "Диск ответил 401: токен не подходит"
    assert _poll(app) == 0
    assert db.query(DiskExchangeSettings).one().last_error == "Диск ответил 401: токен не подходит"


def test_folder_by_coop_code(app, db, disk):
    _world(db)
    _token_on(db)
    app.config["MAX_COOP_CODE"] = "coop-auto-moto-2"
    try:
        user = db.query(User).filter_by(username="boarduser").one()
        with app.test_request_context("/"):
            cfg = disk_exchange.phone_config(user)
        assert cfg == {"token": "y0__disk", "in": "app:/exchange/coop-auto-moto-2/in",
                       "out": f"app:/exchange/coop-auto-moto-2/out/{user.id}/reply.coop", "prefix": f"{user.id}__"}
    finally:
        app.config["MAX_COOP_CODE"] = ""


def test_snapshot_carries_disk_config(client, db, app, disk):
    from tests.conftest import login, make_user
    make_user(db, "snapboard", "pw", RoleEnum.BOARD)
    db.commit()
    login(client, "snapboard", "pw")
    assert client.get("/offline/snapshot.json").get_json()["user"]["disk"] is None
    _token_on(db)
    disk_cfg = client.get("/offline/snapshot.json").get_json()["user"]["disk"]
    assert disk_cfg["token"] == "y0__disk" and disk_cfg["in"] == "app:/exchange/main/in"


def test_admin_saves_and_removes_token(client, db, app, disk):
    from tests.conftest import login, make_user
    admin = make_user(db, "adm", "pw", RoleEnum.CHAIRMAN)
    admin.is_admin = True
    make_user(db, "board2", "pw", RoleEnum.BOARD)
    db.commit()

    login(client, "board2", "pw")
    assert client.post("/offline/disk-exchange/token", data={"token": "y0__x", "action": "save"}).status_code == 403

    login(client, "adm", "pw")
    page = client.get("/offline/connection-check/logs").get_data(as_text=True)
    assert "Обмен через Яндекс Диск" in page and "выключен" in page

    disk.fail = "Диск ответил 401: токен не подходит"
    client.post("/offline/disk-exchange/token", data={"token": "y0__bad", "action": "save"})
    assert db.query(DiskExchangeSettings).one().token_encrypted is None

    disk.fail = None
    client.post("/offline/disk-exchange/token", data={"token": " y0__good ", "action": "save"})
    with app.app_context():
        assert disk_exchange.token() == "y0__good"
    assert "app:/exchange/main/in" in disk.dirs
    assert "включён" in client.get("/offline/connection-check/logs").get_data(as_text=True)

    client.post("/offline/disk-exchange/token", data={"action": "remove"})
    with app.app_context():
        assert disk_exchange.token() is None


class _Resp:
    def __init__(self, status, payload=None):
        self.status_code, self._payload, self.text = status, payload or {}, ""

    def json(self):
        return self._payload


def test_disk_client_errors(monkeypatch):
    calls = []

    def request(self, method, url, params=None, timeout=None):
        calls.append((method, url, params))
        if method == "PUT":
            return _Resp(201 if params["path"] != "app:/exchange" else 409)
        if params.get("path") == "app:/exchange/x/in":
            return _Resp(404)
        return _Resp(401, {"message": "Unauthorized"})

    monkeypatch.setattr(disk_exchange.requests.Session, "request", request)
    disk = disk_exchange.Disk("t")
    assert disk.listing("app:/exchange/x/in") == []  # нет папки — создаём
    assert [c[2]["path"] for c in calls if c[0] == "PUT"] == ["app:/exchange", "app:/exchange/x", "app:/exchange/x/in"]
    with pytest.raises(disk_exchange.DiskError, match="токен не подходит"):
        disk.listing("app:/exchange/y/in")
