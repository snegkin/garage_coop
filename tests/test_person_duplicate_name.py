"""Новый человек на сайте (persons.create): то же ФИО в другом регистре или
с «ё» вместо «е» — предупреждение с найденными, введённое не теряется,
«Это другой человек, добавить» заводит второго (в тетрадях люди часто
записаны одной фамилией)."""
from app.models import Person, RoleEnum
from tests.conftest import login, make_garage, make_ownership, make_person, make_user


def _board(client, db):
    make_user(db, "board", "pw", RoleEnum.BOARD)
    db.commit()
    login(client, "board", "pw")


def test_same_name_other_case_warns_and_keeps_input(client, db):
    existing = make_person(db, "Семёнов Пётр")
    make_ownership(db, make_garage(db, "12"), existing)
    _board(client, db)

    resp = client.post("/persons/new", data={
        "full_name": "  семенов   петр ", "phones": "+7 900 000-00-01", "comment": "из тетради", "next": "/garages/new",
    })
    html = resp.get_data(as_text=True)
    assert resp.status_code == 200
    assert "уже есть" in html and f"/persons/{existing.id}" in html and "№12" in html
    assert "семенов" in html
    assert "+7 900 000-00-01" in html and "из тетради" in html
    assert 'name="next" value="/garages/new"' in html
    assert 'name="allow_duplicate"' in html
    assert db.query(Person).count() == 1


def test_confirmed_duplicate_is_created(client, db):
    make_person(db, "Иванов")
    _board(client, db)
    resp = client.post("/persons/new", data={"full_name": "ИВАНОВ", "allow_duplicate": "1"})
    assert resp.status_code == 302
    assert sorted(p.full_name for p in db.query(Person)) == sorted(["Иванов", "ИВАНОВ"])


def test_unique_name_created_with_normalized_spaces(client, db):
    make_person(db, "Иванов")
    _board(client, db)
    resp = client.post("/persons/new", data={"full_name": " Петров  Иван ", "phones": "123"})
    assert resp.status_code == 302
    p = db.query(Person).filter(Person.full_name == "Петров Иван").one()
    assert [ph.number for ph in p.phones] == ["123"]
