"""
Личный кабинет: раздел, где любой залогиненный пользователь может посмотреть
свои данные и предложить изменения контактной информации. Изменения
применяются только после одобрения председателем — см. PersonDataRevision.
"""
from flask import Blueprint, render_template, request, redirect, url_for, flash, g, jsonify, abort
import json
import secrets
import datetime as dt

from werkzeug.security import check_password_hash, generate_password_hash

from . import database
from . import features
from . import audit
from . import notifications
from . import max_bot
from . import pay_to
from . import telegram_bot
from . import webpush
from . import person_revisions
from . import elections
from .auth import login_required
from .permissions import is_board
from .i18n import translate as _
from .phone_format import format_phone
from .models import (
    Person, Phone, GarageOwnership, GarageContact, MemberAccount, PersonDataRevision, PersonDataRevisionStatus,
    User, NotificationChannel, ElectionCandidacy, ElectionPosition,
)
from .accounting import balance as account_balance
from sqlalchemy.orm import joinedload

bp = Blueprint("cabinet", __name__, url_prefix="/cabinet")


def _current_person():
    if g.user.person_id is None:
        return None
    return database.db_session.get(Person, g.user.person_id)


@bp.route("/")
@login_required
def index():
    return redirect(url_for("cabinet.profile"))


@bp.route("/profile", methods=["GET", "POST"])
@login_required
def profile():
    person = _current_person()
    if person is None:
        flash(_("Ваша учётная запись пока не привязана к карточке члена кооператива. Обратитесь в правление."), "warning")
        return render_template("cabinet/profile.html", person=None)

    if request.method == "POST":
        f = request.form

        # Сохраняем текущие (одобренные) данные для сравнения
        current = person_revisions.snapshot(person)
        new_data = {
            "email": f.get("email") or None,
            "telegram": f.get("telegram") or None,
            "vk": f.get("vk") or None,
            "max_messenger": f.get("max") or None,
            "registration_address": f.get("registration_address") or None,
            "residence_address": f.get("residence_address") or None,
            "phones": sorted([format_phone(p) for p in f.get("phones", "").split(",") if p.strip()]),
            "birth_date": f.get("birth_date") or None,
            "passport_series": f.get("passport_series") or None,
            "passport_number": f.get("passport_number") or None,
            "passport_issue_date": f.get("passport_issue_date") or None,
            "membership_start_date": f.get("membership_start_date") or None,
        }
        # Если ничего не изменилось — предупреждаем
        if current == new_data:
            flash(_("Нет изменений для отправки."), "info")
            return redirect(url_for("cabinet.profile"))
        # Создаём ревизию — данные не применяются сразу
        revision = PersonDataRevision(
            person_id=person.id,
            submitted_by_user_id=g.user.id,
            fields_snapshot=json.dumps(new_data, ensure_ascii=False),
            previous_snapshot=json.dumps(current, ensure_ascii=False),
            status=PersonDataRevisionStatus.PENDING,
        )
        # Новый запрос уже включает всё из ожидающих (форма подставляет их
        # данные) — старые заменяются, одобрить их по ошибке будет нельзя.
        superseded = person_revisions.supersede_pending(person.id)
        database.db_session.add(revision)
        audit.record(
            "person.revision_submit", entity_type="person", entity_id=person.id,
            summary=f"Отправлены на рассмотрение изменённые данные: {person.full_name}"
                    + (f" (заменяет предыдущий запрос: {superseded})" if superseded else ""),
        )
        database.db_session.commit()
        flash(_("Изменения отправлены на рассмотрение председателю."), "success")
        return redirect(url_for("cabinet.profile"))

    # Для GET: определяем, есть ли pending-ревизии у этого человека
    pending_revision = (
        database.db_session.query(PersonDataRevision)
        .filter_by(person_id=person.id, status=PersonDataRevisionStatus.PENDING)
        .order_by(PersonDataRevision.submitted_at.desc())
        .first()
    )
    snap = None
    if pending_revision:
        try:
            snap = json.loads(pending_revision.fields_snapshot)
        except Exception:
            snap = None

    # Если есть pending — подставляем данные из ревизии в форму
    display_person = person
    if snap:
        def _parse_date(value):
            if not value:
                return None
            try:
                return dt.date.fromisoformat(value)
            except (ValueError, TypeError):
                return None

        display_person = type('Person', (), {
            'id': person.id,
            'full_name': person.full_name,
            'email': snap.get('email'),
            'telegram': snap.get('telegram'),
            'vk': snap.get('vk'),
            'max_messenger': snap.get('max_messenger'),
            'registration_address': snap.get('registration_address'),
            'residence_address': snap.get('residence_address'),
            'phones': [Phone(id=-1, number=n) for n in snap.get('phones', [])],
            'birth_date': _parse_date(snap.get('birth_date')),
            'passport_series': snap.get('passport_series'),
            'passport_number': snap.get('passport_number'),
            'passport_issue_date': _parse_date(snap.get('passport_issue_date')),
            'membership_start_date': _parse_date(snap.get('membership_start_date')),
            'membership_end_date': person.membership_end_date,
            'comment': person.comment,
            'telegram_chat_id': person.telegram_chat_id,
            'max_user_id': person.max_user_id,
        })()

    telegram_link_url = None
    if person.telegram_link_token:
        settings = telegram_bot.get_settings()
        if settings and settings.bot_username:
            telegram_link_url = f"https://t.me/{settings.bot_username}?start={person.telegram_link_token}"

    max_settings = max_bot.get_settings()
    max_link_url = max_bot.link_url(max_settings, person.max_link_token) if person.max_link_token else None

    return render_template(
        "cabinet/profile.html", person=display_person, pending_revision=pending_revision, pending_data=snap,
        telegram_link_url=telegram_link_url,
        max_available=max_bot.is_configured(max_settings) or bool(person.max_user_id),
        max_link_url=max_link_url,
        sbp_person=person if pay_to.payment_method() == pay_to.CASH_SBP and pay_to.may_receive(person) else None,
        webpush_public_key=webpush.get_or_create_settings().public_key,
        my_notification_groups=[
            notifications.BOARD_EVENT_GROUPS[code]["label"] for code in notifications.user_notification_groups(g.user)
        ],
    )


@bp.route("/profile/sbp", methods=["POST"])
@login_required
def sbp_settings():
    """Принимать взносы переводом по СБП — решает сам получатель (старший
    или председатель); пустой телефон — только наличными."""
    person = _current_person()
    if pay_to.payment_method() != pay_to.CASH_SBP or not pay_to.may_receive(person):
        abort(403)
    phone = format_phone((request.form.get("sbp_phone") or "").strip()) or None
    bank = " ".join((request.form.get("sbp_bank") or "").split())[:100] or None
    if phone and not bank:
        flash(_("Укажите банк — перевод по СБП отправляют на телефон и банк получателя."), "danger")
        return redirect(url_for("cabinet.profile"))
    if phone and len(phone) > 30:
        flash(_("Укажите один номер телефона."), "danger")
        return redirect(url_for("cabinet.profile"))
    person.sbp_phone, person.sbp_bank = (phone, bank) if phone else (None, None)
    audit.record(
        "person.sbp", entity_type="person", entity_id=person.id,
        summary=f"{person.full_name}: " + ("принимает взносы переводом по СБП" if phone else "не принимает переводы по СБП"),
    )
    database.db_session.commit()
    flash(_("Сохранено."), "success")
    return redirect(url_for("cabinet.profile"))


@bp.route("/profile/notifications", methods=["POST"])
@login_required
def notification_settings():
    """Подписка на уведомления о событиях сайта (app/notifications.py) —
    отдельная форма и отдельный роут от profile(): это личная настройка,
    сохраняется сразу, а не через PersonDataRevision, куда уходят
    контактные/паспортные данные и ждут одобрения председателя. Если
    держать это той же формой/кнопкой, что и «Отправить на рассмотрение»,
    выглядело бы так, будто и подписка на уведомления тоже ждёт одобрения
    — это не так.

    Способы доставки — независимые галочки (notify_via_*), ни одной —
    уведомления не приходят. Подписку ЭТОГО браузера на push оформляет (или
    снимает) JS профиля прямо перед отправкой формы, по галочке push (см.
    cabinet/profile.html) — к этому моменту подписка уже есть в базе."""
    f = request.form
    channels = {
        NotificationChannel.EMAIL: bool(f.get("notify_via_email")),
        NotificationChannel.TELEGRAM: bool(f.get("notify_via_telegram")),
        NotificationChannel.MAX: bool(f.get("notify_via_max")),
        NotificationChannel.WEBPUSH: bool(f.get("notify_via_webpush")),
    }
    notify_events = {
        "notify_charge": bool(f.get("notify_charge")),
        "notify_payment": bool(f.get("notify_payment")),
        "notify_news": bool(f.get("notify_news")),
        "notify_forum": bool(f.get("notify_forum")),
        "notify_vote": bool(f.get("notify_vote")),
        "notify_meeting": bool(f.get("notify_meeting")),
        "notify_my_requests": bool(f.get("notify_my_requests")),
        "notify_documents": bool(f.get("notify_documents")),
    }
    # Галочки чатов есть на странице, только пока чат включён, — у
    # отключённого прежний выбор не трогаем.
    if features.enabled("board_chat"):
        notify_events["notify_board_chat"] = bool(f.get("notify_board_chat")) and is_board()
    if features.enabled("member_chat"):
        notify_events["notify_member_chat"] = bool(f.get("notify_member_chat"))
    not_ready = [
        channel for channel, on in channels.items()
        if on and not notifications.channel_is_ready(g.user, channel)
    ]
    if NotificationChannel.EMAIL in not_ready:
        flash(_("Для уведомлений по email нужен адрес почты в контактных данных — укажите его выше и дождитесь одобрения председателем."), "danger")
    elif NotificationChannel.TELEGRAM in not_ready:
        flash(_("Для уведомлений в Telegram сначала привяжите Telegram кнопкой рядом с галочкой."), "danger")
    elif NotificationChannel.MAX in not_ready:
        flash(_("Для уведомлений в MAX сначала привяжите MAX кнопкой рядом с галочкой."), "danger")
    elif NotificationChannel.WEBPUSH in not_ready:
        flash(_("Не удалось включить push-уведомления в этом браузере — снимите галочку push или выберите другой способ."), "danger")
    else:
        g.user.notify_via_email = channels[NotificationChannel.EMAIL]
        g.user.notify_via_telegram = channels[NotificationChannel.TELEGRAM]
        g.user.notify_via_max = channels[NotificationChannel.MAX]
        g.user.notify_via_webpush = channels[NotificationChannel.WEBPUSH]
        for field, value in notify_events.items():
            setattr(g.user, field, value)
        database.db_session.commit()
        flash(_("Настройки уведомлений сохранены."), "success")
    return redirect(url_for("cabinet.profile"))


@bp.route("/profile/notifications/test", methods=["POST"])
@login_required
def test_notification():
    """Кнопка «Проверить уведомления» — реальная тестовая отправка по
    каждому отмеченному способу доставки (см. notifications.send_test_notification),
    результат — flash, а не молчаливый лог, как у обычной notify()."""
    from . import progress as progress_ui

    back = url_for("cabinet.profile")

    def task(progress):
        ok, message = notifications.send_test_notification(g.user, progress)
        return progress_ui.Result(ok, message, back)

    return progress_ui.respond(task)


@bp.route("/profile/telegram/link", methods=["POST"])
@login_required
def telegram_link_start():
    """Генерирует одноразовый токен привязки Telegram (см. app/telegram_bot.py
    докстринг — сама привязка завершается scripts/poll_messengers.py, когда
    бот получит /start с этим токеном)."""
    person = _current_person()
    if person is None:
        return redirect(url_for("cabinet.profile"))
    person.telegram_link_token = secrets.token_urlsafe(24)
    database.db_session.commit()
    return redirect(url_for("cabinet.profile"))


@bp.route("/profile/telegram/unlink", methods=["POST"])
@login_required
def telegram_unlink():
    person = _current_person()
    if person is None:
        return redirect(url_for("cabinet.profile"))
    person.telegram_chat_id = None
    person.telegram_link_token = None
    database.db_session.commit()
    flash(_("Telegram отвязан."), "success")
    return redirect(url_for("cabinet.profile"))


@bp.route("/profile/webpush/subscribe", methods=["POST"])
@login_required
def webpush_subscribe():
    """Принимает PushSubscription из браузера (см. JS в cabinet/profile.html)
    — JSON, а не обычная форма, отправляется через fetch() сразу после
    успешной pushManager.subscribe(), без перезагрузки страницы."""
    data = request.get_json(silent=True) or {}
    endpoint = data.get("endpoint")
    keys = data.get("keys") or {}
    if not endpoint or not keys.get("p256dh") or not keys.get("auth"):
        return jsonify(ok=False, error="bad_subscription"), 400
    webpush.subscribe(g.user.id, endpoint, keys["p256dh"], keys["auth"])
    return jsonify(ok=True)


@bp.route("/profile/webpush/unsubscribe", methods=["POST"])
@login_required
def webpush_unsubscribe():
    data = request.get_json(silent=True) or {}
    endpoint = data.get("endpoint")
    if endpoint:
        webpush.unsubscribe(g.user.id, endpoint)
    return jsonify(ok=True)


@bp.route("/change-password", methods=["POST"])
@login_required
def change_password():
    f = request.form
    current_password = f.get("current_password", "")
    new_password = f.get("new_password", "")
    confirm_password = f.get("confirm_password", "")

    if not check_password_hash(g.user.password_hash, current_password):
        flash(_("Текущий пароль указан неверно."), "danger")
        return redirect(url_for("cabinet.profile"))
    if len(new_password) < 4:
        flash(_("Новый пароль слишком короткий (минимум 4 символа)."), "danger")
        return redirect(url_for("cabinet.profile"))
    if new_password != confirm_password:
        flash(_("Новый пароль и подтверждение не совпадают."), "danger")
        return redirect(url_for("cabinet.profile"))

    g.user.password_hash = generate_password_hash(new_password)
    audit.record(
        "account.password_change", entity_type="user", entity_id=g.user.id,
        summary=f"Пользователь «{g.user.username}» сменил свой пароль",
    )
    database.db_session.commit()
    flash(_("Пароль изменён."), "success")
    return redirect(url_for("cabinet.profile"))


@bp.route("/garages")
@login_required
def garages():
    person = _current_person()
    ownerships = []
    contact_garages = []
    member_accounts_by_garage = {}
    electricity_by_garage = {}
    if person is not None:
        ownerships = (
            database.db_session.query(GarageOwnership)
            .filter_by(person_id=person.id)
            .all()
        )
        owned_garage_ids = {o.garage_id for o in ownerships}

        # Гаражи, где человек указан лицом для связи (GarageContact — может
        # не быть собственником, напр. супруга/доверенное лицо), но своих
        # гаражей у него при этом может и не быть вовсе — то же право
        # смотреть/вести гараж, что и у собственника (см.
        # permissions.is_owner_or_board), просто карточка помечена, чей
        # это гараж, а не выдаётся за собственный.
        contacts = (
            database.db_session.query(GarageContact)
            .filter_by(person_id=person.id)
            .all()
        )
        seen_contact_garage_ids = set()
        for c in contacts:
            if c.garage_id in owned_garage_ids or c.garage_id in seen_contact_garage_ids:
                continue
            seen_contact_garage_ids.add(c.garage_id)
            contact_garages.append(c.garage)

        accounts = (
            database.db_session.query(MemberAccount)
            .filter_by(person_id=person.id)
            .options(joinedload(MemberAccount.charges))
            .all()
        )
        personal_accounts = []
        for acc in accounts:
            if acc.fee_type.is_penalty and not acc.charges:
                continue
            # garage_id=None — счета вида взноса с FeeType.per_garage=False
            # (платное SMS для восстановления пароля, госпошлина, см. её
            # докстринг) — ни к одному из гаражей ниже не относятся, эта
            # страница сгруппирована по гаражам, поэтому для них отдельный
            # список вместо группировки (см. cabinet/garages.html).
            if acc.garage_id is None:
                personal_accounts.append(acc)
            else:
                member_accounts_by_garage.setdefault(acc.garage_id, []).append(acc)
        for garage in [o.garage for o in ownerships] + contact_garages:
            if garage.account is not None:
                electricity_by_garage[garage.id] = (garage.account, account_balance(garage))
    return render_template(
        "cabinet/garages.html", person=person, ownerships=ownerships, contact_garages=contact_garages,
        member_accounts_by_garage=member_accounts_by_garage,
        electricity_by_garage=electricity_by_garage,
        personal_accounts=[(acc, account_balance(acc)) for acc in personal_accounts] if person is not None else [],
    )


@bp.route("/candidacy")
@login_required
def candidacy():
    """Самовыдвижение в правление/ревизионную комиссию/председатели — см.
    app/elections.py (право — гараж на территории кооператива)."""
    person = _current_person()
    mine = {}
    if person is not None:
        for c in database.db_session.query(ElectionCandidacy).filter_by(person_id=person.id).all():
            mine[c.position] = c
    return render_template(
        "cabinet/candidacy.html", person=person, eligible=elections.is_eligible(person),
        positions=elections.POSITIONS, position_labels=elections.POSITION_LABELS, mine=mine,
        blocked={p for p in elections.POSITIONS if not mine.get(p) and any(q in mine for q in elections.conflicting_positions(p))},
    )


def _candidacy_position():
    try:
        return ElectionPosition(request.form.get("position", ""))
    except ValueError:
        return None


@bp.route("/candidacy", methods=["POST"])
@login_required
def candidacy_submit():
    person = _current_person()
    position = _candidacy_position()
    if not elections.is_eligible(person) or position is None:
        flash(_("Выдвигаться могут только собственники гаражей на территории кооператива."), "danger")
        return redirect(url_for("cabinet.candidacy"))
    statement = (request.form.get("statement") or "").strip() or None
    conflict = (
        database.db_session.query(ElectionCandidacy)
        .filter(ElectionCandidacy.person_id == person.id,
                ElectionCandidacy.position.in_(elections.conflicting_positions(position)))
        .first()
    )
    if conflict is not None:
        flash(_("Ревизионная комиссия проверяет работу правления, совмещать нельзя — сначала снимите кандидатуру «{position}».",
                position=_(elections.POSITION_LABELS[conflict.position])), "danger")
        return redirect(url_for("cabinet.candidacy"))
    existing = database.db_session.query(ElectionCandidacy).filter_by(person_id=person.id, position=position).first()
    if existing is not None:
        existing.statement = statement
        flash(_("Текст заявки обновлён."), "success")
    else:
        database.db_session.add(ElectionCandidacy(person_id=person.id, position=position, statement=statement))
        audit.record(
            "candidacy.nominate", entity_type="person", entity_id=person.id,
            summary=f"{person.full_name} выдвинул(а) свою кандидатуру {elections.POSITION_AUDIT[position]}",
        )
        flash(_("Ваша кандидатура выдвинута. Правление увидит её при подготовке выборов."), "success")
    database.db_session.commit()
    return redirect(url_for("cabinet.candidacy"))


@bp.route("/candidacy/withdraw", methods=["POST"])
@login_required
def candidacy_withdraw():
    person = _current_person()
    position = _candidacy_position()
    existing = None
    if person is not None and position is not None:
        existing = database.db_session.query(ElectionCandidacy).filter_by(person_id=person.id, position=position).first()
    if existing is not None:
        database.db_session.delete(existing)
        audit.record(
            "candidacy.withdraw", entity_type="person", entity_id=person.id,
            summary=f"{person.full_name} снял(а) свою кандидатуру {elections.POSITION_AUDIT[position]}",
        )
        database.db_session.commit()
        flash(_("Кандидатура снята."), "success")
    return redirect(url_for("cabinet.candidacy"))


@bp.route("/profile/max/link", methods=["POST"])
@login_required
def max_link_start():
    """Одноразовый токен привязки MAX (см. app/max_bot.py докстринг — привязка
    завершается scripts/poll_messengers.py, когда бот получит bot_started с
    этим токеном). Шестнадцатеричный: какие символы MAX пропускает в
    ?start=, не документировано, а длина — до 128."""
    person = _current_person()
    if person is None:
        return redirect(url_for("cabinet.profile"))
    person.max_link_token = secrets.token_hex(16)
    database.db_session.commit()
    if max_bot.link_url(max_bot.get_settings(), person.max_link_token) is None:
        # Имя бота сайт узнаёт при «Проверить подключение» — без него ссылки
        # нет, и кнопка молча оставалась бы прежней.
        flash(_("Ссылку для привязки MAX пока не составить: сайт не знает имя бота. Председателю — "
                "«Настройки MAX» → «Проверить подключение», потом нажмите «Привязать MAX» ещё раз."), "warning")
    return redirect(url_for("cabinet.profile"))


@bp.route("/profile/menu-sections", methods=["POST"])
@login_required
def save_menu_sections():
    """Какие доступные технические разделы показывать в своём меню
    (permissions.shows): председатель убирает переданные ответственному."""
    from .permissions import ADMIN_SECTIONS, can, hidden_sections

    available = [code for code in ADMIN_SECTIONS if can(code)]
    hidden = {code for code in hidden_sections(g.user) if code not in available}  # недоступные не трогаем
    hidden |= {code for code in available if request.form.get(f"show_{code}") != "1"}
    g.user.hidden_sections = ",".join(sorted(hidden)) or None
    database.db_session.commit()
    flash(_("Меню обновлено."), "success")
    return redirect(url_for("cabinet.profile"))


@bp.route("/profile/max/unlink", methods=["POST"])
@login_required
def max_unlink():
    person = _current_person()
    if person is None:
        return redirect(url_for("cabinet.profile"))
    person.max_user_id = None
    person.max_link_token = None
    g.user.notify_via_max = False
    database.db_session.commit()
    flash(_("MAX отвязан."), "success")
    return redirect(url_for("cabinet.profile"))
