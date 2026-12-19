"""Те же показания ещё раз: фото — к уже внесённым, позже — показание без расхода."""
import datetime as dt
from decimal import Decimal

from app import meter_photos
from app.accounting import balance
from app.models import AuditLog, Charge, ElectricityMeter, ElectricityReading, Garage, MeterPhoto, Payment, PersonalAccount, RoleEnum
from tests.conftest import login
from tests.test_meter_photos import _setup, _upload, ocr  # noqa: F401
from tests.test_offline_photo_readings import JPEG
from tests.test_offline_sync import _entry, _sync

TODAY = dt.date.today()


def _board(db, client):
    from tests.conftest import make_user
    make_user(db, "boss", "pass12345", role=RoleEnum.CHAIRMAN)
    db.commit()
    client.get("/logout")
    login(client, "boss", "pass12345")


def _last(db, meter_id):
    db.expire_all()
    return db.query(ElectricityReading).filter_by(meter_id=meter_id).order_by(
        ElectricityReading.reading_date.desc(), ElectricityReading.id.desc()).first()


def test_photo_after_typed_reading(db, client, ocr, monkeypatch):  # noqa: F811
    monkeypatch.setattr(meter_photos, "shrink_image", lambda p: None)
    g1 = _setup(db)[0]
    gid, mid = g1.id, max(g1.meters, key=lambda m: m.id).id
    _board(db, client)
    day = (TODAY - dt.timedelta(days=1)).isoformat()
    client.post(f"/garages/{gid}/electricity/reading/add", data={"reading": "12400", "reading_date": day})
    typed, count, charges = _last(db, mid), db.query(ElectricityReading).count(), db.query(Charge).count()
    assert typed.reading == 12400

    def confirm(value):
        photo_id = _upload(client).get_json()["photo_id"]
        r = client.post(f"/electricity/photo/{photo_id}/confirm", data={"garage_id": gid, "reading": value})
        return photo_id, r

    photo_id, r = confirm("12400")
    assert r.get_json()["ok"] and "Фото приложено" in r.get_json()["message"]
    assert db.get(MeterPhoto, photo_id).reading_id == typed.id
    assert (db.query(ElectricityReading).count(), db.query(Charge).count()) == (count, charges)
    # второе фото тех же показаний — своё показание без начисления; меньше прежних нельзя
    photo_id, r = confirm("12400")
    assert "расхода нет" in r.get_json()["message"] or "не рассчитана" in r.get_json()["message"]
    assert db.get(MeterPhoto, photo_id).reading_id not in (None, typed.id)
    assert (db.query(ElectricityReading).count(), db.query(Charge).count()) == (count + 1, charges)
    assert confirm("12399")[1].status_code == 400
    # текстом на ту же дату ещё раз — второй записи нет
    client.post(f"/garages/{gid}/electricity/reading/add", data={"reading": "12400"})
    assert db.query(ElectricityReading).count() == count + 1


def test_offline_photo_after_typed_reading(db, client, ocr, monkeypatch):  # noqa: F811
    g1 = _setup(db)[0]
    gid, meter = g1.id, max(g1.meters, key=lambda m: m.id)
    mid, number = meter.id, meter.meter_number
    _board(db, client)
    client.post(f"/garages/{gid}/electricity/reading/add", data={"reading": "12400"})
    typed, count = _last(db, mid).id, db.query(ElectricityReading).count()
    payload = {"garage_id": gid, "meter_number": number, "value": "12400", "date": TODAY.isoformat(), "comment": ""}
    res = _sync(client, [_entry("reading", payload, uid="s1")], files={"photo_s1": JPEG})["s1"]
    assert res["status"] == "applied" and "фото приложено" in res["message"], res
    assert db.query(ElectricityReading).count() == count
    assert db.query(MeterPhoto).filter_by(reading_id=typed).count() == 1


def test_overpayment_on_top_and_payment_edit_logged(db, client, ocr):  # noqa: F811
    g1 = _setup(db)[0]
    gid = g1.id
    if g1.account is None:
        db.add(PersonalAccount(garage_id=gid, account_number="90159"))
    _board(db, client)
    yesterday = (TODAY - dt.timedelta(days=1)).isoformat()
    client.post(f"/garages/{gid}/electricity/reading/add", data={"reading": "12400", "reading_date": yesterday})
    client.post(f"/garages/{gid}/electricity/reading/add", data={"reading": "12410"})
    db.expire_all()
    owed = -balance(db.get(Garage, gid))
    client.post(f"/garages/{gid}/payments/add", data={"date": TODAY.isoformat(), "amount": "10"})
    payment = db.query(Payment).filter_by(garage_id=gid).one()
    client.post(f"/garages/{gid}/payments/{payment.id}/edit", data={"date": TODAY.isoformat(), "amount": "20000"})
    # правка — своей строкой журнала, с прежней суммой
    logs = [a.summary for a in db.query(AuditLog).filter(AuditLog.action.like("payment.%")).order_by(AuditLog.id)]
    assert len(logs) == 2 and "10,00" in logs[1] and "20000,00" in logs[1]
    body = client.get(f"/garages/{gid}?tab=account").get_data(as_text=True)
    journal = body.split("Журнал показаний и начисления")[1]
    assert journal.index("переплата") < journal.index("12410")
    assert ("остаток от" in journal) == (owed > 0)
