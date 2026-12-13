"""Запросы видео из архива регистратора (app/dvr_video_requests.py, маршруты
в app/surveillance.py): проверка запроса, очередь, плата только за
записанное и только после готового видео, бесплатно правлению, доступ к
файлу, удаление по сроку."""
import datetime as dt
import json
from decimal import Decimal

import pytest

from app import dvr_video, dvr_video_requests as dvr
from app.models import AuditLog, Charge, DvrVideoRequest, FeeType, MemberAccount, RoleEnum

from tests.conftest import login, make_person, make_user
from tests.test_dvr_video import stream
from tests.test_surveillance import make_camera, make_recorder

NOW = dt.datetime(2026, 12, 13, 12, 0)
B = dt.datetime(2026, 12, 12, 22, 46)


@pytest.fixture
def setup(app, db, tmp_path, monkeypatch):
    monkeypatch.setitem(app.config, "DVR_VIDEO_FOLDER", str(tmp_path / "video"))
    recorder = make_recorder(db)
    cam1 = make_camera(db, recorder, "Камера 1", channel=1)
    cam2 = make_camera(db, recorder, "Камера 2", channel=2)
    person = make_person(db, "Иванов Иван Иванович")
    member = make_user(db, "ivanov", "pw", person=person)
    chair = make_user(db, "chair", "pw", role=RoleEnum.CHAIRMAN, person=make_person(db, "Председатель"))
    db.commit()
    return {"cams": [cam1, cam2], "member": member, "person": person, "chair": chair}


def fake_fetch(data):
    def fetch(req, raw_path):
        with open(raw_path, "wb") as f:
            f.write(data)
    return fetch


def fake_mp4(monkeypatch):
    """ffmpeg не нужен: «.mp4» — склеенные кадры."""
    def run(cmd, **kw):
        with open(cmd[cmd.index("-i") + 1], "rb") as src, open(cmd[-1], "wb") as out:
            out.write(src.read())

        class R:
            returncode = 0
            stderr = ""
        return R()
    monkeypatch.setattr(dvr_video.subprocess, "run", run)


def telecom_charges(db, person):
    fee = db.query(FeeType).filter_by(code="telecom_disputes").one()
    account = db.query(MemberAccount).filter_by(person_id=person.id, fee_type_id=fee.id).first()
    return db.query(Charge).filter_by(account_id=account.id).all() if account else []


# --- проверка запроса --------------------------------------------------------

@pytest.mark.parametrize("begin,end,cams,delivery,message", [
    (B, B, 1, "site", "позже"),
    (B, NOW + dt.timedelta(hours=1), 1, "site", "прошедшее"),
    (NOW - dt.timedelta(days=200), NOW - dt.timedelta(days=199), 1, "site", "Архив"),
    (B, B + dt.timedelta(hours=4), 2, "site", "не больше 6"),
    (B, B + dt.timedelta(minutes=5), 0, "site", "камеру"),
    (B, B + dt.timedelta(minutes=5), 1, "disk", "Диск не подключён"),
])
def test_create_validation(setup, db, begin, end, cams, delivery, message):
    ids = [c.id for c in setup["cams"][:cams]]
    with pytest.raises(dvr.RequestError, match=message):
        dvr.create_requests(setup["member"], False, ids, begin, end, delivery, now=NOW)


def test_create_one_request_per_camera_and_board_notice(setup, db):
    created = dvr.create_requests(setup["member"], False, [c.id for c in setup["cams"]], B, B + dt.timedelta(minutes=2),
                                  "site", now=NOW)
    db.commit()
    assert [r.camera_label for r in created] == ["Камера 1", "Камера 2"]
    assert all(r.status == "queued" and not r.is_free and r.person_id == setup["person"].id for r in created)
    log = db.query(AuditLog).filter_by(action="dvr_video.request").one()
    assert "Камера 1, Камера 2" in log.summary and "до 200 ₽" in log.summary
    # Следующий — только когда этот выгрузится.
    with pytest.raises(dvr.RequestError, match="дождитесь"):
        dvr.create_requests(setup["member"], False, [setup["cams"][0].id], B, B + dt.timedelta(minutes=1), "site", now=NOW)


def test_user_without_card_cannot_request(setup, db):
    lonely = make_user(db, "lonely", "pw")
    with pytest.raises(dvr.RequestError, match="членам"):
        dvr.create_requests(lonely, False, [setup["cams"][0].id], B, B + dt.timedelta(minutes=1), "site", now=NOW)


def test_price():
    assert dvr.price(120, 2) == Decimal("200")
    assert dvr.price(3600, 1) == Decimal("100")
    assert dvr.price(3601, 1) == Decimal("200")


# --- очередь -----------------------------------------------------------------

def test_process_ready_charges_member_for_recorded_hours(setup, db, monkeypatch):
    fake_mp4(monkeypatch)
    sent = []
    monkeypatch.setattr(dvr.notifications, "notify", lambda user, event, subject, body, url=None: sent.append((user.id, subject, body)))
    req, = dvr.create_requests(setup["member"], False, [setup["cams"][0].id], B, B + dt.timedelta(minutes=2), "site", now=NOW)
    db.commit()
    assert dvr.run_queue(fetch=fake_fetch(stream(B - dt.timedelta(seconds=8), 40))) == 1
    db.refresh(req)
    assert req.status == "ready" and req.recorded_seconds == 120 and req.amount == Decimal("100")
    assert req.expires_at - req.finished_at == dvr.VIDEO_TTL
    assert open(dvr.file_path(req), "rb").read().startswith(b"I")
    charge, = telecom_charges(db, setup["person"])
    assert charge.amount == Decimal("100") and "Камера 1" in charge.comment and charge.created_on == dt.date.today()
    assert sent[0][0] == setup["member"].id and "готово" in sent[0][1]
    assert not [p for p in (dvr.video_dir(),) for p in __import__("os").listdir(p) if p.endswith(".raw")]


def test_process_gap_billed_only_for_recorded(setup, db, monkeypatch):
    fake_mp4(monkeypatch)
    monkeypatch.setattr(dvr.notifications, "notify", lambda *a, **k: None)
    begin = dt.datetime(2026, 12, 12, 20, 0)
    req, = dvr.create_requests(setup["member"], False, [setup["cams"][0].id], begin, begin + dt.timedelta(hours=3),
                               "site", now=NOW)
    db.commit()
    # Запись 20:00–20:08, дальше регистратор выключен до 22:40, потом до 23:00.
    data = stream(begin, 120) + stream(dt.datetime(2026, 12, 12, 22, 40), 300, tag_from=200)
    dvr.run_queue(fetch=fake_fetch(data))
    db.refresh(req)
    assert req.status == "ready"
    assert req.amount == Decimal("100")  # 8 + 20 минут — один начатый час, а не три
    gaps = dvr.gaps_of(req)
    assert gaps[0][0].strftime("%H:%M") == "20:07" and gaps[0][1].strftime("%H:%M") == "22:40"


def test_process_no_recording_fails_without_charge(setup, db, monkeypatch):
    fake_mp4(monkeypatch)
    sent = []
    monkeypatch.setattr(dvr.notifications, "notify", lambda user, event, subject, body, url=None: sent.append(body))
    req, = dvr.create_requests(setup["member"], False, [setup["cams"][0].id], B, B + dt.timedelta(minutes=2), "site", now=NOW)
    db.commit()
    dvr.run_queue(fetch=fake_fetch(b""))
    db.refresh(req)
    assert req.status == "failed" and req.charge_id is None and not telecom_charges(db, setup["person"])
    assert "не начислена" in sent[0]
    # После неудачи можно запросить снова.
    dvr.create_requests(setup["member"], False, [setup["cams"][0].id], B, B + dt.timedelta(minutes=1), "site", now=NOW)


def test_board_request_is_free(setup, db, monkeypatch):
    fake_mp4(monkeypatch)
    monkeypatch.setattr(dvr.notifications, "notify", lambda *a, **k: None)
    req, = dvr.create_requests(setup["chair"], True, [setup["cams"][0].id], B, B + dt.timedelta(minutes=2), "site", now=NOW)
    db.commit()
    dvr.run_queue(fetch=fake_fetch(stream(B, 40)))
    db.refresh(req)
    assert req.status == "ready" and req.is_free and req.amount is None and req.charge_id is None
    assert "бесплатно" in db.query(AuditLog).filter_by(action="dvr_video.request").one().summary


def test_disk_delivery_publishes_and_expire_deletes(setup, db, monkeypatch):
    fake_mp4(monkeypatch)
    monkeypatch.setattr(dvr.notifications, "notify", lambda *a, **k: None)
    calls = []

    class FakeDisk:
        def __init__(self, token):
            pass

        def upload_file(self, path, local):
            calls.append(("upload", path, open(local, "rb").read()[:4]))

        def publish(self, path):
            calls.append(("publish", path))
            return "https://yadi.sk/i/abc"

        def delete(self, path):
            calls.append(("delete", path))

    from app import disk_exchange
    monkeypatch.setattr(disk_exchange, "Disk", FakeDisk)
    monkeypatch.setattr(disk_exchange, "token", lambda: "t")
    req, = dvr.create_requests(setup["member"], False, [setup["cams"][0].id], B, B + dt.timedelta(minutes=2), "disk", now=NOW)
    db.commit()
    dvr.run_queue(fetch=fake_fetch(stream(B, 40)))
    db.refresh(req)
    assert req.status == "ready" and req.public_url == "https://yadi.sk/i/abc" and req.file_name is None
    assert calls[0][0] == "upload" and calls[0][1].startswith("app:/video/main/") and calls[0][2] == b"I000"
    assert dvr.os.listdir(dvr.video_dir()) == []  # локальная копия удалена

    dvr.expire(now=req.expires_at + dt.timedelta(minutes=1))
    db.refresh(req)
    assert req.status == "expired" and req.public_url is None and calls[-1] == ("delete", req.disk_path)


def test_stale_running_marked_failed(setup, db, monkeypatch):
    monkeypatch.setattr(dvr.notifications, "notify", lambda *a, **k: None)
    req, = dvr.create_requests(setup["member"], False, [setup["cams"][0].id], B, B + dt.timedelta(minutes=2), "site", now=NOW)
    req.status, req.started_at = "running", dt.datetime.utcnow() - dt.timedelta(hours=3)
    db.commit()
    dvr.expire()
    db.refresh(req)
    assert req.status == "failed" and "прервалась" in req.error


# --- страница и доступ ---------------------------------------------------------

def test_page_form_and_request_flow(setup, app, db, client, monkeypatch):
    fake_mp4(monkeypatch)
    monkeypatch.setattr(dvr.notifications, "notify", lambda *a, **k: None)
    assert "Запросить видео" not in client.get("/surveillance/").get_data(as_text=True)  # аноним
    login(client, "ivanov", "pw")
    html = client.get("/surveillance/").get_data(as_text=True)
    assert "Запросить видео" in html and "100 ₽ за каждый начатый час" in html
    resp = client.post("/surveillance/videos", data={
        "camera_id": [str(setup["cams"][1].id)], "day": "2026-12-12", "time_from": "22:46", "time_to": "22:48",
        "delivery": "site"}, follow_redirects=True)
    assert "Запрос принят" in resp.get_data(as_text=True)
    req = db.query(DvrVideoRequest).one()
    assert req.camera_label == "Камера 2" and req.begin == B

    dvr.run_queue(fetch=fake_fetch(stream(B, 40)))
    html = client.get("/surveillance/").get_data(as_text=True)
    assert "Скачать" in html and "100 ₽" in html
    resp = client.get(f"/surveillance/videos/{req.id}/download")
    assert resp.status_code == 200 and resp.data.startswith(b"I") and "attachment" in resp.headers["Content-Disposition"]


def test_download_only_owner_and_board(setup, app, db, client, monkeypatch):
    fake_mp4(monkeypatch)
    monkeypatch.setattr(dvr.notifications, "notify", lambda *a, **k: None)
    req, = dvr.create_requests(setup["member"], False, [setup["cams"][0].id], B, B + dt.timedelta(minutes=2), "site", now=NOW)
    db.commit()
    dvr.run_queue(fetch=fake_fetch(stream(B, 40)))
    make_user(db, "other", "pw", person=make_person(db, "Сосед"))
    db.commit()
    login(client, "other", "pw")
    assert client.get(f"/surveillance/videos/{req.id}/download").status_code == 404
    assert "Иванов" not in client.get("/surveillance/").get_data(as_text=True)  # чужие запросы не видны
    client.get("/auth/logout")
    login(client, "chair", "pw")
    assert client.get(f"/surveillance/videos/{req.id}/download").status_code == 200
    assert "Иванов Иван Иванович" in client.get("/surveillance/").get_data(as_text=True)


def test_request_overnight_range(setup, app, db, client, monkeypatch):
    monkeypatch.setattr(dvr.dt, "datetime", type("D", (dt.datetime,), {"now": classmethod(lambda cls: NOW)}))
    login(client, "ivanov", "pw")
    client.post("/surveillance/videos", data={"camera_id": [str(setup["cams"][0].id)], "day": "2026-12-12",
                                              "time_from": "23:30", "time_to": "00:30", "delivery": "site"})
    req = db.query(DvrVideoRequest).one()
    assert req.begin == dt.datetime(2026, 12, 12, 23, 30) and req.end == dt.datetime(2026, 12, 13, 0, 30)
