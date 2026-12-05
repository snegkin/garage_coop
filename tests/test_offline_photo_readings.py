"""Показания без сети одним фото, без числа: приём со статусом queued,
распознавание задачей cron (offline_sync.recognize_queued), уверенное —
внесено, сомнительное — на разбор с полем «Показания»."""
import datetime as dt
import json
from decimal import Decimal

import pytest

from app import meter_photos, offline_sync
from app.models import ElectricityMeter, ElectricityReading, FieldEntry, MeterPhoto
from tests.conftest import login, make_garage, make_ownership, make_person, make_user
from tests.test_offline_sync import _entry, _sync

TODAY = dt.date.today()
JPEG = b"\xff\xd8fakejpeg"


def tok(text, box):
    return {"text": text, "score": 0.99, "box": list(box)}


@pytest.fixture()
def ocr(monkeypatch):
    result = {"tokens": [], "exif_date": None}
    calls = []
    monkeypatch.setattr(meter_photos, "run_ocr", lambda path: calls.append(path) or dict(result))
    result["calls"] = calls
    return result


def _setup(db):
    from app.models import RoleEnum
    owner = make_person(db, "Сидоров Сидор")
    garage = make_garage(db, "149")
    make_ownership(db, garage, owner)
    meter = ElectricityMeter(garage_id=garage.id, meter_number="41782563", initial_reading=Decimal("0"),
                             installed_date=TODAY - dt.timedelta(days=400))
    db.add(meter)
    db.flush()
    db.add(ElectricityReading(meter_id=meter.id, reading=Decimal("12300"), reading_date=TODAY - dt.timedelta(days=30)))
    make_user(db, "field", "pw", RoleEnum.BOARD)
    db.commit()
    return garage.id, meter.id


def _photo_entry(gid, uid="ph1"):
    return _entry("reading", {"garage_id": gid, "meter_number": "41782563", "value": "",
                              "date": (TODAY - dt.timedelta(days=1)).isoformat(), "comment": ""}, uid=uid)


def test_photo_only_queued_then_recognized(app, client, db, ocr):
    gid, mid = _setup(db)
    login(client, "field", "pw")
    res = _sync(client, [_photo_entry(gid)], files={"photo_ph1": JPEG})
    assert res["ph1"]["status"] == "queued", res
    assert db.query(ElectricityReading).filter_by(meter_id=mid).count() == 1
    assert not ocr["calls"]  # не в запросе приёма
    # Повтор того же файла — та же запись, не вторая.
    assert _sync(client, [_photo_entry(gid)], files={"photo_ph1": JPEG})["ph1"]["status"] == "queued"

    ocr["tokens"] = [tok("41782563", (100, 400, 300, 440)), tok("12345.6", (100, 100, 500, 220))]
    assert offline_sync.recognize_queued() == 1
    db.expire_all()
    entry = db.query(FieldEntry).filter_by(uuid="ph1").one()
    assert entry.status == "applied", entry.message
    assert "распознано по фото" in entry.message
    reading = db.query(ElectricityReading).filter_by(meter_id=mid, reading=Decimal("12345.6")).one()
    assert reading.reading_date == TODAY - dt.timedelta(days=1)
    assert "распознано по фото" in reading.comment
    photo = db.query(MeterPhoto).one()
    assert photo.reading_id == reading.id and photo.suggested_reading == Decimal("12345.6")
    assert offline_sync.recognize_queued() == 0


def test_doubtful_goes_to_review_then_value_entered(app, client, db, ocr):
    gid, mid = _setup(db)
    login(client, "field", "pw")
    _sync(client, [_photo_entry(gid)], files={"photo_ph1": JPEG})
    ocr["tokens"] = [tok("12345.6", (100, 100, 500, 220))]  # номера счётчика на фото не видно
    offline_sync.recognize_queued()
    db.expire_all()
    entry = db.query(FieldEntry).filter_by(uuid="ph1").one()
    assert entry.status == "review"
    assert "Варианты: 12345.6" in entry.message and "Впишите показания" in entry.message
    assert db.query(ElectricityReading).filter_by(meter_id=mid).count() == 1

    html = client.get("/offline/entries").get_data(as_text=True)
    assert f"/offline/entries/{entry.id}/photo" in html and 'name="value"' in html and '<option value="12345.6">' in html
    assert client.get(f"/offline/entries/{entry.id}/photo").data == JPEG

    resp = client.post(f"/offline/entries/{entry.id}/retry", data={"value": "12346", "date": TODAY.isoformat()})
    assert resp.status_code == 302
    db.expire_all()
    entry = db.query(FieldEntry).filter_by(uuid="ph1").one()
    assert entry.status == "applied", entry.message
    reading = db.query(ElectricityReading).filter_by(meter_id=mid, reading=Decimal("12346")).one()
    assert reading.reading_date == TODAY and "распознано" not in reading.comment
    assert db.query(MeterPhoto).one().reading_id == reading.id  # то же фото, не второе


def test_recognized_but_check_fails_keeps_for_review(app, client, db, ocr):
    gid, _mid = _setup(db)
    login(client, "field", "pw")
    _sync(client, [_photo_entry(gid)], files={"photo_ph1": JPEG})
    ocr.pop("tokens")
    ocr["error"] = "OCR disabled"
    offline_sync.recognize_queued()
    db.expire_all()
    entry = db.query(FieldEntry).filter_by(uuid="ph1").one()
    assert entry.status == "review" and "Распознать фото не удалось" in entry.message
    assert "Впишите" not in entry.message
    # retry без числа — не вносит, просит вписать
    client.post(f"/offline/entries/{entry.id}/retry", data={})
    db.expire_all()
    entry = db.query(FieldEntry).filter_by(uuid="ph1").one()
    assert entry.status == "review" and "Впишите показания" in entry.message


def test_no_value_no_photo_is_review(client, db):
    gid, _mid = _setup(db)
    login(client, "field", "pw")
    res = _sync(client, [_photo_entry(gid, uid="np")])
    assert res["np"]["status"] == "review"


def test_stale_cleanup_keeps_entry_photo(app, client, db, ocr):
    gid, _mid = _setup(db)
    login(client, "field", "pw")
    _sync(client, [_photo_entry(gid)], files={"photo_ph1": JPEG})
    offline_sync.recognize_queued()  # пусто — на разбор, фото заведено
    photo = db.query(MeterPhoto).one()
    photo.created_at = dt.datetime.now() - dt.timedelta(days=3)
    db.commit()
    with app.test_request_context():
        meter_photos._cleanup_stale(photo.uploaded_by_user_id)
    db.commit()
    assert db.query(MeterPhoto).count() == 1
    assert json.loads(db.query(FieldEntry).one().payload)["meter_photo_id"] == photo.id
