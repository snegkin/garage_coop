"""Временный пароль первого входа — 4 цифры, поэтому после пяти неверных
попыток подряд вход закрыт, пока правление не сбросит пароль
(auth.TEMP_PASSWORD_MAX_FAILURES). Своего пароля это не касается."""
import re

from app.login_generation import generate_password
from app.models import RoleEnum, User
from tests.conftest import make_person, make_user, login


def _user(db, username="newbie"):
    db.expire_all()
    return db.query(User).filter_by(username=username).one()


def _temp_user(db):
    person = make_person(db, full_name="Новиков Пётр")
    user = make_user(db, "newbie", "1234", role=RoleEnum.MEMBER, person=person)
    user.must_change_password = True
    db.commit()
    return person


def test_generated_password_is_four_digits():
    for _ in range(50):
        assert re.fullmatch(r"\d{4}", generate_password())


def test_five_wrong_attempts_lock_temp_password(db, client):
    _temp_user(db)
    for _ in range(5):
        login(client, "newbie", "0000")
    assert _user(db).failed_login_count == 5
    resp = client.post("/auth/login", data={"username": "newbie", "password": "1234"}, follow_redirects=True)
    assert "Вход закрыт" in resp.get_data(as_text=True)
    with client.session_transaction() as sess:
        assert "user_id" not in sess


def test_success_resets_counter(db, client):
    _temp_user(db)
    for _ in range(4):
        login(client, "newbie", "0000")
    login(client, "newbie", "1234")
    assert _user(db).failed_login_count == 0


def test_own_password_not_locked(db, client):
    person = make_person(db, full_name="Старожил")
    make_user(db, "oldtimer", "mypass99", role=RoleEnum.MEMBER, person=person)
    db.commit()
    for _ in range(7):
        login(client, "oldtimer", "wrong")
    assert _user(db, "oldtimer").failed_login_count == 0
    login(client, "oldtimer", "mypass99")
    with client.session_transaction() as sess:
        assert "user_id" in sess


def test_board_reset_unlocks_and_card_shows_lock(db, client):
    person = _temp_user(db)
    for _ in range(5):
        login(client, "newbie", "0000")
    chairman = make_person(db, full_name="Председатель")
    make_user(db, "chairuser", "pass1234", role=RoleEnum.CHAIRMAN, person=chairman)
    db.commit()
    login(client, "chairuser", "pass1234")
    assert "вход закрыт" in client.get(f"/persons/{person.id}").get_data(as_text=True)
    client.post(f"/persons/{person.id}/account/reset-password", data={"password": ""})
    user = _user(db)
    assert user.failed_login_count == 0 and user.must_change_password
    assert "вход закрыт" not in client.get(f"/persons/{person.id}").get_data(as_text=True)
