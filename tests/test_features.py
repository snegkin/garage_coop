"""
Разделы сайта, отключаемые администратором (app/features.py): пропадают из
меню, их адреса — 404, по умолчанию включено всё.
"""
from app.models import AuditLog, Cooperative, RoleEnum

from tests.conftest import login, make_person, make_user


def _coop(db, disabled=None):
    coop = Cooperative(full_name="ГСК «Тест»", inn="7610037501", kpp="761001001", ogrn="1027600000000",
                       disabled_features=disabled)
    db.add(coop)
    db.commit()
    return coop


def _board(client, db, is_admin=False):
    person = make_person(db, "Председатель Тест")
    make_user(db, "chair", "pass12345", role=RoleEnum.CHAIRMAN, person=person, is_admin=is_admin)
    db.commit()
    login(client, "chair", "pass12345")


def test_everything_on_by_default(client, db):
    _coop(db)
    _board(client, db)
    body = client.get("/garages/").get_data(as_text=True)
    for href in ('href="/forum/', 'href="/wiki/', 'href="/voting/'):
        assert href in body
    assert client.get("/forum/").status_code == 200


def test_disabled_sections_hidden_and_404(client, db):
    _coop(db, "forum,voting,elections,bulletin")
    _board(client, db)
    body = client.get("/garages/").get_data(as_text=True)
    assert 'href="/forum/' not in body
    assert 'href="/voting/' not in body
    assert 'href="/proposals' not in body
    assert 'href="/cabinet/candidacy' not in body
    assert 'href="/wiki/' in body
    for url in ("/forum/", "/voting/", "/proposals/", "/cabinet/candidacy", "/bulletin/"):
        assert client.get(url).status_code == 404, url
    # остальное в кабинете работает
    assert client.get("/cabinet/profile").status_code == 200


def test_anonymous_bottom_nav_without_bulletin(client, db):
    _coop(db, "bulletin")
    body = client.get("/").get_data(as_text=True)
    nav = body[body.index('<nav class="bottom-nav'):]
    nav = nav[:nav.index("</nav>")]
    assert 'href="/bulletin' not in nav
    assert "Последние объявления" not in body


def test_admin_toggles_sections(client, db):
    coop = _coop(db)
    _board(client, db, is_admin=True)
    page = client.get("/admin/features/").get_data(as_text=True)
    assert 'name="on_forum"' in page
    on = {f"on_{code}": "1" for code in ("bulletin", "wiki", "voting", "elections", "meetings", "applications",
                                          "debtors", "garage_map", "control_meters", "meter_photos",
                                          "surveillance", "electricity_monitor", "offline", "offline_disk",
                                          "board_chat")}
    client.post("/admin/features/", data=on)
    db.refresh(coop)
    assert coop.disabled_features == "forum"
    assert client.get("/forum/").status_code == 404
    assert "Форум" in db.query(AuditLog).order_by(AuditLog.id.desc()).first().summary
    client.post("/admin/features/", data={**on, "on_forum": "1"})
    db.refresh(coop)
    assert coop.disabled_features is None
    assert client.get("/forum/").status_code == 200


def test_settings_page_admin_only(client, db):
    _coop(db)
    _board(client, db, is_admin=False)
    assert client.get("/admin/features/").status_code == 302
    client.post("/admin/features/", data={})
    assert db.query(Cooperative).first().disabled_features is None


def test_whitelist_mode_off(client, db, app):
    """«Режим белых списков» отключён: страницы режима — 404, в меню и
    шапке его нет, worker без оффлайн-кеша (только push, кеши стирает),
    телефон стирает слепок; вложенные обмены (Диск, MAX) не действуют."""
    from app import features
    _coop(db, disabled="offline")
    _board(client, db, is_admin=True)
    for url in ("/offline/", "/offline/snapshot.json", "/offline/entries", "/offline/connection-check",
                "/offline/connection-check/logs"):
        assert client.get(url).status_code == 404, url
    page = client.get("/").get_data(as_text=True)
    assert "offlineBanner" not in page and "/offline/" not in page.split("offline/store.js")[0].split("<body")[1]
    assert "coopOffline.wipe()" in page
    sw = client.get("/service-worker.js").get_data(as_text=True)
    assert "OFFLINE_CACHE" not in sw and "caches.delete" in sw and "OFFLINE_URL" not in sw
    with app.test_request_context("/"):
        assert not features.enabled("offline_disk")
    assert "Связь на территории" not in client.get("/menu/admin").get_data(as_text=True)
    settings = client.get("/admin/features/").get_data(as_text=True)
    assert 'name="on_offline"' in settings and "ms-4" in settings


def test_whitelist_mode_on_by_default(client, db):
    _coop(db)
    _board(client, db, is_admin=True)
    assert client.get("/offline/").status_code == 200
    assert "OFFLINE_URL" in client.get("/service-worker.js").get_data(as_text=True)
