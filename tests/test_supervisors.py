"""
Старшие по гаражам (app/supervisors.py): председатель назначает, у старшего
списки гаражей и людей по умолчанию — только его, выбор охвата запоминается.
"""
from app.models import GarageSupervisor, RoleEnum, User
from app.models import GarageMapShape
from app.supervisors import format_spec

from tests.conftest import login, make_garage, make_ownership, make_person, make_user


def _garages(db, numbers):
    return [make_garage(db, number=n) for n in numbers]


def test_format_spec(db):
    garages = _garages(db, ["1", "2", "3", "5", "61а", "1н", "2н", "3н", "Б"])
    assert format_spec(garages) == "1-3, 5, 1н-3н, 61а, Б"
    assert format_spec([g for g in garages if g.number in ("1", "2")]) == "1, 2"


def _setup(db):
    g1, g2, g3 = _garages(db, ["1", "2", "3"])
    db.add(GarageMapShape(kind="garage", garage_id=g3.id, points="[[0,0],[10,0],[10,10],[0,10]]"))
    owner1, owner3 = make_person(db, "Иванов Иван"), make_person(db, "Петров Пётр")
    make_ownership(db, g1, owner1)
    make_ownership(db, g3, owner3)
    senior = make_person(db, "Старший Ряда")
    make_user(db, "senior", "pass12345", role=RoleEnum.BOARD, person=senior)
    chair = make_person(db, "Председатель")
    make_user(db, "chair", "pass12345", role=RoleEnum.CHAIRMAN, person=chair)
    db.commit()
    return senior, [g1, g2, g3]


def test_chairman_assigns_and_senior_sees_only_his(client, db):
    senior, garages = _setup(db)
    login(client, "chair", "pass12345")
    g1, g2 = garages[0], garages[1]
    page = client.get(f"/garages/supervisors/edit?person_id={senior.id}").get_data(as_text=True)
    assert "supSvg" in page
    # гараж 3 нарисован на схеме, 1 и 2 — нет: они галочками под схемой
    assert f'id="supG{g1.id}"' in page and f'id="supG{garages[2].id}"' not in page
    client.post(f"/garages/supervisors/edit?person_id={senior.id}", data={"garage_id": [g1.id, g2.id, 99999]})
    assert {s.garage_id for s in db.query(GarageSupervisor)} == {g1.id, g2.id}
    # у председателя своих гаражей нет — «Мои» не предлагаются, «Старшие» есть
    body = client.get("/persons/").get_data(as_text=True)
    assert "Мои гаражи" not in body and "Старшие (1)" in body
    client.get("/auth/logout")

    login(client, "senior", "pass12345")
    body = client.get("/garages/").get_data(as_text=True)
    assert "Мои гаражи (2)" in body
    assert 'data-sort-value="3"' not in body
    body = client.get("/persons/").get_data(as_text=True)
    assert "Иванов Иван" in body and "Петров Пётр" not in body
    # «Все» — запоминается
    body = client.get("/persons/?scope=all").get_data(as_text=True)
    assert "Петров Пётр" in body
    assert "Петров Пётр" in client.get("/persons/").get_data(as_text=True)
    assert db.query(User).filter_by(username="senior").one().persons_scope == "all"


def test_member_cannot_manage(client, db):
    senior, garages = _setup(db)
    login(client, "senior", "pass12345")
    assert client.get("/garages/supervisors/").status_code == 403
    client.post(f"/garages/supervisors/edit?person_id={senior.id}", data={"garage_id": [garages[0].id]})
    assert db.query(GarageSupervisor).count() == 0


def test_delete_supervisor(client, db):
    senior, garages = _setup(db)
    login(client, "chair", "pass12345")
    client.post(f"/garages/supervisors/edit?person_id={senior.id}", data={"garage_id": [garages[2].id]})
    assert "Старший Ряда" in client.get("/garages/supervisors/").get_data(as_text=True)
    client.post(f"/garages/supervisors/{senior.id}/delete")
    assert db.query(GarageSupervisor).count() == 0
