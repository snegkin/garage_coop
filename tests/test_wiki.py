"""
Тесты на вики кооператива (app/wiki.py, WikiPage) — справочные заметки,
организованные ДЕРЕВОМ разделов/подразделов (WikiPage.parent_id), не
хронологической лентой, как News. Видимость настраивается ПО СТРАНИЦЕ
через WikiPage.is_internal — тот же принцип, что у Document.is_internal
(см. test_cooperative_documents.py): общедоступная страница видна любому вошедшему
члену, внутренняя — только правлению (не только в списке-дереве, но и при
прямом обращении по id — IDOR). Создают/редактируют/удаляют только
правление независимо от is_internal.

Покрывает также: скрытые узлы не рвут дерево — их видимые потомки
поднимаются к ближайшему видимому предку (_build_visible_tree); нельзя
удалить раздел с детьми; нельзя сделать родителем себя/своего потомка
(защита от цикла).
"""
import io

from app.models import RoleEnum, WikiPage, WikiAttachment
from app.wiki import _slugify, _unique_slug

from tests.conftest import make_person, make_user, login


def _make_page(db, is_internal=False, title="Страница", parent_id=None, body="Текст"):
    page = WikiPage(
        title=title, slug=_unique_slug(_slugify(title)), parent_id=parent_id, body=body, is_internal=is_internal,
    )
    db.add(page)
    db.flush()
    return page


def _make_member(db, username="member1"):
    person = make_person(db, full_name="Member One")
    make_user(db, username, "pass1234", role=RoleEnum.MEMBER, person=person)
    db.commit()


def _make_board(db, username="board1"):
    person = make_person(db, full_name="Board One")
    make_user(db, username, "pass1234", role=RoleEnum.BOARD, person=person)
    db.commit()


# ---------------------------------------------------------------------------
# Видимость (is_internal)
# ---------------------------------------------------------------------------

def test_member_does_not_see_internal_page_in_tree(db, client):
    _make_page(db, is_internal=False, title="Public Page")
    _make_page(db, is_internal=True, title="Internal Page")
    db.commit()
    _make_member(db)

    login(client, "member1", "pass1234")
    resp = client.get("/wiki/")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "Public Page" in body
    assert "Internal Page" not in body


def test_board_sees_both_public_and_internal_pages(db, client):
    _make_page(db, is_internal=False, title="Public Page")
    _make_page(db, is_internal=True, title="Internal Page")
    db.commit()
    _make_board(db)

    login(client, "board1", "pass1234")
    resp = client.get("/wiki/")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "Public Page" in body
    assert "Internal Page" in body


def test_member_cannot_open_internal_page_directly(db, client):
    """IDOR-проверка: даже зная id и прямой URL /wiki/<id>, рядовой член
    не должен получить содержимое внутренней страницы."""
    page = _make_page(db, is_internal=True, title="Internal Page")
    db.commit()
    _make_member(db)

    login(client, "member1", "pass1234")
    resp = client.get(f"/wiki/{page.id}")
    assert resp.status_code == 403


def test_member_can_open_public_page(db, client):
    page = _make_page(db, is_internal=False, title="Public Page")
    db.commit()
    _make_member(db)

    login(client, "member1", "pass1234")
    resp = client.get(f"/wiki/{page.slug}")
    assert resp.status_code == 200


# ---------------------------------------------------------------------------
# Дерево: скрытый предок не должен «рвать» видимость потомков
# ---------------------------------------------------------------------------

def test_visible_child_of_internal_section_promoted_to_root_for_member(db, client):
    section = _make_page(db, is_internal=True, title="Internal Section")
    child = _make_page(db, is_internal=False, title="Public Child", parent_id=section.id)
    db.commit()
    _make_member(db)

    login(client, "member1", "pass1234")
    resp = client.get("/wiki/")
    body = resp.get_data(as_text=True)
    assert "Internal Section" not in body
    assert "Public Child" in body, "visible child of a hidden section must still be reachable in the tree"

    resp = client.get(f"/wiki/{child.slug}")
    assert resp.status_code == 200


def test_board_sees_full_nesting(db, client):
    section = _make_page(db, is_internal=False, title="Section")
    sub = _make_page(db, is_internal=False, title="Subsection", parent_id=section.id)
    leaf = _make_page(db, is_internal=False, title="Leaf Page", parent_id=sub.id)
    db.commit()
    _make_board(db)

    login(client, "board1", "pass1234")
    resp = client.get("/wiki/")
    body = resp.get_data(as_text=True)
    assert "Section" in body and "Subsection" in body and "Leaf Page" in body


# ---------------------------------------------------------------------------
# Права
# ---------------------------------------------------------------------------

def test_only_board_can_create_page(client, db):
    _make_member(db)
    login(client, "member1", "pass1234")
    resp = client.post("/wiki/new", data={
        "title": "Sneaky page",
        "body": "текст",
    })
    assert resp.status_code == 302
    assert db.query(WikiPage).filter_by(title="Sneaky page").first() is None


def test_board_create_page_checkbox_sets_is_internal(db, client):
    _make_board(db)
    login(client, "board1", "pass1234")

    resp = client.post("/wiki/new", data={
        "title": "Camera creds",
        "body": "логин/пароль",
        "is_internal": "on",
    })
    assert resp.status_code == 302
    page = db.query(WikiPage).filter_by(title="Camera creds").first()
    assert page is not None
    assert page.is_internal is True


def test_board_create_page_with_parent(db, client):
    section = _make_page(db, is_internal=False, title="Видеонаблюдение")
    db.commit()
    _make_board(db)
    login(client, "board1", "pass1234")

    resp = client.post("/wiki/new", data={
        "title": "Камера №1", "body": "IP: 10.0.0.5", "parent_id": str(section.id),
    })
    assert resp.status_code == 302
    page = db.query(WikiPage).filter_by(title="Камера №1").first()
    assert page is not None
    assert page.parent_id == section.id


def test_member_cannot_edit_or_delete_page(db, client):
    page = _make_page(db, is_internal=False, title="Public Page")
    db.commit()
    _make_member(db)

    login(client, "member1", "pass1234")
    resp = client.post(f"/wiki/{page.id}/edit", data={"title": "Hacked", "body": "x"})
    assert resp.status_code == 302
    assert db.query(WikiPage).get(page.id).title == "Public Page"

    resp = client.post(f"/wiki/{page.id}/delete")
    assert resp.status_code == 302
    assert db.query(WikiPage).get(page.id) is not None


def test_board_can_edit_page(db, client):
    page = _make_page(db, is_internal=False, title="Old Title")
    db.commit()
    _make_board(db)

    login(client, "board1", "pass1234")
    resp = client.post(f"/wiki/{page.id}/edit", data={
        "title": "New Title", "body": "новый текст", "is_internal": "on",
    })
    assert resp.status_code == 302
    updated = db.query(WikiPage).get(page.id)
    assert updated.title == "New Title"
    assert updated.is_internal is True


def test_body_saved_with_lf(db, client):
    # браузер присылает textarea с CRLF — в базе только LF
    page = _make_page(db, is_internal=False, title="Строки")
    db.commit()
    _make_board(db)
    login(client, "board1", "pass1234")
    client.post(f"/wiki/{page.id}/edit", data={"title": "Строки", "body": "раз\r\n\r\nдва\r\n"})
    db.expire_all()
    assert db.query(WikiPage).get(page.id).body == "раз\n\nдва\n"
    client.post("/wiki/new", data={"title": "Новая", "body": "а\r\nб"})
    assert db.query(WikiPage).filter_by(title="Новая").one().body == "а\nб"


def test_board_can_delete_leaf_page(db, client):
    page = _make_page(db, is_internal=False, title="To Delete")
    db.commit()
    _make_board(db)

    login(client, "board1", "pass1234")
    resp = client.post(f"/wiki/{page.id}/delete")
    assert resp.status_code == 302
    db.expire_all()
    deleted = db.query(WikiPage).get(page.id)
    assert deleted.deleted_at is not None  # мягкое удаление
    assert client.get(f"/wiki/{deleted.slug}").status_code == 404
    assert "To Delete" not in client.get("/wiki/").get_data(as_text=True)
    assert "To Delete" in client.get("/wiki/deleted").get_data(as_text=True)

    client.post(f"/wiki/{page.id}/undelete")
    db.expire_all()
    assert db.query(WikiPage).get(page.id).deleted_at is None
    assert client.get(f"/wiki/{deleted.slug}").status_code == 200


# ---------------------------------------------------------------------------
# Целостность дерева
# ---------------------------------------------------------------------------

def test_cannot_delete_section_with_children(db, client):
    section = _make_page(db, is_internal=False, title="Section")
    _make_page(db, is_internal=False, title="Child", parent_id=section.id)
    db.commit()
    _make_board(db)

    login(client, "board1", "pass1234")
    resp = client.post(f"/wiki/{section.id}/delete", follow_redirects=True)
    assert resp.status_code == 200
    assert db.query(WikiPage).get(section.id) is not None, "section with children must not be deleted"


def test_cannot_set_self_as_parent(db, client):
    page = _make_page(db, is_internal=False, title="Page")
    db.commit()
    _make_board(db)

    login(client, "board1", "pass1234")
    resp = client.post(f"/wiki/{page.id}/edit", data={
        "title": "Page", "body": "текст", "parent_id": str(page.id),
    })
    assert resp.status_code == 200  # переотрисовка формы с ошибкой, не редирект
    unchanged = db.query(WikiPage).get(page.id)
    assert unchanged.parent_id is None


def test_cannot_set_descendant_as_parent(db, client):
    root = _make_page(db, is_internal=False, title="Root")
    child = _make_page(db, is_internal=False, title="Child", parent_id=root.id)
    db.commit()
    _make_board(db)

    login(client, "board1", "pass1234")
    # пытаемся сделать Root ребёнком его же потомка Child — цикл
    resp = client.post(f"/wiki/{root.id}/edit", data={
        "title": "Root", "body": "текст", "parent_id": str(child.id),
    })
    assert resp.status_code == 200
    unchanged = db.query(WikiPage).get(root.id)
    assert unchanged.parent_id is None


def test_reparent_to_valid_new_parent_works(db, client):
    section_a = _make_page(db, is_internal=False, title="Section A")
    section_b = _make_page(db, is_internal=False, title="Section B")
    page = _make_page(db, is_internal=False, title="Movable", parent_id=section_a.id)
    db.commit()
    _make_board(db)

    login(client, "board1", "pass1234")
    resp = client.post(f"/wiki/{page.id}/edit", data={
        "title": "Movable", "body": "текст", "parent_id": str(section_b.id),
    })
    assert resp.status_code == 302
    moved = db.query(WikiPage).get(page.id)
    assert moved.parent_id == section_b.id


# ---------------------------------------------------------------------------
# Обычные (не inline) вложения — файлы вроде конфигурации устройства,
# показываются отдельным списком под текстом страницы (см. wiki.py:
# _save_attachments, _sync_inline_attachments)
# ---------------------------------------------------------------------------

def test_create_page_with_attached_file(db, client):
    _make_board(db)
    login(client, "board1", "pass1234")

    resp = client.post("/wiki/new", data={
        "title": "Настройки роутера", "body": "Текст страницы",
        "attachments": (io.BytesIO(b"config contents"), "router.conf"),
    }, content_type="multipart/form-data")
    assert resp.status_code == 302

    page = db.query(WikiPage).filter_by(title="Настройки роутера").one()
    atts = db.query(WikiAttachment).filter_by(page_id=page.id).all()
    assert len(atts) == 1
    assert atts[0].original_filename == "router.conf"
    assert atts[0].is_inline is False


def test_create_page_with_archive_attachment(db, client):
    _make_board(db)
    login(client, "board1", "pass1234")

    resp = client.post("/wiki/new", data={
        "title": "Бэкап конфигов", "body": "Текст страницы",
        "attachments": (io.BytesIO(b"zip contents"), "backup.zip"),
    }, content_type="multipart/form-data")
    assert resp.status_code == 302

    page = db.query(WikiPage).filter_by(title="Бэкап конфигов").one()
    atts = db.query(WikiAttachment).filter_by(page_id=page.id).all()
    assert len(atts) == 1
    assert atts[0].original_filename == "backup.zip"
    assert atts[0].is_inline is False


def test_create_page_rejects_disallowed_extension(db, client):
    _make_board(db)
    login(client, "board1", "pass1234")

    resp = client.post("/wiki/new", data={
        "title": "Плохое вложение", "body": "Текст страницы",
        "attachments": (io.BytesIO(b"MZ..."), "malware.exe"),
    }, content_type="multipart/form-data")
    assert resp.status_code == 302

    page = db.query(WikiPage).filter_by(title="Плохое вложение").one()
    atts = db.query(WikiAttachment).filter_by(page_id=page.id).all()
    assert len(atts) == 0


def test_view_page_shows_attached_file_as_download_link(db, client):
    page = _make_page(db, title="С конфигом")
    db.add(WikiAttachment(page_id=page.id, original_filename="device.conf", stored_filename="stored123.conf", is_inline=False))
    db.commit()
    _make_board(db)
    login(client, "board1", "pass1234")

    resp = client.get(f"/wiki/{page.slug}")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "device.conf" in body
    assert "Файлы" in body


def test_view_page_shows_attached_image_via_lightbox_not_body(db, client):
    page = _make_page(db, title="С фото")
    att = WikiAttachment(page_id=page.id, original_filename="photo.jpg", stored_filename="stored123.jpg", is_inline=False)
    db.add(att)
    db.commit()
    _make_board(db)
    login(client, "board1", "pass1234")

    resp = client.get(f"/wiki/{page.slug}")
    body = resp.get_data(as_text=True)
    assert 'class="js-lightbox"' in body
    assert f"/wiki/attachments/{att.id}/photo.jpg" in body


def test_edit_page_removes_attachment_via_checkbox(db, client):
    page = _make_page(db, title="Страница")
    att = WikiAttachment(page_id=page.id, original_filename="old.conf", stored_filename="stored123.conf", is_inline=False)
    db.add(att)
    db.commit()
    _make_board(db)
    login(client, "board1", "pass1234")

    resp = client.post(f"/wiki/{page.id}/edit", data={
        "title": page.title, "body": page.body, "remove_attachment": str(att.id),
    })
    assert resp.status_code == 302
    assert db.query(WikiAttachment).filter_by(id=att.id).first() is None


def test_editing_page_does_not_delete_unmentioned_gallery_attachment(db, client):
    """Регресс: _sync_inline_attachments раньше удаляла ЛЮБОЕ вложение, не
    упомянутое в markdown-тексте, — обычный (не inline) файл вроде
    конфигурации устройства никогда не упоминается в теле статьи и
    удалялся бы при первом же повторном сохранении страницы."""
    page = _make_page(db, title="Страница", body="Текст без ссылок на файлы")
    att = WikiAttachment(page_id=page.id, original_filename="keep.conf", stored_filename="stored123.conf", is_inline=False)
    db.add(att)
    db.commit()
    _make_board(db)
    login(client, "board1", "pass1234")

    resp = client.post(f"/wiki/{page.id}/edit", data={
        "title": page.title, "body": page.body,
    })
    assert resp.status_code == 302
    assert db.query(WikiAttachment).filter_by(id=att.id).first() is not None


def test_member_cannot_download_attachment_of_internal_page(db, client):
    page = _make_page(db, title="Внутренняя", is_internal=True)
    att = WikiAttachment(page_id=page.id, original_filename="secret.conf", stored_filename="stored123.conf", is_inline=False)
    db.add(att)
    db.commit()
    _make_member(db)
    login(client, "member1", "pass1234")

    resp = client.get(f"/wiki/attachments/{att.id}/secret.conf")
    assert resp.status_code == 403


def test_member_can_download_attachment_of_public_page(app, db, client):
    page = _make_page(db, title="Публичная", is_internal=False)
    att = WikiAttachment(page_id=page.id, original_filename="public.conf", stored_filename="stored123.conf", is_inline=False)
    db.add(att)
    db.commit()
    with open(f"{app.config['UPLOAD_FOLDER']}/stored123.conf", "wb") as fh:
        fh.write(b"config contents")
    _make_member(db)
    login(client, "member1", "pass1234")

    resp = client.get(f"/wiki/attachments/{att.id}/public.conf")
    assert resp.status_code == 200
    assert resp.data == b"config contents"


# ---------------------------------------------------------------------------
# Пароли ||…|| на внутренних страницах — только администратору (app/wiki_secrets.py)
# ---------------------------------------------------------------------------

SECRET_BODY = "Link1, 192.168.2.1\n\nLogin: root\nPassword: ||s3cr3t-pw||\n\nWi-Fi: ||wifi-key||"


def test_board_sees_page_but_not_passwords(db, client):
    page = _make_page(db, is_internal=True, title="Link1", body=SECRET_BODY)
    public = _make_page(db, title="Wi-Fi для всех", body="PASS: ||member-wifi||")
    _make_board(db)
    login(client, "board1", "pass1234")
    html = client.get(f"/wiki/{page.slug}").get_data(as_text=True)
    assert "192.168.2.1" in html and "Login: root" in html
    assert "s3cr3t-pw" not in html and "wifi-key" not in html and html.count("🔒") >= 2
    # на открытой странице скрытый текст — для всех
    assert "member-wifi" in client.get(f"/wiki/{public.slug}").get_data(as_text=True)


def test_admin_sees_passwords(db, client):
    page = _make_page(db, is_internal=True, title="Link1", body=SECRET_BODY)
    make_user(db, "wadmin", "pass1234", role=RoleEnum.BOARD, is_admin=True)
    db.commit()
    login(client, "wadmin", "pass1234")
    html = client.get(f"/wiki/{page.slug}").get_data(as_text=True)
    assert "s3cr3t-pw" in html and "wifi-key" in html
    assert "s3cr3t-pw" in client.get(f"/wiki/{page.id}/edit").get_data(as_text=True)


def test_board_edit_keeps_passwords_without_seeing_them(db, client):
    page = _make_page(db, is_internal=True, title="Link1", body=SECRET_BODY)
    _make_board(db)
    login(client, "board1", "pass1234")
    form = client.get(f"/wiki/{page.id}/edit").get_data(as_text=True)
    assert "s3cr3t-pw" not in form and "||🔒 скрыто 1||" in form and "||🔒 скрыто 2||" in form
    # правка текста: первый пароль оставили, второй удалили, добавили свой; галку «внутренняя» сняли
    new_body = "Link1, 192.168.2.1 (штанга)\n\nPassword: ||🔒 скрыто 1||\n\nНовый: ||mine||\n\nЧужая метка: ||🔒 скрыто 9||"
    client.post(f"/wiki/{page.id}/edit", data={"title": "Link1", "body": new_body, "parent_id": ""})
    db.expire_all()
    page = db.get(WikiPage, page.id)
    assert page.body == "Link1, 192.168.2.1 (штанга)\n\nPassword: ||s3cr3t-pw||\n\nНовый: ||mine||\n\nЧужая метка: "
    assert page.is_internal  # с паролями страница не становится открытой


def test_offline_snapshot_hides_passwords_for_board(db, client):
    _make_page(db, is_internal=True, title="Link1", body=SECRET_BODY)
    _make_board(db)
    login(client, "board1", "pass1234")
    raw = client.get("/offline/snapshot.json").get_data(as_text=True)
    assert "192.168.2.1" in raw and "s3cr3t-pw" not in raw


# ---------------------------------------------------------------------------
# История правок
# ---------------------------------------------------------------------------

def test_edit_keeps_previous_version_and_restore(db, client):
    from app.models import WikiPageRevision
    page = _make_page(db, is_internal=False, title="Сеть")
    page.body = "старый текст"
    db.commit()
    _make_board(db)
    login(client, "board1", "pass1234")

    client.post(f"/wiki/{page.id}/edit", data={"title": "Сеть", "body": "новый текст"})
    # сохранение без изменений версию не плодит
    client.post(f"/wiki/{page.id}/edit", data={"title": "Сеть", "body": "новый текст"})
    db.expire_all()
    revs = db.query(WikiPageRevision).filter_by(page_id=page.id).all()
    assert [r.body for r in revs] == ["старый текст"]

    html = client.get(f"/wiki/{page.id}/history/{revs[0].id}").get_data(as_text=True)
    assert "старый текст" in html and "wiki-diff-add" in html

    client.post(f"/wiki/{page.id}/history/{revs[0].id}/restore")
    db.expire_all()
    assert db.query(WikiPage).get(page.id).body == "старый текст"
    bodies = sorted(r.body for r in db.query(WikiPageRevision).filter_by(page_id=page.id))
    assert bodies == ["новый текст", "старый текст"]


def test_history_only_for_board(db, client):
    page = _make_page(db, is_internal=False, title="Открытая")
    db.commit()
    _make_member(db)
    login(client, "member1", "pass1234")
    assert client.get(f"/wiki/{page.id}/history").status_code in (302, 403)
    assert client.get("/wiki/deleted").status_code in (302, 403)


def test_history_hides_secrets_from_non_admin(db, client):
    from app.models import WikiPageRevision
    page = _make_page(db, is_internal=True, title="Камеры")
    page.body = "пароль ||qwerty123||"
    db.commit()
    _make_board(db)
    login(client, "board1", "pass1234")
    client.post(f"/wiki/{page.id}/edit", data={"title": "Камеры", "body": "пароль ||🔒 скрыто 1|| и ещё", "is_internal": "on"})
    db.expire_all()
    rev = db.query(WikiPageRevision).filter_by(page_id=page.id).one()
    assert rev.body == "пароль ||qwerty123||"
    html = client.get(f"/wiki/{page.id}/history/{rev.id}").get_data(as_text=True)
    assert "qwerty123" not in html


def test_restore_keeps_secret_version_internal(db, client):
    from app.models import WikiPageRevision
    page = _make_page(db, is_internal=False, title="Было внутренним")
    db.add(WikiPageRevision(page=page, title="Было внутренним", body="||секрет||", is_internal=True))
    db.commit()
    _make_board(db)
    login(client, "board1", "pass1234")
    rev = db.query(WikiPageRevision).filter_by(page_id=page.id).one()
    client.post(f"/wiki/{page.id}/history/{rev.id}/restore")
    db.expire_all()
    assert db.query(WikiPage).get(page.id).is_internal is True


def test_undelete_into_root_when_parent_deleted(db, client):
    section = _make_page(db, is_internal=False, title="Раздел")
    child = _make_page(db, is_internal=False, title="Подстраница", parent_id=section.id)
    db.commit()
    _make_board(db)
    login(client, "board1", "pass1234")
    client.post(f"/wiki/{child.id}/delete")
    client.post(f"/wiki/{section.id}/delete")  # подстраница удалена — раздел можно удалить
    db.expire_all()
    assert db.query(WikiPage).get(section.id).deleted_at is not None
    client.post(f"/wiki/{child.id}/undelete")
    db.expire_all()
    restored = db.query(WikiPage).get(child.id)
    assert restored.deleted_at is None and restored.parent_id is None
