"""
Проверки доступа к конкретным объектам (свой это гараж/счёт/карточка или
нет) — раньше были продублированы по отдельности в garages.py, persons.py,
finance.py и pd4.py (местами под разными именами: _is_board_role() /
_is_board() — одно и то же; _is_owner_or_board() была скопирована дважды
дословно; в pd4.py вдобавок висела неиспользуемая копия). Здесь — по одной
версии каждой проверки, импортируется во все модули маршрутов.

Ограничение доступа к роуту ЦЕЛИКОМ по минимальной роли (декоратор
@roles_required, ROLE_LEVEL) остаётся в auth.py — это про вход в сам роут;
здесь — про доступ к конкретному объекту уже внутри открытого роута.
"""
from flask import g

from .auth import ROLE_LEVEL, access_role
from .models import RoleEnum


def is_board() -> bool:
    """Правление, бухгалтер или председатель — роль не ниже BOARD (см. auth.ROLE_LEVEL)."""
    # Без входа (g.user is None — общедоступные страницы) — нет.
    return g.user is not None and ROLE_LEVEL[access_role(g.user)] >= ROLE_LEVEL[RoleEnum.BOARD]


def is_chairman() -> bool:
    """Только председатель (и старшие по гаражам, если так настроено, — auth.access_role) — самая узкая проверка, для действий вроде правки чужих
    ошибок (последнее показание счётчика) или назначения нового председателя."""
    return g.user is not None and access_role(g.user) == RoleEnum.CHAIRMAN


def can_manage_board_terms() -> bool:
    """Созывы правления и их состав ведёт председатель; админ сайта — тоже
    (дозаполнить состав, внесённый при запуске, когда председатель сам
    сайтом не пользуется)."""
    return is_chairman() or is_admin()


def is_privileged() -> bool:
    """
    Только председатель или бухгалтер. Рядовой член правления (BOARD) НЕ
    считается — в отличие от is_board(). Не выражается через ROLE_LEVEL
    (BOARD и ACCOUNTANT на одном уровне доступа) — отдельный, более узкий
    набор ролей, используется там, где обычному члену правления видеть
    что-то ещё не положено (например, строки «пеня» на некоторых экранах).
    """
    return g.user is not None and access_role(g.user) in (RoleEnum.CHAIRMAN, RoleEnum.ACCOUNTANT)


def is_admin() -> bool:
    """Администратор сайта (User.is_admin) — технические разделы, мастер
    настройки, опасные массовые операции. Не зависит от роли: председатель
    без этой отметки сюда не попадает."""
    user = g.get("user")
    return user is not None and bool(user.is_admin)


# Технические разделы администратора (каждый — свой пункт «Мои разделы в
# меню»: админ может убрать из своего меню то, что ведёт другой админ).
# Решения председателя (финансы, голосования, состав правления, реквизиты)
# сюда не входят.
ADMIN_SECTIONS = {
    "messengers": "СМС и мессенджеры (Telegram, MAX)",
    "mail_login": "Почта правления и вход через Яндекс/VK",
    "equipment": "Оборудование и сервер (видеонаблюдение, eWeLink, журналы сервера)",
    "accounts_bank": "Учётные записи и подключение банка (API, выписка, форматы реестров)",
}


def can(code: str) -> bool:
    """Доступ к техническому разделу — только администратору."""
    return code in ADMIN_SECTIONS and is_admin()


def hidden_sections(user) -> set[str]:
    if user is None or not user.hidden_sections:
        return set()
    return {code for code in user.hidden_sections.split(",") if code in ADMIN_SECTIONS}


def shows(code: str) -> bool:
    """Показывать ли пункты меню раздела: есть доступ и человек не убрал
    раздел из своего меню (передал его другому админу — в профиле «Мои
    разделы в меню»). Доступ к самим страницам — по can()."""
    return can(code) and code not in hidden_sections(g.get("user"))


def menu_sections() -> list[tuple[str, str, bool]]:
    """Для профиля: доступные человеку технические разделы — (код, название, показывается)."""
    user = g.get("user")
    hidden = hidden_sections(user)
    return [(code, label, code not in hidden) for code, label in ADMIN_SECTIONS.items() if can(code)]


# Раздел виден в меню, когда настроен; не настроен — только тому, кто может
# его настроить (can(code)), иначе пункт вёл бы на пустую страницу.
SECTION_GRANT = {"surveillance": "equipment", "electricity_monitor": "equipment", "mailbox": "mail_login"}


def section_ready(name: str) -> bool:
    """Настроен ли раздел (для меню). Считается раз за запрос (кеш — в
    environ самого запроса: g может пережить запрос, если контекст
    приложения открыт снаружи, как в тестах или скриптах)."""
    from flask import has_request_context, request

    cache = request.environ.setdefault("coop.sections_ready", {}) if has_request_context() else {}
    if name not in cache:
        from . import database
        from .models import DvrRecorder, MailboxSettings, PowerPhaseDevice

        session = database.db_session
        if name == "surveillance":
            cache[name] = session.query(DvrRecorder.id).first() is not None
        elif name == "electricity_monitor":
            cache[name] = session.query(PowerPhaseDevice.id).filter(PowerPhaseDevice.is_active.is_(True)).first() is not None
        elif name == "mailbox":
            settings = session.query(MailboxSettings).first()
            cache[name] = bool(settings and settings.incoming_host and settings.username and settings.password_encrypted)
        else:
            cache[name] = True
    return cache[name]


def section_visible(name: str) -> bool:
    from .features import FEATURES, enabled
    if name in FEATURES and not enabled(name):
        return False
    return section_ready(name) or (name in SECTION_GRANT and shows(SECTION_GRANT[name]))


def is_owner_or_board(garage) -> bool:
    """Правление/бухгалтер/председатель — любой гараж; рядовой член — свой
    (по владению) ИЛИ гараж, где он указан лицом для связи (GarageContact
    — «может не быть собственником», см. models.py, например супруга или
    доверенное лицо: тем же людям, которых собственник вписал как контакт,
    должно быть можно управлять фото/документами/показаниями наравне с
    собственником, а не только значиться в списке). Не даёт управлять самим
    списком контактов гаража (add/edit/remove_contact) — там форма выбора
    человека берёт весь реестр членов кооператива (all_persons), а он
    рядовому собственнику видеть не должен, поэтому это отдельно ограничено
    is_board() и в шаблоне, и в garages.py."""
    if is_board():
        return True
    if g.user.person_id is None:
        return False
    if g.user.person_id in {o.person_id for o in garage.ownerships}:
        return True
    return g.user.person_id in {c.person_id for c in garage.contacts}


def can_view_member_account(account) -> bool:
    """Правление/бухгалтер/председатель видят все лицевые счета; рядовой член — только свои."""
    if is_board():
        return True
    return g.user.person_id is not None and g.user.person_id == account.person_id


def sync_user_role(person) -> None:
    """
    Синхронизирует роль привязанной к человеку учётной записи (User.role) с
    его флагами управления (is_chairman/is_accountant/is_board_member).
    Без этого чекбоксы/членство в созыве были бы чисто информационными и не
    влияли бы на реальные права входа. Приоритет при нескольких флагах:
    председатель > бухгалтер > правление. Используется и при ручной правке
    флагов на карточке человека (persons.py), и при формировании состава
    созыва правления (governance.py) — единая точка синхронизации.
    """
    from . import database
    from .models import User

    user = database.db_session.query(User).filter_by(person_id=person.id).first()
    if user is None:
        return
    old_role = user.role
    if person.is_chairman:
        user.role = RoleEnum.CHAIRMAN
    elif person.is_accountant:
        user.role = RoleEnum.ACCOUNTANT
    elif person.is_board_member:
        user.role = RoleEnum.BOARD
    else:
        user.role = RoleEnum.MEMBER

    if user.role != old_role:
        from . import audit
        audit.record(
            "role.change", entity_type="user", entity_id=user.id,
            summary=f"Роль «{user.username}» ({person.short_name}) изменена: {old_role.value} → {user.role.value}",
        )
