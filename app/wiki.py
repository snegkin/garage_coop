"""Вики кооператива: справочные заметки (параметры видеонаблюдения,
структура сети, телефоны контрагентов и аварийных служб и т.п.) —
в отличие от News (хронологическая лента объявлений), это набор страниц,
организованных ДЕРЕВОМ разделов/подразделов (WikiPage.parent_id,
самоссылающийся FK, глубина не ограничена), которые правятся по мере
необходимости. Формат тела — тот же упрощённый markdown, что и у новостей
(см. app/news_format.py, переиспользуется как есть — модуль не завязан на
модель News).

Создают/редактируют/удаляют только правление (RoleEnum.BOARD), как и
документы — раздел ничем не отличается от обычной страницы, кроме
наличия детей (см. _build_visible_tree). Видимость страницы для ЧТЕНИЯ
настраивается персонально через WikiPage.is_internal — тем же принципом,
что и Document.is_internal (см. app/cooperative.documents): общедоступная страница
видна любому вошедшему члену, внутренняя — только правлению, включая
прямой переход по id (без 403 в списке недостаточно, см. download() в
cooperative.documents — тот же приём здесь).
"""
import datetime as dt
import difflib
import os
import re
from types import SimpleNamespace

from flask import (
    Blueprint, render_template, request, redirect, url_for, flash, abort,
    g, current_app, send_file, jsonify,
)

from . import audit
from . import database
from . import notifications
from . import wiki_secrets, wiki_vars
from .i18n import translate as _
from .auth import login_required, roles_required
from .permissions import is_admin, is_board
from .models import WikiPage, WikiAttachment, WikiPageRevision, RoleEnum
from .uploads import save_upload, WIKI_ATTACHMENT_ALLOWED_EXT
from .garages import ALLOWED_PHOTO_EXT
from .news_format import render_html
from .translit import transliterate

bp = Blueprint("wiki", __name__, url_prefix="/wiki")

# см. news.py: INLINE_ATTACHMENT_RE — тот же приём, свой префикс пути.
INLINE_ATTACHMENT_RE = re.compile(r"/wiki/attachments/(\d+)/")

_SLUG_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def _slugify(title: str) -> str:
    """Заголовок -> человекопонятный кусок URL: транслитерация в латиницу
    (см. translit.py), всё, что не буква/цифра — заменяется на дефис,
    крайние дефисы обрезаются. Пустой результат (например, заголовок был
    целиком из знаков препинания) заменяется на "page", чтобы slug не
    оказался пустой строкой."""
    translit = transliterate(title).lower()
    slug = _SLUG_NON_ALNUM_RE.sub("-", translit).strip("-")
    return slug or "page"


def _unique_slug(base_slug: str, exclude_id: int | None = None) -> str:
    """base_slug + при коллизии числовой суффикс -2, -3... — коллизия
    возможна и между разными заголовками, транслитерирующимися в одно и то
    же (например, «Ё»/«Е»), и при полном совпадении заголовков. exclude_id
    — сама страница при регенерации (сейчас не используется — см.
    докстринг WikiPage.slug о том, что slug после создания не меняется,
    параметр оставлен на случай будущей ручной регенерации)."""
    slug = base_slug
    suffix = 2
    while True:
        query = database.db_session.query(WikiPage.id).filter(WikiPage.slug == slug)
        if exclude_id is not None:
            query = query.filter(WikiPage.id != exclude_id)
        if query.first() is None:
            return slug
        slug = f"{base_slug}-{suffix}"
        suffix += 1


def _live_pages():
    """Страницы, которые показываются: без удалённых (WikiPage.deleted_at)."""
    return database.db_session.query(WikiPage).filter(WikiPage.deleted_at.is_(None)).all()


def _live_page_or_404(page_id: int) -> WikiPage:
    page = database.db_session.get(WikiPage, page_id)
    if page is None or page.deleted_at is not None:
        abort(404)
    return page


# ---------------------------------------------------------------------------
# Дерево страниц
# ---------------------------------------------------------------------------

def _build_visible_tree(all_pages, viewer_is_board):
    """Строит дерево для навигации из ПОЛНОГО списка страниц с учётом
    видимости: скрытые от текущего пользователя узлы (is_internal при
    просмотре не-правлением) исключаются, а их видимые потомки поднимаются
    к ближайшему видимому предку (или в корень) — чтобы в дереве не было
    «дыр» (видимая подстраница не пропадает только из-за того, что раздел
    над ней сделали внутренним). Каждый узел — dict {"page": WikiPage,
    "children": [...]}, отсортировано по алфавиту на каждом уровне."""
    by_id = {p.id: p for p in all_pages}

    def is_visible(p):
        return viewer_is_board or not p.is_internal

    def nearest_visible_ancestor_id(p):
        cur = by_id.get(p.parent_id)
        while cur is not None and not is_visible(cur):
            cur = by_id.get(cur.parent_id)
        return cur.id if cur is not None else None

    nodes = {p.id: {"page": p, "children": []} for p in all_pages if is_visible(p)}

    roots = []
    for p in all_pages:
        if p.id not in nodes:
            continue
        eff_parent_id = p.parent_id
        if eff_parent_id is not None and eff_parent_id not in nodes:
            eff_parent_id = nearest_visible_ancestor_id(p)
        if eff_parent_id is None:
            roots.append(nodes[p.id])
        else:
            nodes[eff_parent_id]["children"].append(nodes[p.id])

    def sort_rec(items):
        items.sort(key=lambda n: n["page"].title.lower())
        for it in items:
            sort_rec(it["children"])

    sort_rec(roots)
    return roots


def _ancestor_ids(page):
    """id всех предков страницы (для авто-раскрытия её ветки в дереве при
    просмотре и для хлебных крошек)."""
    ids = set()
    cur = page.parent
    while cur is not None:
        ids.add(cur.id)
        cur = cur.parent
    return ids


def _descendant_ids(page):
    """id страницы и всех её потомков (рекурсивно) — чтобы при выборе
    родителя в форме редактирования нельзя было выбрать саму страницу или
    её же потомка (иначе дерево зациклится)."""
    ids = {page.id}
    stack = list(page.live_children)
    while stack:
        node = stack.pop()
        ids.add(node.id)
        stack.extend(node.live_children)
    return ids


def _parent_options(all_pages, exclude_ids=frozenset()):
    """Список (page, depth) для выпадающего списка «Родительская
    страница» в форме — с отступом по глубине для читаемости, в том же
    порядке, что и дерево навигации."""
    tree = _build_visible_tree(all_pages, viewer_is_board=True)  # форма — только для правления, видно всё дерево целиком

    options = []

    def walk(nodes, depth):
        for node in nodes:
            if node["page"].id not in exclude_ids:
                options.append((node["page"], depth))
            walk(node["children"], depth + 1)

    walk(tree, 0)
    return options


# ---------------------------------------------------------------------------
# Inline-вложения (картинки в теле страницы)
# ---------------------------------------------------------------------------

def _sync_inline_attachments(page: WikiPage, body_text: str):
    """См. news.py: _sync_inline_attachments — тот же приём для страницы
    вики: забирает свои осиротевшие inline-вложения, на которые появилась
    ссылка в новом теле. В отличие от новостей, inline-картинку, ссылку на
    которую убрали из текста, НЕ удаляет: на неё ссылается прежняя версия
    в истории (WikiPageRevision), и после восстановления версии картинка
    должна показаться. В списке файлов под текстом inline не показываются.
    Файлы is_inline=False (обычные вложения, см. _save_attachments)
    не трогает вовсе — ими управляют чекбоксы remove_attachment, иначе
    любой не упомянутый в markdown файл удалялся бы при первом же
    повторном сохранении страницы."""
    referenced_ids = {int(m) for m in INLINE_ATTACHMENT_RE.findall(body_text)}

    if referenced_ids:
        orphans = database.db_session.query(WikiAttachment).filter(
            WikiAttachment.id.in_(referenced_ids),
            WikiAttachment.page_id.is_(None),
            WikiAttachment.author_id == g.user.id,
        ).all()
        for att in orphans:
            att.page = page


def _save_attachments(page: WikiPage):
    """Сохраняет все файлы из request.files['attachments'] (multiple) и
    привязывает их к странице как обычные (не inline) вложения — см.
    news.py: _save_attachments, тот же приём, но с расширенным списком
    расширений (WIKI_ATTACHMENT_ALLOWED_EXT) — типичный случай использования
    вики-вложений это конфигурация устройств (.conf/.cfg/.json и т.п.)."""
    for file_storage in request.files.getlist("attachments"):
        if not file_storage or not file_storage.filename:
            continue
        stored_name = save_upload(file_storage, current_app.config["UPLOAD_FOLDER"], allowed_ext=WIKI_ATTACHMENT_ALLOWED_EXT)
        if not stored_name:
            continue
        database.db_session.add(WikiAttachment(
            page=page,
            original_filename=file_storage.filename,
            stored_filename=stored_name,
            content_type=file_storage.content_type,
            is_inline=False,
            author_id=g.user.id,
        ))


@bp.route("/preview", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def preview():
    """AJAX-предпросмотр markdown из тулбара формы страницы вики — см.
    news.py: preview, тот же приём (тот же render_html, что и у новостей —
    вики использует тот же markdown-рендер). collapse_long_code=True — тем
    же приёмом, что и render_wiki_html в app/__init__.py, иначе предпросмотр
    длинного блока кода выглядел бы иначе, чем сохранённая страница."""
    return jsonify(html=render_html(wiki_vars.substitute(request.form.get("body", "")), collapse_long_code=True))


@bp.route("/attachments/upload", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def upload_inline_attachment():
    """AJAX-загрузка картинки «на лету» из тулбара формы страницы вики —
    см. news.py: upload_inline_attachment, тот же приём."""
    file_storage = request.files.get("image")
    if not file_storage or not file_storage.filename:
        return jsonify(error=_("Файл не выбран.")), 400
    stored_name = save_upload(file_storage, current_app.config["UPLOAD_FOLDER"], allowed_ext=ALLOWED_PHOTO_EXT)
    if not stored_name:
        return jsonify(error=_("Недопустимый формат файла. Разрешены: jpg, png, webp, gif.")), 400

    att = WikiAttachment(
        page_id=None,
        original_filename=file_storage.filename,
        stored_filename=stored_name,
        content_type=file_storage.content_type,
        is_inline=True,
        author_id=g.user.id,
    )
    database.db_session.add(att)
    database.db_session.commit()
    return jsonify(url=url_for("wiki.attachment", attachment_id=att.id, original_filename=att.original_filename))


@bp.route("/attachments/<int:attachment_id>/<path:original_filename>")
@login_required
def attachment(attachment_id, original_filename):
    """Отдаёт картинку, вставленную в тело страницы вики. В отличие от
    новостей (полностью публичная лента) вики видна только вошедшим
    пользователям — и видимость картинки наследует видимость страницы:
    если страница is_internal, файл доступен только правлению, даже по
    прямой ссылке (та же логика, что и у самой страницы, см. view()).
    Для «осиротевшего» (page is None, статья/правка ещё не сохранены)
    вложения по умолчанию считаем его внутренним — доступ только
    правлению, т.к. отдать «неизвестно что» анонимно/рядовому члену не
    должны."""
    att = database.db_session.get(WikiAttachment, attachment_id)
    if att is None:
        abort(404)
    if att.page is None or att.page.is_internal or att.page.deleted_at is not None:
        if not is_board():
            abort(403)
    upload_folder = current_app.config["UPLOAD_FOLDER"]
    return send_file(
        os.path.join(upload_folder, att.stored_filename),
        as_attachment=True,
        download_name=att.original_filename,
    )


# ---------------------------------------------------------------------------
# CRUD страниц
# ---------------------------------------------------------------------------

@bp.route("/")
@login_required
def list_pages():
    all_pages = _live_pages()
    tree = _build_visible_tree(all_pages, viewer_is_board=is_board())
    return render_template("wiki/list.html", tree=tree)


def _lf(text: str) -> str:
    """Браузер отправляет textarea с CRLF (так по стандарту HTML), в базе
    храним LF — как пишут скрипты и импорт, чтобы тексты сравнивались."""
    return text.replace("\r\n", "\n")


@bp.route("/new", methods=["GET", "POST"])
@roles_required(RoleEnum.BOARD)
def create():
    if request.method == "POST":
        f = request.form
        parent_id = int(f["parent_id"]) if f.get("parent_id") else None
        page = WikiPage(
            title=f["title"],
            slug=_unique_slug(_slugify(f["title"])),
            parent_id=parent_id,
            body=_lf(f["body"]),
            is_internal=bool(f.get("is_internal")),
            author_id=g.user.id,
        )
        database.db_session.add(page)
        _sync_inline_attachments(page, page.body)
        _save_attachments(page)
        database.db_session.flush()
        audit.record("wiki.create", f"Добавлена страница вики «{page.title}»", entity_type="wiki", entity_id=page.id)
        if not page.is_internal:
            notifications.after_commit(
                notifications.notify_subscribers, "documents", f"Новая страница вики: {page.title}",
                url_for("wiki.view", slug=page.slug, _external=True), g.user.id, "documents",
            )
        database.db_session.commit()
        flash(_("Страница вики добавлена."), "success")
        return redirect(url_for("wiki.view", slug=page.slug))

    all_pages = _live_pages()
    preselected_parent_id = request.args.get("parent_id", type=int)
    return render_template("wiki/form.html", page=None, parent_options=_parent_options(all_pages),
                            preselected_parent_id=preselected_parent_id)


@bp.route("/<int:page_id>/edit", methods=["GET", "POST"])
@roles_required(RoleEnum.BOARD)
def edit(page_id):
    page = _live_page_or_404(page_id)

    if request.method == "POST":
        f = request.form
        parent_id = int(f["parent_id"]) if f.get("parent_id") else None
        if parent_id is not None and parent_id in _descendant_ids(page):
            flash(_("Нельзя сделать родителем саму страницу или её же подраздел."), "danger")
            all_pages = _live_pages()
            return render_template("wiki/form.html", page=page, body_text=_form_body(page),
                                    parent_options=_parent_options(all_pages, exclude_ids=_descendant_ids(page)),
                                    preselected_parent_id=None)

        body = _lf(f["body"])
        is_internal = bool(f.get("is_internal"))
        if wiki_secrets.hidden_for(page.is_internal, is_admin()):
            # в форме были метки вместо паролей — возвращаем прежние пароли
            body = wiki_secrets.restore_secrets(body, page.body)
            if not is_internal and wiki_secrets.has_secrets(body):
                is_internal = True
                flash(_("На странице есть пароли — она осталась только для правления. "
                        "Открыть её всем может администратор сайта."), "warning")
        if (f["title"], body, is_internal) != (page.title, page.body, page.is_internal):
            _save_revision(page)
        page.title = f["title"]
        page.parent_id = parent_id
        page.body = body
        page.is_internal = is_internal
        page.updated_at = dt.datetime.utcnow()
        page.updated_by_id = g.user.id

        remove_ids = {int(x) for x in request.form.getlist("remove_attachment")}
        if remove_ids:
            for att in list(page.attachments):
                if att.id in remove_ids:
                    database.db_session.delete(att)

        _sync_inline_attachments(page, body)
        _save_attachments(page)
        audit.record("wiki.edit", f"Изменена страница вики «{page.title}»", entity_type="wiki", entity_id=page.id)
        database.db_session.commit()
        flash(_("Страница вики обновлена."), "success")
        return redirect(url_for("wiki.view", slug=page.slug))

    all_pages = _live_pages()
    return render_template("wiki/form.html", page=page, body_text=_form_body(page),
                            parent_options=_parent_options(all_pages, exclude_ids=_descendant_ids(page)),
                            preselected_parent_id=None)


def _form_body(page: WikiPage) -> str:
    """Текст для формы правки: пароли внутренней страницы — метками, если правит не администратор."""
    if wiki_secrets.hidden_for(page.is_internal, is_admin()):
        return wiki_secrets.mask_for_edit(page.body)
    return page.body or ""


@bp.route("/<int:page_id>/delete", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def delete(page_id):
    """Мягкое удаление: страница с вложениями и историей остаётся в базе,
    её можно вернуть со страницы «Удалённые страницы» (deleted_pages)."""
    page = _live_page_or_404(page_id)
    if page.live_children:
        flash(_("Нельзя удалить раздел, в котором есть подразделы/страницы — сначала удалите или перенесите их."), "danger")
        return redirect(url_for("wiki.view", slug=page.slug))
    page.deleted_at = dt.datetime.utcnow()
    page.deleted_by_id = g.user.id
    audit.record("wiki.delete", f"Удалена страница вики «{page.title}»", entity_type="wiki", entity_id=page.id)
    database.db_session.commit()
    flash(_("Страница удалена. Вернуть её можно в разделе «Удалённые страницы»."), "success")
    return redirect(url_for("wiki.list_pages"))


# ---------------------------------------------------------------------------
# История и удалённые страницы
# ---------------------------------------------------------------------------

def _save_revision(page: WikiPage):
    """Текущее состояние страницы — в историю, перед тем как его заменить."""
    database.db_session.add(WikiPageRevision(
        page=page,
        title=page.title,
        body=page.body or "",
        is_internal=bool(page.is_internal),
        edited_at=page.updated_at or page.created_at,
        edited_by_id=page.updated_by_id if page.updated_at else page.author_id,
        created_by_id=g.user.id,
    ))


def _revision_view(page: WikiPage, rev: WikiPageRevision):
    """Для render_wiki_html: пароли прячем, если страница внутренняя сейчас
    или была внутренней в этой версии."""
    return SimpleNamespace(is_internal=bool(page.is_internal or rev.is_internal))


def _diff_rows(old: str, new: str, hide_secrets: bool) -> list[tuple[str, str]]:
    """Построчные отличия [(тип, строка)]: «-» — убрано, «+» — добавлено,
    «@» — разделитель участков. Пароли — без значений."""
    if hide_secrets:
        old, new = wiki_secrets.mask_plain(old), wiki_secrets.mask_plain(new)
    rows = []
    for line in difflib.unified_diff((old or "").splitlines(), (new or "").splitlines(), lineterm="", n=2):
        if line.startswith(("---", "+++")):
            continue
        if line.startswith("@@"):
            rows.append(("@", ""))
        else:
            rows.append((line[:1] or " ", line[1:]))
    return rows


@bp.route("/<int:page_id>/history")
@roles_required(RoleEnum.BOARD)
def history(page_id):
    page = database.db_session.get(WikiPage, page_id)
    if page is None:
        abort(404)
    return render_template("wiki/history.html", page=page, revisions=page.revisions)


@bp.route("/<int:page_id>/history/<int:revision_id>")
@roles_required(RoleEnum.BOARD)
def revision(page_id, revision_id):
    page = database.db_session.get(WikiPage, page_id)
    rev = database.db_session.get(WikiPageRevision, revision_id)
    if page is None or rev is None or rev.page_id != page.id:
        abort(404)
    shown = _revision_view(page, rev)
    diff = _diff_rows(rev.body, page.body, wiki_secrets.hidden_for(shown.is_internal, is_admin()))
    return render_template("wiki/revision.html", page=page, rev=rev, shown=shown, diff=diff)


@bp.route("/<int:page_id>/history/<int:revision_id>/restore", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def restore_revision(page_id, revision_id):
    page = _live_page_or_404(page_id)
    rev = database.db_session.get(WikiPageRevision, revision_id)
    if rev is None or rev.page_id != page.id:
        abort(404)
    _save_revision(page)
    page.title = rev.title
    page.body = rev.body
    if rev.is_internal and not page.is_internal and wiki_secrets.has_secrets(rev.body):
        # пароли прежней внутренней версии не должны открыться всем
        page.is_internal = True
        flash(_("В этой версии есть пароли — страница стала только для правления."), "warning")
    page.updated_at = dt.datetime.utcnow()
    page.updated_by_id = g.user.id
    audit.record("wiki.restore", f"Восстановлена прежняя версия страницы вики «{page.title}»",
                 entity_type="wiki", entity_id=page.id)
    database.db_session.commit()
    flash(_("Прежняя версия восстановлена. Текст до восстановления остался в истории."), "success")
    return redirect(url_for("wiki.view", slug=page.slug))


@bp.route("/deleted")
@roles_required(RoleEnum.BOARD)
def deleted_pages():
    pages = (database.db_session.query(WikiPage).filter(WikiPage.deleted_at.isnot(None))
             .order_by(WikiPage.deleted_at.desc()).all())
    return render_template("wiki/deleted.html", pages=pages)


@bp.route("/<int:page_id>/undelete", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def undelete(page_id):
    page = database.db_session.get(WikiPage, page_id)
    if page is None or page.deleted_at is None:
        abort(404)
    page.deleted_at = None
    page.deleted_by_id = None
    if page.parent is not None and page.parent.deleted_at is not None:
        page.parent_id = None
        flash(_("Раздел, в котором была страница, тоже удалён — страница восстановлена в корень вики."), "warning")
    audit.record("wiki.undelete", f"Восстановлена удалённая страница вики «{page.title}»",
                 entity_type="wiki", entity_id=page.id)
    database.db_session.commit()
    flash(_("Страница восстановлена."), "success")
    return redirect(url_for("wiki.view", slug=page.slug))


@bp.route("/<int:page_id>")
@login_required
def view_by_id(page_id):
    """Совместимость со старыми ссылками вида /wiki/<id> — до появления
    человекопонятного URL (см. WikiPage.slug) это и был единственный адрес
    страницы; редирект на канонический /wiki/<slug>, чтобы уже
    разошедшиеся где-то (закладки, письма) ссылки не переставали
    работать. Видимость (is_internal) проверяется здесь же, ДО редиректа
    — иначе сам факт существования и slug (а в slug — транслитерированный
    заголовок) внутренней страницы утекал бы рядовому члену через
    Location, даже если итоговое содержимое ему всё равно недоступно
    (см. докстринг модуля про IDOR по id — тот же принцип, что и раньше)."""
    page = _live_page_or_404(page_id)
    if page.is_internal and not is_board():
        abort(403)
    return redirect(url_for("wiki.view", slug=page.slug), code=301)


@bp.route("/<slug>")
@login_required
def view(slug):
    page = database.db_session.query(WikiPage).filter_by(slug=slug).first()
    if page is None or page.deleted_at is not None:
        abort(404)
    if page.is_internal and not is_board():
        abort(403)

    all_pages = _live_pages()
    tree = _build_visible_tree(all_pages, viewer_is_board=is_board())
    path_ids = _ancestor_ids(page) | {page.id}

    breadcrumbs = []
    cur = page.parent
    while cur is not None:
        breadcrumbs.append(cur)
        cur = cur.parent
    breadcrumbs.reverse()

    return render_template("wiki/view.html", page=page, tree=tree, path_ids=path_ids, breadcrumbs=breadcrumbs)
