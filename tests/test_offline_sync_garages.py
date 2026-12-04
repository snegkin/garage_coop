"""Записи без сети: гаражи, снятие с гаража, доли, архив и ссылки «new:<uuid>» (app/offline_sync.py)."""
from decimal import Decimal

from app.models import (
    FieldEntry, Garage, GarageContact, GarageOwnership, GarageOwnershipEvent, Person, PersonalAccount, RoleEnum, User,
)
from tests.conftest import login, make_garage, make_ownership, make_person, make_user
from tests.test_offline_sync import _entry, _setup, _sync


def test_new_garage_then_new_person_owner_in_next_batch(client, db):
    _setup(db)
    login(client, "field", "pw")
    res = _sync(client, [
        _entry("garage_create", {"number": " 101а ", "area_sqm": "24,5", "land_privatized": True, "comment": "у ворот"},
               uid="g-new"),
        _entry("meter", {"garage_id": "new:g-new", "meter_number": "N-1", "initial_reading": "3"}, uid="m-new"),
    ])
    assert res["g-new"]["status"] == "applied" and res["m-new"]["status"] == "applied", res
    garage = db.query(Garage).filter_by(number="101а").one()
    assert res["g-new"]["entity_type"] == "garage" and res["g-new"]["entity_id"] == garage.id
    assert garage.area_sqm == Decimal("24.5") and garage.land_privatized
    assert garage.comment.startswith("у ворот\nВнесено без сети")
    assert db.query(PersonalAccount).filter_by(garage_id=garage.id).count() == 1
    assert garage.meters[0].meter_number == "N-1"
    # Следующая пачка (другой файл) ссылается на тот же «new:» — находит.
    res = _sync(client, [_entry("person_create", {"fields": {"full_name": "Новиков Ник"},
                                                  "link": {"garage_id": "new:g-new", "role": "owner"}}, uid="p-new"),
                         _entry("person_edit", {"person_id": "new:p-new", "changes": {"email": ["", "n@x.ru"]}},
                                uid="pe-new")])
    assert res["p-new"]["status"] == "applied" and res["pe-new"]["status"] == "applied", res
    person = db.query(Person).filter_by(full_name="Новиков Ник").one()
    assert person.email == "n@x.ru" and garage.ownerships[0].person_id == person.id


def test_edit_right_after_create_no_false_conflict(client, db):
    """Новый гараж/человек получает в комментарий пометку «внесено без сети» —
    правка с того же телефона по «new:» не считается конфликтом."""
    _setup(db)
    login(client, "field", "pw")
    res = _sync(client, [
        _entry("garage_create", {"number": "300", "area_sqm": "20"}, uid="g-300"),
        _entry("garage_edit", {"garage_id": "new:g-300", "changes": {"comment": ["", "ворота синие"]}}, uid="ge-300"),
        _entry("person_create", {"fields": {"full_name": "Комментов Ком"}}, uid="p-300"),
        _entry("person_edit", {"person_id": "new:p-300", "changes": {"comment": ["", "звонить вечером"]}}, uid="pe-300"),
    ])
    assert all(r["status"] == "applied" for r in res.values()), res
    assert db.query(Garage).filter_by(number="300").one().comment == "ворота синие"


def test_ref_to_entry_not_applied_waits(client, db):
    _setup(db)
    login(client, "field", "pw")
    res = _sync(client, [
        _entry("garage_create", {"number": "7", "area_sqm": "20"}, uid="g-dup"),  # №7 уже есть
        _entry("meter", {"garage_id": "new:g-dup", "meter_number": "X"}, uid="m-dup"),
    ])
    assert res["g-dup"]["status"] == "review" and "уже есть" in res["g-dup"]["message"]
    assert res["m-dup"]["status"] == "review" and "ещё не внесён" in res["m-dup"]["message"]


def test_garage_create_requires_area(client, db):
    _setup(db)
    login(client, "field", "pw")
    res = _sync(client, [_entry("garage_create", {"number": "200", "area_sqm": ""}, uid="g-noarea")])
    assert res["g-noarea"]["status"] == "review"
    assert db.query(Garage).filter_by(number="200").first() is None


def test_garage_edit_and_conflict(client, db):
    garage, _owner, _meter, _user = _setup(db)
    login(client, "field", "pw")
    garage_id = garage.id
    res = _sync(client, [_entry("garage_edit", {"garage_id": garage_id, "changes": {
        "comment": ["", "сломан замок"], "land_privatized": [False, True]}}, uid="ge1")])
    assert res["ge1"]["status"] == "applied", res
    db.expire_all()
    garage = db.get(Garage, garage_id)
    assert garage.comment == "сломан замок" and garage.land_privatized
    garage.comment = "правка на сайте"
    db.commit()
    res = _sync(client, [_entry("garage_edit", {"garage_id": garage_id, "changes": {"comment": ["сломан замок", "починили"]}},
                                uid="ge2")])
    assert res["ge2"]["status"] == "review" and "правка на сайте" in res["ge2"]["message"]
    entry = db.query(FieldEntry).filter_by(uuid="ge2").one()
    resp = client.post(f"/offline/entries/{entry.id}/force")
    assert resp.status_code == 302
    db.expire_all()
    assert db.get(Garage, garage_id).comment == "починили"
    # номер занят
    make_garage(db, "8")
    db.commit()
    res = _sync(client, [_entry("garage_edit", {"garage_id": garage_id, "changes": {"number": ["7", "8"]}}, uid="ge3")])
    assert res["ge3"]["status"] == "review" and "№8 уже есть" in res["ge3"]["message"]


def test_unlink_owner_and_contact(client, db):
    garage, owner, _meter, _user = _setup(db)
    co = make_person(db, "Совладелец Сергей")
    contact = make_person(db, "Контакт Карл")
    db.query(GarageOwnership).filter_by(garage_id=garage.id).one().share = Decimal("0.5")
    make_ownership(db, garage, co, share=Decimal("0.5"))
    db.add(GarageContact(garage_id=garage.id, person_id=contact.id))
    db.commit()
    gid, oid, coid, cid = garage.id, owner.id, co.id, contact.id
    login(client, "field", "pw")
    res = _sync(client, [
        _entry("unlink", {"garage_id": gid, "person_id": cid, "role": "contact"}, uid="u-c"),
        _entry("unlink", {"garage_id": gid, "person_id": coid, "role": "owner", "reason": "продал долю"}, uid="u-o"),
        _entry("unlink", {"garage_id": gid, "person_id": coid, "role": "owner"}, uid="u-o2"),  # уже снят
    ])
    assert all(r["status"] == "applied" for r in res.values()), res
    assert "уже не собственник" in res["u-o2"]["message"]
    db.expire_all()
    owners = db.query(GarageOwnership).filter_by(garage_id=gid).all()
    assert [(o.person_id, o.share) for o in owners] == [(oid, Decimal("1"))]  # доля пересчитана
    assert db.query(GarageContact).filter_by(garage_id=gid).count() == 0
    event = db.query(GarageOwnershipEvent).filter_by(person_id=coid).order_by(GarageOwnershipEvent.id.desc()).first()
    assert "продал долю" in event.comment and "без сети" in event.comment


def test_share_change_with_conflict(client, db):
    garage, owner, _meter, _user = _setup(db)
    co = make_person(db, "Совладелец Сергей")
    db.query(GarageOwnership).filter_by(garage_id=garage.id).one().share = Decimal("0.5")
    make_ownership(db, garage, co, share=Decimal("0.5"))
    db.commit()
    gid, oid, coid = garage.id, owner.id, co.id
    login(client, "field", "pw")
    res = _sync(client, [_entry("share", {"garage_id": gid, "person_id": coid, "share": "0.25", "old_share": "0.5"},
                                uid="s1")])
    assert res["s1"]["status"] == "applied", res
    assert db.query(GarageOwnership).filter_by(person_id=coid).one().share == Decimal("0.25")
    res = _sync(client, [_entry("share", {"garage_id": gid, "person_id": oid, "share": "0.7", "old_share": "0.6"},
                                uid="s2")])
    assert res["s2"]["status"] == "review" and "изменили" in res["s2"]["message"]


def test_person_archive(client, db):
    garage, owner, _meter, _user = _setup(db)
    chair = make_person(db, "Председатель Пред")
    chair.is_chairman = True
    db.commit()
    oid, chid, gid = owner.id, chair.id, garage.id
    login(client, "field", "pw")
    res = _sync(client, [_entry("person_archive", {"person_id": oid, "reason": "умер"}, uid="a1"),
                         _entry("person_archive", {"person_id": oid}, uid="a2")])
    assert res["a1"]["status"] == "applied" and "уже в архиве" in res["a2"]["message"], res
    db.expire_all()
    person = db.get(Person, oid)
    assert person.is_archived and person.archived_reason == "умер"
    assert db.query(GarageOwnership).filter_by(garage_id=gid).count() == 0
    # Права — как на сайте: член правления не отправляет в архив председателя с учётной записью.
    make_user(db, "chair", "pw", RoleEnum.CHAIRMAN, person=db.get(Person, chid))
    db.commit()
    res = _sync(client, [_entry("person_archive", {"person_id": chid}, uid="a3")])
    assert res["a3"]["status"] == "review" and "председатель" in res["a3"]["message"]
    assert not db.get(Person, chid).is_archived
    assert db.query(User).filter_by(username="chair").one().is_active


def test_entries_page_describes_new_kinds(client, db):
    _setup(db)
    login(client, "field", "pw")
    _sync(client, [_entry("garage_create", {"number": "7", "area_sqm": "20"}, uid="g-x"),
                   _entry("unlink", {"garage_id": "new:g-x", "person_id": 1, "role": "owner"}, uid="u-x")])
    html = client.get("/offline/entries").get_data(as_text=True)
    assert "Новый гараж" in html and "№7, 20 м²" in html and "новый гараж: снять собственника" in html
