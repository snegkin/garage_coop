"""
Правка созыва правления (даты, протокол) и доступ к составу: председатель
или админ сайта (permissions.can_manage_board_terms) — админ дозаполняет
состав, внесённый при запуске, когда председатель сайтом не пользуется.
"""
import datetime as dt

from app.models import RoleEnum, Person, BoardTerm, BoardMember, GeneralMeeting

from tests.conftest import make_user, login


def _term(db):
    chairman = Person(full_name="Вейзе А. А.")
    senior = Person(full_name="Чесноков А. Л.")
    db.add_all([chairman, senior])
    db.flush()
    term = BoardTerm(start_date=dt.date(2026, 11, 23))
    db.add(term)
    db.flush()
    db.add(BoardMember(term_id=term.id, person_id=chairman.id, is_chairman=True))
    return term, senior


def test_admin_not_chairman_can_add_member_and_sees_buttons(db, client):
    term, senior = _term(db)
    make_user(db, "adm", "pass12345", role=RoleEnum.MEMBER, is_admin=True)
    db.commit()
    login(client, "adm", "pass12345")

    body = client.get(f"/governance/board-terms/{term.id}").get_data(as_text=True)
    assert "Добавить в состав" in body
    assert "Изменить созыв" in body

    client.post(f"/governance/board-terms/{term.id}/members/new",
                data={"person_id": senior.id, "role": "старший по ряду"})
    db.expire_all()
    assert {m.person_id for m in db.get(BoardTerm, term.id).members} >= {senior.id}


def test_board_member_cannot_edit_term(db, client):
    term, senior = _term(db)
    make_user(db, "brd", "pass12345", role=RoleEnum.BOARD)
    db.commit()
    login(client, "brd", "pass12345")

    assert "Изменить созыв" not in client.get(f"/governance/board-terms/{term.id}").get_data(as_text=True)
    client.post(f"/governance/board-terms/{term.id}/members/new", data={"person_id": senior.id})
    client.post(f"/governance/board-terms/{term.id}/edit", data={"start_date": "2026-01-01"})
    db.expire_all()
    t = db.get(BoardTerm, term.id)
    assert len(t.members) == 1 and t.start_date == dt.date(2026, 11, 23)


def test_chairman_edits_dates_and_protocol(db, client):
    term, _ = _term(db)
    meeting = GeneralMeeting(date=dt.date(2026, 11, 20))
    db.add(meeting)
    make_user(db, "chair", "pass12345", role=RoleEnum.CHAIRMAN)
    db.commit()
    login(client, "chair", "pass12345")

    client.post(f"/governance/board-terms/{term.id}/edit", data={
        "start_date": "2026-11-20", "end_date": "", "elected_by_meeting_id": meeting.id,
    })
    db.expire_all()
    t = db.get(BoardTerm, term.id)
    assert t.start_date == dt.date(2026, 11, 20)
    assert t.end_date is None
    assert t.elected_by_meeting_id == meeting.id

    # окончание раньше начала — не сохраняется
    client.post(f"/governance/board-terms/{term.id}/edit", data={"start_date": "2026-11-20", "end_date": "2026-01-01"})
    db.expire_all()
    assert db.get(BoardTerm, term.id).end_date is None


def test_second_open_term_rejected(db, client):
    term, _ = _term(db)
    old = BoardTerm(start_date=dt.date(2023, 1, 1), end_date=dt.date(2026, 11, 23))
    db.add(old)
    make_user(db, "chair", "pass12345", role=RoleEnum.CHAIRMAN)
    db.commit()
    login(client, "chair", "pass12345")

    client.post(f"/governance/board-terms/{old.id}/edit", data={"start_date": "2023-01-01", "end_date": ""})
    db.expire_all()
    assert db.get(BoardTerm, old.id).end_date == dt.date(2026, 11, 23)
