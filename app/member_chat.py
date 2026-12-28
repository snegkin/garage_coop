"""
Общий чат членов кооператива — тот же плавающий виджет, что и чат правления
(app/board_chat.py, base.html: initChatWidget), но для всех вошедших на сайт.
Включается в «Разделах сайта» (app/features.py: member_chat), по умолчанию
выключен.

Отдельные таблицы (MemberChatMessage/MemberChatReaction), а не признак в
BoardChatMessage: забытый где-нибудь фильтр показал бы членам переписку
правления. Групп в мессенджерах и списка участников у этого чата нет.

Автор правит и удаляет своё; правление — удаляет любое и закрепляет (как
модерация форума). Удаление чужого пишется в журнал.

Опрос новых сообщений (GET /messages) одновременно и есть «прочтение»
(User.member_chat_read_at), как в чате правления.
"""
import datetime as dt

from flask import Blueprint, abort, current_app, g, jsonify, request, send_from_directory, url_for

from . import audit
from . import chat_markup
from . import database
from .auth import login_required, roles_required
from .board_chat import (
    DELETED_WINDOW, MESSAGES_PAGE_SIZE, REACTIONS, REPLY_EXCERPT, clean_quote, plain_text, save_image,
)
from .models import MemberChatMessage, MemberChatReaction, RoleEnum, User
from .permissions import is_board

bp = Blueprint("member_chat", __name__, url_prefix="/member-chat")


def unread_count(user: User) -> int:
    since = user.member_chat_read_at or dt.datetime.min
    return database.db_session.query(MemberChatMessage).filter(
        MemberChatMessage.created_at > since,
        MemberChatMessage.deleted_at.is_(None),
        MemberChatMessage.author_id != user.id,
    ).count()


def _can_delete(message: MemberChatMessage) -> bool:
    return message.author_id == g.user.id or is_board()


def _reactions_by_message(message_ids) -> dict[int, list[dict]]:
    """{message_id: [{emoji, count, mine, users}]} — одним запросом на пачку."""
    message_ids = list(message_ids)
    if not message_ids:
        return {}
    rows = (
        database.db_session.query(MemberChatReaction)
        .filter(MemberChatReaction.message_id.in_(message_ids))
        .order_by(MemberChatReaction.id)
    )
    result: dict[int, dict[str, dict]] = {}
    for row in rows:
        item = result.setdefault(row.message_id, {}).setdefault(
            row.emoji, {"emoji": row.emoji, "count": 0, "mine": False, "users": []})
        item["count"] += 1
        item["users"].append(row.user.username)
        if row.user_id == g.user.id:
            item["mine"] = True
    return {message_id: list(items.values()) for message_id, items in result.items()}


def _serialize_reply(message: MemberChatMessage | None, quote: str | None) -> dict | None:
    if message is None:
        return None
    if message.deleted_at is not None:
        return {"id": message.id, "deleted": True}
    body = quote or plain_text(message)
    if len(body) > REPLY_EXCERPT:
        body = body[:REPLY_EXCERPT] + "…"
    return {"id": message.id, "author_name": message.author.username, "body": body, "quote": bool(quote)}


def _serialize(message: MemberChatMessage, reactions: dict[int, list[dict]] | None = None) -> dict:
    if reactions is None:
        reactions = _reactions_by_message([message.id])
    is_mine = message.author_id == g.user.id
    return {
        "id": message.id,
        "author_name": message.author.username,  # логин, как на форуме
        "body": message.body,
        "body_html": chat_markup.to_html(message.body),
        "image_url": url_for("member_chat.image", message_id=message.id) if message.image_filename else None,
        "body_plain": plain_text(message),
        "created_at": message.created_at.isoformat() + "Z",
        "is_mine": is_mine,
        "can_delete": _can_delete(message),
        "can_edit": is_mine,
        "edited": message.edited_at is not None,
        "pinned": message.pinned_at is not None,
        "reply_to": _serialize_reply(message.reply_to, message.reply_quote),
        "reactions": reactions.get(message.id, []),
    }


def _pinned() -> MemberChatMessage | None:
    return (
        database.db_session.query(MemberChatMessage)
        .filter(MemberChatMessage.pinned_at.isnot(None), MemberChatMessage.deleted_at.is_(None))
        .order_by(MemberChatMessage.pinned_at.desc())
        .first()
    )


def _get_message(message_id: int) -> MemberChatMessage:
    message = database.db_session.get(MemberChatMessage, message_id)
    if message is None or message.deleted_at is not None:
        abort(404)
    return message


@bp.route("/messages")
@login_required
def list_messages():
    """Ответ — как у board_chat.list_messages: новые, недавно удалённые и
    изменённые сообщения, текущее закреплённое."""
    after_id = request.args.get("after_id", type=int)
    now = dt.datetime.utcnow()
    query = database.db_session.query(MemberChatMessage).filter(MemberChatMessage.deleted_at.is_(None))
    changed = []
    if after_id is not None:
        messages = query.filter(MemberChatMessage.id > after_id).order_by(MemberChatMessage.id).all()
        changed = query.filter(
            MemberChatMessage.id <= after_id,
            MemberChatMessage.changed_at > now - DELETED_WINDOW,
        ).order_by(MemberChatMessage.id).all()
    else:
        messages = query.order_by(MemberChatMessage.id.desc()).limit(MESSAGES_PAGE_SIZE).all()
        messages.reverse()
    deleted_ids = [
        row.id for row in database.db_session.query(MemberChatMessage.id)
        .filter(MemberChatMessage.deleted_at > now - DELETED_WINDOW)
    ]
    pinned = _pinned()
    reactions = _reactions_by_message({m.id for m in messages} | {m.id for m in changed})

    g.user.member_chat_read_at = now
    database.db_session.commit()
    return jsonify(
        messages=[_serialize(m, reactions) for m in messages],
        deleted_ids=deleted_ids,
        pinned=_serialize(pinned, reactions) if pinned else None,
        changed=[_serialize(m, reactions) for m in changed],
    )


@bp.route("/messages", methods=["POST"])
@login_required
def send_message():
    body = request.form.get("body", "").strip()
    image_filename, error = save_image()
    if error:
        return jsonify(error=error), 400
    if not body and not image_filename:
        return jsonify(error="empty"), 400
    reply_to = None
    reply_to_id = request.form.get("reply_to_id", type=int)
    if reply_to_id:
        reply_to = database.db_session.get(MemberChatMessage, reply_to_id)
        if reply_to is None or reply_to.deleted_at is not None:
            reply_to = None  # успели удалить — отправляем обычным сообщением
    message = MemberChatMessage(author=g.user, body=body, image_filename=image_filename, reply_to=reply_to,
                                reply_quote=clean_quote(request.form.get("reply_quote"), reply_to))
    database.db_session.add(message)
    g.user.member_chat_read_at = dt.datetime.utcnow()
    database.db_session.commit()
    return jsonify(message=_serialize(message))


@bp.route("/messages/<int:message_id>/image")
@login_required
def image(message_id):
    message = _get_message(message_id)
    if not message.image_filename:
        abort(404)
    return send_from_directory(current_app.config["UPLOAD_FOLDER"], message.image_filename)


@bp.route("/messages/<int:message_id>/edit", methods=["POST"])
@login_required
def edit_message(message_id):
    message = _get_message(message_id)
    if message.author_id != g.user.id:
        abort(403)
    body = request.form.get("body", "").strip()
    if not body and not message.image_filename:
        return jsonify(error="empty"), 400
    if body != message.body:
        message.body = body
        message.edited_at = message.changed_at = dt.datetime.utcnow()
        database.db_session.commit()
    return jsonify(message=_serialize(message))


@bp.route("/messages/<int:message_id>/delete", methods=["POST"])
@login_required
def delete_message(message_id):
    message = _get_message(message_id)
    if not _can_delete(message):
        abort(403)
    message.deleted_at = dt.datetime.utcnow()
    message.deleted_by_id = g.user.id
    message.pinned_at = None
    if message.author_id != g.user.id:
        audit.record(
            "member_chat.delete",
            f"Удалено сообщение общего чата #{message.id} (автор: {message.author.username})",
            entity_type="member_chat_message", entity_id=message.id,
        )
    database.db_session.commit()
    return jsonify(ok=True)


@bp.route("/messages/<int:message_id>/pin", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def pin_message(message_id):
    """Закреплено одно сообщение: прежнее открепляется."""
    message = _get_message(message_id)
    previous = _pinned()
    if previous is None or previous.id != message.id:
        if previous is not None:
            previous.pinned_at = None
        message.pinned_at = dt.datetime.utcnow()
        message.pinned_by_id = g.user.id
        database.db_session.commit()
    return jsonify(ok=True, pinned=_serialize(message))


@bp.route("/messages/<int:message_id>/unpin", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def unpin_message(message_id):
    _get_message(message_id).pinned_at = None
    database.db_session.commit()
    return jsonify(ok=True)


@bp.route("/messages/<int:message_id>/react", methods=["POST"])
@login_required
def react_message(message_id):
    """Ставит реакцию или снимает свою такую же (переключатель)."""
    message = _get_message(message_id)
    emoji = request.form.get("emoji", "")
    if emoji not in REACTIONS:
        return jsonify(error="emoji"), 400
    existing = database.db_session.query(MemberChatReaction).filter_by(
        message_id=message.id, user_id=g.user.id, emoji=emoji).first()
    if existing is not None:
        database.db_session.delete(existing)
    else:
        database.db_session.add(MemberChatReaction(message_id=message.id, user_id=g.user.id, emoji=emoji))
    message.changed_at = dt.datetime.utcnow()
    database.db_session.commit()
    return jsonify(ok=True, reactions=_reactions_by_message([message.id]).get(message.id, []))
