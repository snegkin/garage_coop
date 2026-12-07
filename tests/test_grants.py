"""Администратор сайта (User.is_admin): технические разделы, мастер настройки и
опасные массовые операции — только у него, не у председателя."""
from app.models import Person, RoleEnum, User
from tests.conftest import login, make_person, make_user


def _users(db):
    chair_p = make_person(db, "Председатель Пётр", is_chairman=True)
    board_p = make_person(db, "Технарь Тимофей", is_board_member=True)
    other_p = make_person(db, "Другой Член Правления", is_board_member=True)
    chair = make_user(db, "chair", "pw", RoleEnum.CHAIRMAN, person=chair_p)
    board = make_user(db, "tech", "pw", RoleEnum.BOARD, person=board_p)
    other = make_user(db, "other", "pw", RoleEnum.BOARD, person=other_p)
    member = make_user(db, "member", "pw", RoleEnum.MEMBER)
    admin = make_user(db, "admin", "pw", RoleEnum.MEMBER)
    admin.is_admin = True
    db.commit()
    return chair, board, other, member, admin


def _as(client, username):
    client.get("/auth/logout")
    login(client, username, "pw")


def _denied(client, url):
    return "Недостаточно прав" in client.get(url, follow_redirects=True).get_data(as_text=True)


def test_chairman_has_no_technical_sections(client, db):
    _users(db)
    _as(client, "chair")
    for url in ("/max/", "/telegram/", "/persons/accounts", "/setup/", "/finance/account-format"):
        assert _denied(client, url), url
    html = client.get("/dashboard", follow_redirects=True).get_data(as_text=True)
    assert "СМС и мессенджеры" not in html and "Учётные записи" not in html and "Мастер первоначальной настройки" not in html


def test_admin_without_board_role_reaches_technical_sections(client, db):
    _users(db)
    _as(client, "admin")
    for url in ("/max/", "/telegram/", "/persons/accounts", "/setup/", "/finance/account-format"):
        assert client.get(url).status_code == 200, url
    assert 'href="/menu/admin"' in client.get("/dashboard", follow_redirects=True).get_data(as_text=True)
    html = client.get("/menu/admin").get_data(as_text=True)
    assert "СМС и мессенджеры" in html and "Учётные записи" in html and "Мастер первоначальной настройки" in html
    # Решения председателя — нет.
    assert _denied(client, "/finance/mass-charge")


def test_only_admin_appoints_admin(client, db):
    _chair, board, *_ = _users(db)
    _as(client, "chair")
    client.post(f"/persons/accounts/{board.id}/admin")
    db.refresh(board)
    assert board.is_admin is False
    _as(client, "admin")
    client.post(f"/persons/accounts/{board.id}/admin")
    db.refresh(board)
    assert board.is_admin is True
    _as(client, "tech")
    assert client.get("/max/").status_code == 200


def test_last_admin_cannot_be_removed_or_disabled(client, db):
    *_, admin = _users(db)
    _as(client, "admin")
    client.post(f"/persons/accounts/{admin.id}/admin")
    client.post(f"/persons/accounts/{admin.id}/toggle-active")
    db.refresh(admin)
    assert admin.is_admin is True and admin.is_active is True


def test_admin_can_step_down_when_another_exists(client, db):
    _chair, board, *_rest, admin = _users(db)
    board.is_admin = True
    db.commit()
    _as(client, "admin")
    client.post(f"/persons/accounts/{admin.id}/admin")
    db.refresh(admin)
    assert admin.is_admin is False


def test_board_cannot_touch_admin_or_chairman_accounts(client, db):
    chair, board, other, _member, admin = _users(db)
    _as(client, "tech")
    old_hash = chair.password_hash
    html = client.post(f"/persons/{chair.person_id}/account/reset-password", follow_redirects=True).get_data(as_text=True)
    db.refresh(chair)
    assert chair.password_hash == old_hash
    assert "меняет только администратор" in html
    # Админа с карточкой рядовой член правления тоже не трогает.
    admin_p = make_person(db, "Админ Анна")
    admin.person_id = admin_p.id
    db.commit()
    client.post(f"/persons/{admin_p.id}/account/toggle-active")
    db.refresh(admin)
    assert admin.is_active is True
    # Обычного члена правления — можно.
    client.post(f"/persons/{other.person_id}/account/toggle-active")
    db.refresh(other)
    assert other.is_active is False


def test_admin_manages_chairman_account(client, db):
    chair, *_ = _users(db)
    _as(client, "admin")
    client.post(f"/persons/accounts/{chair.id}/toggle-active")
    db.refresh(chair)
    assert chair.is_active is False


def test_dangerous_operations_admin_only(client, db):
    from app.models import FeeType, MemberAccount, Charge
    chair, *_ = _users(db)
    person = make_person(db, "Должник Д")
    ft = FeeType(code="penalty", name="Пени", is_penalty=True)
    db.add(ft)
    db.flush()
    acc = MemberAccount(person_id=person.id, fee_type_id=ft.id, account_number="P-1")
    db.add(acc)
    db.flush()
    db.add(Charge(account_id=acc.id, year=2026, amount=100))
    db.commit()
    _as(client, "chair")
    client.post("/finance/member-accounts/delete-penalties")
    client.post(f"/persons/{person.id}/delete", data={"confirm": "1"})
    assert db.query(Charge).count() == 1
    assert db.get(Person, person.id) is not None
    _as(client, "admin")
    client.post("/finance/member-accounts/delete-penalties")
    assert db.query(Charge).count() == 0


def test_unconfigured_sections_hidden_unless_admin(client, db):
    _users(db)
    _as(client, "chair")
    html = client.get("/dashboard", follow_redirects=True).get_data(as_text=True)
    assert "Видеонаблюдение" not in html and "Мониторинг электропитания" not in html and ">Почта<" not in html
    _as(client, "admin")  # может настроить — видит
    html = client.get("/dashboard", follow_redirects=True).get_data(as_text=True)
    assert "Видеонаблюдение" in html and "Мониторинг электропитания" in html


def test_configured_section_visible_to_board(client, db):
    from app.models import DvrRecorder
    _users(db)
    db.add(DvrRecorder(name="Регистратор", host="10.0.0.2"))
    db.commit()
    _as(client, "tech")
    assert "Видеонаблюдение" in client.get("/dashboard", follow_redirects=True).get_data(as_text=True)


def test_admin_hides_handed_over_sections(client, db):
    *_, admin = _users(db)
    admin.person_id = make_person(db, "Админ Анна").id
    db.commit()
    _as(client, "admin")
    profile = client.get("/cabinet/profile").get_data(as_text=True)
    assert "Мои разделы в меню" in profile
    client.post("/cabinet/profile/menu-sections", data={"show_accounts_bank": "1"})
    db.refresh(admin)
    assert set(admin.hidden_sections.split(",")) == {"messengers", "mail_login", "equipment"}
    assert "Видеонаблюдение" not in client.get("/dashboard", follow_redirects=True).get_data(as_text=True)
    html = client.get("/menu/admin").get_data(as_text=True)
    assert "СМС и мессенджеры" not in html and "Сервер" not in html
    assert "Учётные записи" in html
    assert client.get("/max/").status_code == 200  # доступ остался


def test_chairman_has_no_menu_sections_block(client, db):
    _users(db)
    _as(client, "chair")
    assert "Мои разделы в меню" not in client.get("/cabinet/profile").get_data(as_text=True)
