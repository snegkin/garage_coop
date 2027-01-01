"""Запросы видео из архива регистратора (app/dvr_video_requests.py, маршруты
в app/surveillance.py): проверка запроса, очередь, плата только за
записанное и только после готового видео, бесплатно правлению, доступ к
файлу, удаление по сроку."""
import datetime as dt
import json
from decimal import Decimal
from types import SimpleNamespace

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
    # архив регистратора: по умолчанию запись есть всегда (сети в тестах нет)
    monkeypatch.setattr(dvr, "_query_files", lambda camera, begin, end: [(begin, end)])
    return {"cams": [cam1, cam2], "member": member, "person": person, "chair": chair}


def freeze_now(monkeypatch):
    """Часы — только в модуле dvr: подмена самого datetime.datetime остаётся в
    кэше типов SQLAlchemy, и следующие тесты процесса читали время из базы
    как полночь."""
    clock = type("D", (dt.datetime,), {"now": classmethod(lambda cls: NOW)})
    monkeypatch.setattr(dvr, "dt", SimpleNamespace(**{**vars(dt), "datetime": clock}))


def fake_fetch(data):
    def fetch(req, begin, end, raw_path):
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

@pytest.mark.parametrize("begin,end,cam,delivery,message", [
    (B, B, 0, "site", "позже"),
    (B, NOW + dt.timedelta(hours=1), 0, "site", "прошедшее"),
    (NOW - dt.timedelta(days=200), NOW - dt.timedelta(days=199), 0, "site", "Архив"),
    (B, B + dt.timedelta(hours=13), 0, "disk", "не больше 12"),
    (B, B + dt.timedelta(hours=7), 0, "site", "только ссылкой на Яндекс Диск"),
    (B, B + dt.timedelta(minutes=5), None, "site", "камеру"),
    (B, B + dt.timedelta(minutes=5), 0, "disk", "Диск не подключён"),
])
def test_create_validation(setup, db, begin, end, cam, delivery, message):
    camera_id = setup["cams"][cam].id if cam is not None else None
    with pytest.raises(dvr.RequestError, match=message):
        dvr.create_request(setup["member"], False, camera_id, begin, end, delivery, now=NOW)


def test_create_request_and_one_at_a_time(setup, db):
    req = dvr.create_request(setup["member"], False, setup["cams"][1].id, B, B + dt.timedelta(minutes=2), "site", now=NOW)
    db.commit()
    assert req.camera_label == "Камера 2" and req.status == "queued" and not req.is_free
    assert req.person_id == setup["person"].id
    log = db.query(AuditLog).filter_by(action="dvr_video.request").one()
    assert "Камера 2" in log.summary and "до 100 ₽" in log.summary
    # Следующий — только когда этот выгрузится.
    with pytest.raises(dvr.RequestError, match="дождитесь"):
        dvr.create_request(setup["member"], False, setup["cams"][0].id, B, B + dt.timedelta(minutes=1), "site", now=NOW)


def test_request_without_recording_is_refused(setup, db, monkeypatch):
    monkeypatch.setattr(dvr, "_query_files", lambda camera, begin, end: [])
    with pytest.raises(dvr.RequestError, match="записи с этой камеры в архиве нет"):
        dvr.create_request(setup["member"], False, setup["cams"][0].id, B, B + dt.timedelta(minutes=5), "site", now=NOW)

    def offline(camera, begin, end):
        raise OSError("нет связи")
    monkeypatch.setattr(dvr, "_query_files", offline)  # регистратор молчит — запрос принимается
    assert dvr.create_request(setup["member"], False, setup["cams"][0].id, B, B + dt.timedelta(minutes=5), "site", now=NOW)


def test_archive_month_merges_files_and_splits_days(setup, db, monkeypatch):
    d = dt.datetime
    files = [(d(2026, 12, 11, 22, 0), d(2026, 12, 11, 23, 0)), (d(2026, 12, 11, 23, 0, 1), d(2026, 12, 12, 0, 30)),
             (d(2026, 12, 12, 3, 0), d(2026, 12, 12, 3, 40)), (d(2026, 12, 12, 3, 41), d(2026, 12, 12, 5, 0))]
    calls = []

    def query(camera, begin, end):
        calls.append((begin, end))
        return files
    monkeypatch.setattr(dvr, "_query_files", query)
    dvr._archive_cache.clear()
    days = dvr.archive_month(setup["cams"][0], 2026, 12, now=NOW)
    assert days == {"2026-12-11": [["22:00", "24:00"]], "2026-12-12": [["00:00", "00:30"], ["03:00", "05:00"]]}
    assert calls == [(d(2026, 12, 1), NOW)]  # не дальше «сейчас»
    dvr.archive_month(setup["cams"][0], 2026, 12, now=NOW + dt.timedelta(minutes=1))
    assert len(calls) == 1  # кэш
    assert dvr.archive_month(setup["cams"][0], 2027, 1, now=NOW) == {} and len(calls) == 1  # будущее не спрашиваем


def test_archive_route(setup, app, db, client, monkeypatch):
    dvr._archive_cache.clear()
    login(client, "ivanov", "pw")
    cam = setup["cams"][0]
    monkeypatch.setattr(dvr, "_query_files", lambda camera, begin, end: [(dt.datetime(2026, 12, 3, 10), dt.datetime(2026, 12, 3, 11))])
    res = client.get(f"/surveillance/cameras/{cam.id}/archive?month=2026-12").get_json()
    assert res == {"ok": True, "month": "2026-12", "days": {"2026-12-03": [["10:00", "11:00"]]}}

    def offline(camera, begin, end):
        raise OSError("нет связи")
    monkeypatch.setattr(dvr, "_query_files", offline)
    res = client.get(f"/surveillance/cameras/{cam.id}/archive?month=2026-11").get_json()
    assert res["ok"] is False and "не ответил" in res["error"]


def test_user_without_card_cannot_request(setup, db):
    lonely = make_user(db, "lonely", "pw")
    with pytest.raises(dvr.RequestError, match="членам"):
        dvr.create_request(lonely, False, setup["cams"][0].id, B, B + dt.timedelta(minutes=1), "site", now=NOW)


def test_price():
    assert dvr.price(120, 2) == Decimal("200")
    assert dvr.price(3600, 1) == Decimal("100")
    assert dvr.price(3601, 1) == Decimal("200")


# --- очередь -----------------------------------------------------------------

def test_process_ready_charges_member_for_recorded_hours(setup, db, monkeypatch):
    fake_mp4(monkeypatch)
    sent = []
    monkeypatch.setattr(dvr.notifications, "notify", lambda user, event, subject, body, url=None: sent.append((user.id, subject, body)))
    req = dvr.create_request(setup["member"], False, setup["cams"][0].id, B, B + dt.timedelta(minutes=2), "site", now=NOW)
    db.commit()
    assert dvr.run_queue(fetch=fake_fetch(stream(B - dt.timedelta(seconds=8), 40))) == 1
    db.refresh(req)
    assert req.status == "ready" and req.recorded_seconds == 120 and req.amount == Decimal("100")
    assert req.expires_at - req.finished_at == dvr.VIDEO_TTL
    assert open(dvr.part_path(req, 0), "rb").read().startswith(b"I")
    charge, = telecom_charges(db, setup["person"])
    assert charge.amount == Decimal("100") and "Камера 1" in charge.comment and charge.created_on == dt.date.today()
    assert sent[0][0] == setup["member"].id and "готово" in sent[0][1]
    assert not [p for p in (dvr.video_dir(),) for p in __import__("os").listdir(p) if p.endswith(".raw")]


def test_process_gap_billed_only_for_recorded(setup, db, monkeypatch):
    fake_mp4(monkeypatch)
    monkeypatch.setattr(dvr.notifications, "notify", lambda *a, **k: None)
    begin = dt.datetime(2026, 12, 12, 20, 0)
    req = dvr.create_request(setup["member"], False, setup["cams"][0].id, begin, begin + dt.timedelta(hours=3),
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
    req = dvr.create_request(setup["member"], False, setup["cams"][0].id, B, B + dt.timedelta(minutes=2), "site", now=NOW)
    db.commit()
    dvr.run_queue(fetch=fake_fetch(b""))
    db.refresh(req)
    assert req.status == "failed" and req.charge_id is None and not telecom_charges(db, setup["person"])
    assert "не начислена" in sent[0]
    # После неудачи можно запросить снова.
    dvr.create_request(setup["member"], False, setup["cams"][0].id, B, B + dt.timedelta(minutes=1), "site", now=NOW)


def test_board_request_is_free(setup, db, monkeypatch):
    fake_mp4(monkeypatch)
    monkeypatch.setattr(dvr.notifications, "notify", lambda *a, **k: None)
    req = dvr.create_request(setup["chair"], True, setup["cams"][0].id, B, B + dt.timedelta(minutes=2), "site", now=NOW)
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
    req = dvr.create_request(setup["member"], False, setup["cams"][0].id, B, B + dt.timedelta(minutes=2), "disk", now=NOW)
    db.commit()
    dvr.run_queue(fetch=fake_fetch(stream(B, 40)))
    db.refresh(req)
    assert req.status == "ready" and req.public_url == "https://yadi.sk/i/abc" and req.file_name is None
    assert calls[0][0] == "upload" and calls[0][1].startswith("app:/video/main/") and calls[0][2] == b"I000"
    assert dvr.os.listdir(dvr.video_dir()) == []  # локальная копия удалена

    dvr.expire(now=req.expires_at + dt.timedelta(minutes=1))
    db.refresh(req)
    assert req.status == "expired" and req.public_url is None and calls[-1] == ("delete", req.disk_path)


def test_stale_running_resumes(setup, db, monkeypatch):
    """Процесс выгрузки умер (перезапуск сервера) — запрос снова в очереди и продолжится."""
    monkeypatch.setattr(dvr.notifications, "notify", lambda *a, **k: None)
    req = dvr.create_request(setup["member"], False, setup["cams"][0].id, B, B + dt.timedelta(minutes=2), "site", now=NOW)
    req.status, req.started_at = "running", dt.datetime.utcnow() - dt.timedelta(hours=3)
    db.commit()
    dvr.expire()
    db.refresh(req)
    assert req.status == "queued" and "прервалась" in req.error and req.attempts == 1


# --- страница и доступ ---------------------------------------------------------

def test_page_form_and_request_flow(setup, app, db, client, monkeypatch):
    fake_mp4(monkeypatch)
    monkeypatch.setattr(dvr.notifications, "notify", lambda *a, **k: None)
    assert "Запросить видео" not in client.get("/surveillance/").get_data(as_text=True)  # аноним
    login(client, "ivanov", "pw")
    html = client.get("/surveillance/").get_data(as_text=True)
    assert "Запросить видео" in html and "100 ₽ за каждый начатый час" in html
    resp = client.post("/surveillance/videos", data={
        "camera_id": str(setup["cams"][1].id), "day": "2026-12-12", "time_from": "22:46", "time_to": "22:48",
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
    req = dvr.create_request(setup["member"], False, setup["cams"][0].id, B, B + dt.timedelta(minutes=2), "site", now=NOW)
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
    freeze_now(monkeypatch)
    login(client, "ivanov", "pw")
    client.post("/surveillance/videos", data={"camera_id": str(setup["cams"][0].id), "day": "2026-12-12",
                                              "time_from": "23:30", "time_to": "00:30", "delivery": "site"})
    req = db.query(DvrVideoRequest).one()
    assert req.begin == dt.datetime(2026, 12, 12, 23, 30) and req.end == dt.datetime(2026, 12, 13, 0, 30)


# --- почасовые части и докачка -------------------------------------------------

def test_split_hours():
    d = dt.datetime
    assert dvr.split_hours(d(2026, 12, 12, 22, 30), d(2026, 12, 13, 1, 15)) == [
        (d(2026, 12, 12, 22, 30), d(2026, 12, 12, 23, 0)), (d(2026, 12, 12, 23, 0), d(2026, 12, 13, 0, 0)),
        (d(2026, 12, 13, 0, 0), d(2026, 12, 13, 1, 0)), (d(2026, 12, 13, 1, 0), d(2026, 12, 13, 1, 15))]
    assert dvr.split_hours(B, B + dt.timedelta(minutes=2)) == [(B, B + dt.timedelta(minutes=2))]


def flaky_fetch(fail_on: set, calls: list):
    """Выгрузка: запись есть всё время; для частей, начинающихся в fail_on, — обрыв связи."""
    def fetch(req, begin, end, raw_path):
        calls.append(begin)
        if begin in fail_on:
            raise OSError("обрыв выгрузки записи")
        n = int((end - begin).total_seconds() // 4)
        with open(raw_path, "wb") as f:
            f.write(stream(begin, n))
    return fetch


def test_resume_after_connection_break(setup, db, monkeypatch):
    """Обрыв на второй части: первая уже готова, запрос ждёт паузу и
    продолжает со второй, первую не выгружает заново."""
    fake_mp4(monkeypatch)
    sent = []
    monkeypatch.setattr(dvr.notifications, "notify", lambda user, event, subject, body, url=None: sent.append(subject))
    begin = dt.datetime(2026, 12, 12, 21, 30)
    req = dvr.create_request(setup["member"], False, setup["cams"][0].id, begin, begin + dt.timedelta(hours=2),
                             "site", now=NOW)
    db.commit()
    calls, broken = [], {dt.datetime(2026, 12, 12, 22, 0)}
    dvr.run_queue(fetch=flaky_fetch(broken, calls))
    db.refresh(req)
    assert req.status == "queued" and req.attempts == 1 and req.retry_at and "обрыв" in req.error
    assert dvr.progress(req) == (1, 3) and not sent
    assert dvr.run_queue(fetch=flaky_fetch(broken, calls)) == 0  # пауза перед повтором

    req.retry_at = dt.datetime.utcnow() - dt.timedelta(seconds=1)
    db.commit()
    broken.clear()
    dvr.run_queue(fetch=flaky_fetch(broken, calls))
    db.refresh(req)
    assert calls == [begin, dt.datetime(2026, 12, 12, 22, 0), dt.datetime(2026, 12, 12, 22, 0), dt.datetime(2026, 12, 12, 23, 0)]
    assert req.status == "ready" and req.error is None and req.attempts == 0
    assert len(dvr.download_parts(req)) == 3 and req.amount == Decimal("200")  # ~2 ч записи
    assert sent == ["Видео с камеры готово"]


def test_gives_up_after_attempts_and_bills_only_what_arrived(setup, db, monkeypatch):
    fake_mp4(monkeypatch)
    monkeypatch.setattr(dvr.notifications, "notify", lambda *a, **k: None)
    begin = dt.datetime(2026, 12, 12, 21, 0)
    req = dvr.create_request(setup["member"], False, setup["cams"][0].id, begin, begin + dt.timedelta(hours=3),
                             "site", now=NOW)
    db.commit()
    broken = {dt.datetime(2026, 12, 12, 22, 0)}
    for _ in range(dvr.MAX_ATTEMPTS):
        req.retry_at = None
        db.commit()
        dvr.run_queue(fetch=flaky_fetch(broken, []))
        db.refresh(req)
    assert req.status == "ready" and "выгружено не всё" in req.error and "12.12 22:00–23:00" in req.error
    assert req.amount == Decimal("100")  # только первый час
    assert dvr.gaps_of(req) == []  # невыгруженное — не «записи нет»


def test_long_disk_request_uploads_hourly_files_to_folder(setup, db, monkeypatch):
    fake_mp4(monkeypatch)
    monkeypatch.setattr(dvr.notifications, "notify", lambda *a, **k: None)
    calls = []

    class FakeDisk:
        def __init__(self, token):
            pass

        def upload_file(self, path, local):
            calls.append(("upload", path))

        def publish(self, path):
            calls.append(("publish", path))
            return "https://yadi.sk/d/folder"

        def delete(self, path):
            calls.append(("delete", path))

    from app import disk_exchange
    monkeypatch.setattr(disk_exchange, "Disk", FakeDisk)
    monkeypatch.setattr(disk_exchange, "token", lambda: "t")
    begin = dt.datetime(2026, 12, 12, 2, 0)
    req = dvr.create_request(setup["member"], False, setup["cams"][0].id, begin, begin + dt.timedelta(hours=8),
                             "disk", now=NOW)
    db.commit()
    dvr.run_queue(fetch=flaky_fetch(set(), []))
    db.refresh(req)
    uploads = [c[1] for c in calls if c[0] == "upload"]
    assert len(uploads) == 8 and all(u.startswith(req.disk_path + "/Камера 1 2026-12-12 ") for u in uploads)
    assert uploads[0].endswith("02.00-03.00.mp4")
    assert calls[-1] == ("publish", req.disk_path) and req.public_url == "https://yadi.sk/d/folder"
    assert req.status == "ready" and dvr.os.listdir(dvr.video_dir()) == []


def test_request_range_of_days(setup, app, db, client, monkeypatch):
    freeze_now(monkeypatch)
    from app import disk_exchange
    monkeypatch.setattr(disk_exchange, "token", lambda: "t")
    login(client, "ivanov", "pw")
    client.post("/surveillance/videos", data={"camera_id": str(setup["cams"][0].id), "day": "2026-12-11",
                                              "day_to": "2026-12-12", "time_from": "22:00", "time_to": "08:00",
                                              "delivery": "disk"})
    req = db.query(DvrVideoRequest).one()
    assert req.begin == dt.datetime(2026, 12, 11, 22, 0) and req.end == dt.datetime(2026, 12, 12, 8, 0)
    # конец раньше начала при разных днях — ошибка, а не «+сутки»
    resp = client.post("/surveillance/videos", data={"camera_id": str(setup["cams"][0].id), "day": "2026-12-12",
                                                     "day_to": "2026-12-11", "time_from": "10:00", "time_to": "11:00",
                                                     "delivery": "site"}, follow_redirects=True)
    assert "позже" in resp.get_data(as_text=True)
