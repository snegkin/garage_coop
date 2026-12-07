"""
Меню «Кооператив»: в дропдауне только разделы, каждый — страница /menu/<код>
с плитками пунктов (app/nav_sections.py).
"""
from app import nav_sections
from app.models import RoleEnum

from tests.conftest import make_user, login


def _coop_dropdown(body):
    start = body.index(">Кооператив</a>")
    return body[start:body.index("</ul>", start)]


def test_every_item_endpoint_exists(app):
    rules = {rule.endpoint for rule in app.url_map.iter_rules()}
    for section in nav_sections.SECTIONS:
        for item in section.items:
            assert item.endpoint in rules, item.endpoint


def test_board_dropdown_lists_sections_not_items(client, db):
    make_user(db, "board_ns", "pass12345", role=RoleEnum.BOARD)
    db.commit()
    login(client, "board_ns", "pass12345")

    menu = _coop_dropdown(client.get("/dashboard").get_data(as_text=True))
    for code in ("electricity", "registries", "finance", "paperwork", "communications"):
        assert f'href="/menu/{code}"' in menu
    # Отчёты — председателю и бухгалтеру, администрирование — админу
    assert 'href="/menu/reports"' not in menu and 'href="/menu/admin"' not in menu
    # отдельных пунктов в дропдауне больше нет
    assert "Контрагенты" not in menu and "dropdown-header" not in menu
    # оффлайн-режим — отдельным последним пунктом
    assert menu.rstrip().endswith("Оффлайн режим (Белые списки)</a></li>")


def test_section_page_shows_tiles(client, db):
    make_user(db, "board_ns2", "pass12345", role=RoleEnum.BOARD)
    db.commit()
    login(client, "board_ns2", "pass12345")

    body = client.get("/menu/registries").get_data(as_text=True)
    assert 'class="section-tile card' in body
    assert 'href="/counterparties' in body and "Контрагенты" in body
    # «Старшие по гаражам» — председателю или админу
    assert "Старшие по гаражам" not in body
    # раздел подсвечен в дропдауне
    assert 'dropdown-item d-flex align-items-center active" href="/menu/registries"' in body


def test_hidden_section_is_404(client, db):
    make_user(db, "member_ns", "pass12345", role=RoleEnum.MEMBER)
    make_user(db, "board_ns3", "pass12345", role=RoleEnum.BOARD)
    db.commit()
    login(client, "member_ns", "pass12345")
    assert client.get("/menu/finance").status_code == 404
    assert client.get("/menu/nonexistent").status_code == 404

    client.get("/auth/logout")
    login(client, "board_ns3", "pass12345")
    assert client.get("/menu/admin").status_code == 404


def test_admin_and_chairman_sections(client, db):
    make_user(db, "chair_ns", "pass12345", role=RoleEnum.CHAIRMAN, is_admin=True)
    db.commit()
    login(client, "chair_ns", "pass12345")

    for code in ("reports", "admin"):
        assert client.get(f"/menu/{code}").status_code == 200
    body = client.get("/menu/admin").get_data(as_text=True)
    assert 'href="/system-logs' in body or "Сервер" in body
    assert "Мастер первоначальной настройки" in body


def test_offline_item_for_admin_without_board_role(client, db):
    make_user(db, "admin_ns", "pass12345", role=RoleEnum.MEMBER, is_admin=True)
    db.commit()
    login(client, "admin_ns", "pass12345")

    menu = _coop_dropdown(client.get("/cabinet/garages").get_data(as_text=True))
    assert "Оффлайн режим (Белые списки)" in menu and 'href="/menu/admin"' in menu
