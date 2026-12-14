"""
Главная страница сайта (`/`, app/main.py: index()) — общедоступна и сама
по себе (по прямому переходу) отдаёт 200 для ЛЮБОЙ роли без редиректов.
Показывает новости (news.latest_news()), компактное превью
видеонаблюдения (surveillance.recorders_with_combined_snapshots()) и
последние объявления с доски (bulletin.latest_posts()) — только вошедшим:
гостю не показываем, посторонние регистрировались ради объявлений.

Но это НЕ единственная "главная": для правления/председателя рабочей
главной остаётся дашборд (по прямой просьбе) — лого в шапке и вход по
умолчанию (без явного next) для них ведут на /dashboard, а не на /;
для рядовых членов и анонимных — на / (см. auth._complete_login,
tests ниже).
"""
from app.models import RoleEnum, News, BulletinPost, BulletinCategory

from tests.conftest import make_user, login


def test_home_accessible_to_anonymous(db, client):
    resp = client.get("/")
    assert resp.status_code == 200


def test_home_accessible_to_logged_in_member(db, client):
    make_user(db, "member1", "pass12345", role=RoleEnum.MEMBER)
    db.commit()
    login(client, "member1", "pass12345")

    resp = client.get("/")
    assert resp.status_code == 200


def test_home_shows_news(db, client):
    db.add(News(title="Собрание перенесено", body="Текст новости"))
    db.commit()

    body = client.get("/").get_data(as_text=True)
    assert "Собрание перенесено" in body


def test_home_renders_full_formatting_not_flattened_excerpt(db, client):
    """Раньше длинная новость на главной показывалась текстовым превью
    без разметки (news_format.excerpt — сплошная строка, переносы абзацев
    схлопнуты в пробелы) — «сбитое форматирование» до перехода на полную
    страницу. Теперь на главной всегда полный render_news_html(), как и на
    самой странице новости — просто визуально свёрнутый по высоте (CSS
    .is-collapsible), без обрезки текста и без перехода на другую страницу."""
    long_body = "**Жирный текст.** " + ("Много слов подряд. " * 40)
    db.add(News(title="Длинная новость", body=long_body))
    db.commit()

    body = client.get("/").get_data(as_text=True)
    assert "<strong>Жирный текст.</strong>" in body
    # data-expand-label — атрибут самой кнопки, а не текст комментария в
    # общем CSS (в отличие от голых классов is-collapsible/
    # js-collapsible-toggle, которые упоминаются в комментарии в base.html
    # на КАЖДОЙ странице и потому не годятся как точный маркер).
    assert 'data-expand-label="Читать дальше ↓"' in body
    assert '/news/' not in body  # никакой ссылки на отдельную страницу


def test_home_short_news_has_no_collapse_toggle(db, client):
    db.add(News(title="Короткая новость", body="Всего пара слов."))
    db.commit()

    body = client.get("/").get_data(as_text=True)
    assert "Короткая новость" in body
    assert 'data-expand-label="' not in body


# ---------------------------------------------------------------------------
# Управление новостями прямо в ленте — отдельной страницы со списком нет
# (см. app/news.py: у latest_news()/view() докстрингов, list_news() удалён)
# ---------------------------------------------------------------------------

def test_board_sees_add_and_manage_news_buttons_in_feed(db, client):
    db.add(News(title="Новость для правки", body="Текст"))
    db.commit()
    item = db.query(News).one()

    make_user(db, "board1", "pass12345", role=RoleEnum.BOARD)
    db.commit()
    login(client, "board1", "pass12345")

    body = client.get("/").get_data(as_text=True)
    assert 'href="/news/new"' in body
    assert f'/news/{item.id}/edit' in body
    assert f'/news/{item.id}/delete' in body


def test_member_does_not_see_manage_news_buttons_in_feed(db, client):
    db.add(News(title="Новость", body="Текст"))
    db.commit()
    item = db.query(News).one()

    make_user(db, "member1", "pass12345", role=RoleEnum.MEMBER)
    db.commit()
    login(client, "member1", "pass12345")

    body = client.get("/").get_data(as_text=True)
    assert "/news/new" not in body
    assert f'/news/{item.id}/edit' not in body
    assert f'/news/{item.id}/delete' not in body


def test_anonymous_does_not_see_manage_news_buttons_in_feed(db, client):
    db.add(News(title="Новость", body="Текст"))
    db.commit()
    item = db.query(News).one()

    body = client.get("/").get_data(as_text=True)
    assert "/news/new" not in body
    assert f'/news/{item.id}/edit' not in body


def test_news_list_page_no_longer_exists(client):
    resp = client.get("/news/")
    assert resp.status_code == 404


def test_board_can_add_edit_delete_news_and_lands_back_on_home(db, client):
    make_user(db, "board1", "pass12345", role=RoleEnum.BOARD)
    db.commit()
    login(client, "board1", "pass12345")

    resp = client.post("/news/new", data={"title": "Заголовок", "body": "Текст новости"})
    assert resp.status_code == 302
    assert resp.headers["Location"] == "/"
    item = db.query(News).filter_by(title="Заголовок").one()

    resp = client.post(f"/news/{item.id}/edit", data={"title": "Заголовок", "body": "Новый текст"})
    assert resp.status_code == 302
    assert resp.headers["Location"] == "/"

    resp = client.post(f"/news/{item.id}/delete")
    assert resp.status_code == 302
    assert resp.headers["Location"] == "/"
    assert db.query(News).filter_by(id=item.id).first() is None


def test_home_shows_surveillance_section_without_recorders(client):
    body = client.get("/").get_data(as_text=True)
    assert "Видеонаблюдение" in body
    assert "Регистраторы видеонаблюдения ещё не добавлены." in body


def test_home_hides_bulletin_from_anonymous(db, client):
    """Даже общедоступное объявление гостю на главной не показываем."""
    db.add(BulletinPost(
        category=BulletinCategory.SELL, title="Продам гараж", description="x",
        contact="+7 900 000-00-00", is_members_only=False,
    ))
    db.commit()

    body = client.get("/").get_data(as_text=True)
    assert "Продам гараж" not in body
    assert "Последние объявления" not in body

    make_user(db, "member1", "pass12345", role=RoleEnum.MEMBER)
    db.commit()
    login(client, "member1", "pass12345")
    assert "Продам гараж" in client.get("/").get_data(as_text=True)


def test_home_hides_members_only_bulletin_post_from_anonymous(db, client):
    db.add(BulletinPost(
        category=BulletinCategory.SELL, title="Только для своих", description="x",
        contact="+7 900 000-00-00", is_members_only=True,
    ))
    db.commit()

    anon_body = client.get("/").get_data(as_text=True)
    assert "Только для своих" not in anon_body

    make_user(db, "member1", "pass12345", role=RoleEnum.MEMBER)
    db.commit()
    login(client, "member1", "pass12345")
    member_body = client.get("/").get_data(as_text=True)
    assert "Только для своих" in member_body


def test_home_still_reachable_directly_for_board(db, client):
    """Дашборд — рабочая "главная" для правления по умолчанию, но сама
    главная сайта (/) при прямом переходе по-прежнему отдаёт 200, не
    редиректит правление куда-либо ещё."""
    make_user(db, "board1", "pass12345", role=RoleEnum.BOARD)
    db.commit()
    login(client, "board1", "pass12345")

    resp = client.get("/")
    assert resp.status_code == 200


def test_navbar_brand_links_to_dashboard_for_board_and_home_for_member(db, client):
    make_user(db, "board1", "pass12345", role=RoleEnum.BOARD)
    make_user(db, "member1", "pass12345", role=RoleEnum.MEMBER)
    db.commit()

    login(client, "board1", "pass12345")
    board_body = client.get("/dashboard").get_data(as_text=True)
    assert 'href="/dashboard"' in board_body
    client.get("/auth/logout")

    login(client, "member1", "pass12345")
    member_body = client.get("/").get_data(as_text=True)
    assert 'href="/dashboard"' not in member_body
    assert 'class="navbar-brand" href="/"' in member_body


def test_login_dropdown_present_only_for_anonymous(db, client):
    anon_body = client.get("/").get_data(as_text=True)
    assert 'name="username"' in anon_body

    make_user(db, "member1", "pass12345", role=RoleEnum.MEMBER)
    db.commit()
    login(client, "member1", "pass12345")
    member_body = client.get("/").get_data(as_text=True)
    assert 'name="username"' not in member_body


def test_login_from_arbitrary_page_returns_there_not_to_dashboard(db, client):
    """Имитирует сабмит дропдауна «Войти» из шапки со страницы доски
    объявлений — next не дашборд/кабинет, а именно та же страница."""
    make_user(db, "board1", "pass12345", role=RoleEnum.BOARD)
    db.commit()

    resp = client.post(
        "/auth/login", data={"username": "board1", "password": "pass12345"},
        query_string={"next": "/bulletin/"},
    )
    assert resp.status_code == 302
    assert resp.headers["Location"] == "/bulletin/"


def test_login_from_login_page_without_next_lands_on_home_for_member(db, client):
    make_user(db, "member1", "pass12345", role=RoleEnum.MEMBER)
    db.commit()

    resp = client.post("/auth/login", data={"username": "member1", "password": "pass12345"})
    assert resp.status_code == 302
    assert resp.headers["Location"] == "/"


def test_login_from_login_page_without_next_lands_on_dashboard_for_board(db, client):
    """Для правления/председателя дашборд остаётся рабочей "главной" — в
    отличие от рядовых членов, их без явного next уводит не на главную
    сайта, а сразу на дашборд (см. auth._complete_login)."""
    make_user(db, "board1", "pass12345", role=RoleEnum.BOARD)
    db.commit()

    resp = client.post("/auth/login", data={"username": "board1", "password": "pass12345"})
    assert resp.status_code == 302
    assert resp.headers["Location"] == "/dashboard"


def test_login_required_redirect_still_returns_to_originally_requested_page(db, client):
    """Регрессия: login_required-редирект (например, на /wiki/) с явным
    next по-прежнему должен возвращать туда же после входа — это не
    затронуто переносом дефолта на главную (см. auth._complete_login)."""
    make_user(db, "member1", "pass12345", role=RoleEnum.MEMBER)
    db.commit()

    resp = client.get("/wiki/")
    assert resp.status_code == 302
    assert resp.headers["Location"].startswith("/auth/login?next=")
    assert "wiki" in resp.headers["Location"]

    resp = client.post(
        "/auth/login", data={"username": "member1", "password": "pass12345"},
        query_string={"next": "/wiki/"},
    )
    assert resp.status_code == 302
    assert resp.headers["Location"] == "/wiki/"


def test_web_manifest_is_public_and_names_cooperative(db, client):
    """PWA-манифест (main.web_manifest) — без входа: браузер запрашивает его
    ещё на странице логина, чтобы предложить установку."""
    from app.models import Cooperative
    db.add(Cooperative(full_name="Гаражно-строительный кооператив «Тест»", short_name="ГСК Тест", inn="7610037501", kpp="761001001", ogrn="1027600000000"))
    db.commit()

    resp = client.get("/manifest.webmanifest")
    assert resp.status_code == 200 and resp.mimetype == "application/manifest+json"
    data = resp.get_json(force=True)
    assert data["name"] == "ГСК Тест" and data["display"] == "standalone" and data["start_url"] == "/"
    for icon in data["icons"]:
        assert client.get(icon["src"]).status_code == 200
    assert {i["purpose"] for i in data["icons"]} == {"any", "maskable"}
    # по нему Chrome на Android отвечает getInstalledRelatedApps() (_install_app.html)
    assert data["related_applications"] == [{"platform": "webapp", "url": "https://localhost/manifest.webmanifest"}]
    assert 'rel="manifest"' in client.get("/").get_data(as_text=True)


def test_web_manifest_name_has_no_quotes(db, client):
    """Кавычки в названии ярлыка часть Android-лаунчеров обрезает, и Chrome
    снова и снова предлагал «переименовать» приложение — в манифесте и в
    apple-mobile-web-app-title название без кавычек любого вида."""
    from app.models import Cooperative
    db.add(Cooperative(full_name="Гаражный массив «Восход»", short_name='ГМ  "Восход"', inn="7610037501", kpp="761001001", ogrn="1027600000000"))
    db.commit()

    data = client.get("/manifest.webmanifest").get_json(force=True)
    assert data["name"] == data["short_name"] == "ГМ Восход"
    assert '<meta name="apple-mobile-web-app-title" content="ГМ Восход">' in client.get("/").get_data(as_text=True)


def test_privacy_page_is_public_and_linked_from_login(db, client):
    from app.models import Cooperative
    db.add(Cooperative(full_name="ГСК «Тест»", inn="7610037501", kpp="761001001", ogrn="1027600000000", email="board@example.com"))
    db.commit()
    body = client.get("/privacy").get_data(as_text=True)
    assert "Политика конфиденциальности" in body and "7610037501" in body and "board@example.com" in body
    assert "/privacy" in client.get("/auth/login").get_data(as_text=True)


def test_install_app_block_on_home_and_profile(db, client):
    """Предложение установить PWA (_install_app.html) — скрыто до решения JS
    (beforeinstallprompt / iOS), на главной — с крестиком, в профиле — без."""
    from tests.conftest import make_person, make_user, login
    home = client.get("/").get_data(as_text=True)
    assert 'id="installApp"' in home and 'id="installAppClose"' in home
    # hidden — на обёртке без d-flex: display:flex !important перебивал hidden,
    # блок был виден всегда и не закрывался.
    assert '<div id="installApp" hidden>' in home

    make_user(db, "pwa_user", "pass12345", person=make_person(db))
    db.commit()
    login(client, "pwa_user", "pass12345")
    profile = client.get("/cabinet/profile").get_data(as_text=True)
    assert 'id="installApp"' in profile and 'id="installAppClose"' not in profile
