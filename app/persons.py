import json
import re
import datetime as dt
from decimal import Decimal

from flask import Blueprint, render_template, request, redirect, url_for, flash, abort, g
from sqlalchemy.exc import IntegrityError
from werkzeug.security import generate_password_hash

from . import database
from . import audit
from . import notifications
from . import person_revisions
from .i18n import translate as _
from .auth import access_role, admin_required, has_supervisor_access, login_required, roles_required, is_safe_next_url, login_taken, grant_required
from .login_generation import generate_password, generate_unique_login
from .person_names import same_name_persons
from .offline_transfer import rotate_transfer_key
from .permissions import is_admin, is_board, is_chairman, is_privileged, sync_user_role
from .models import garage_number_key, garage_sort_key
from .models import (
    Person, Phone, User, RoleEnum, MemberAccount, PersonDataRevision, PersonDataRevisionStatus,
    GarageOwnership, GarageContact, PersonalAccount, Cooperative, Charge, FeeType, KeyRate, CourtSection,
    WebPushSubscription, Garage,
)
from sqlalchemy.orm import joinedload
from .accounting import balance
from . import penalty

bp = Blueprint("persons", __name__, url_prefix="/persons")


@bp.route("/")
@roles_required(RoleEnum.BOARD)
def list_persons():
    q = request.args.get("q", "").strip()
    show_pending_only = request.args.get("pending") == "1"
    show_archived = request.args.get("archived") == "1"

    # Архивные (умер/продал гараж и т.п. — см. archive_person) скрыты из
    # общего реестра по умолчанию, но не удалены — доступны по прямой
    # ссылке на карточку/выписку и отдельной вкладкой здесь же.
    persons = (
        database.db_session.query(Person)
        .filter(Person.is_archived.is_(show_archived))
        .order_by(Person.full_name)
        .all()
    )

    # Находим всех, у кого есть pending-ревизии
    all_revisions = (
        database.db_session.query(PersonDataRevision)
        .filter_by(status=PersonDataRevisionStatus.PENDING)
        .order_by(PersonDataRevision.submitted_at.desc())
        .all()
    )
    pending_by_person: dict[int, PersonDataRevision] = {}
    for rev in all_revisions:
        if rev.person_id not in pending_by_person:
            pending_by_person[rev.person_id] = rev

    accounts_by_person = {}
    for account in database.db_session.query(MemberAccount).all():
        accounts_by_person.setdefault(account.person_id, []).append(account)
    # Баланс человека — его лицевые счета (взносы, налог, пеня) плюс
    # электроэнергия по гаражам, которыми он сейчас владеет; расшифровка
    # по видам — подсказкой при наведении.
    from .accounting import account_balances, garage_balances
    sums = account_balances(a.id for accs in accounts_by_person.values() for a in accs)
    garages_by_person = {}
    for ownership in database.db_session.query(GarageOwnership).all():
        garages_by_person.setdefault(ownership.person_id, []).append(ownership.garage_id)
    power = garage_balances({gid for gids in garages_by_person.values() for gid in gids})

    def person_balance(person_id, garage_ids=None):
        own = [a for a in accounts_by_person.get(person_id, [])
               if garage_ids is None or a.garage_id is None or a.garage_id in garage_ids]
        owned = [gid for gid in garages_by_person.get(person_id, []) if garage_ids is None or gid in garage_ids]
        if not own and not owned:
            return None, []
        by_kind = {}
        electricity = sum((power[gid] for gid in owned), Decimal("0"))
        if electricity:
            by_kind[_("Электроэнергия")] = electricity
        for a in own:
            by_kind[a.fee_type.name] = by_kind.get(a.fee_type.name, Decimal("0")) + sums[a.id]
        return sum(by_kind.values(), Decimal("0")), [(k, v) for k, v in by_kind.items() if v]

    balances, balance_parts = {}, {}
    for person in persons:
        balances[person.id], balance_parts[person.id] = person_balance(person.id)

    # Если фильтр — только pending (не применяется вместе с «архивные» —
    # архивный человек pending-ревизий не подаёт)
    if show_pending_only:
        persons = [p for p in persons if p.id in pending_by_person]

    archived_count = database.db_session.query(Person).filter(Person.is_archived.is_(True)).count()
    active_count = database.db_session.query(Person).filter(Person.is_archived.is_(False)).count()

    # Охват (app/supervisors.py): старшему — люди при его гаражах, можно
    # только старших; во вкладках «Ожидают» и «Архив» — все.
    scopes, scope, only = [], "all", None
    if not show_archived and not show_pending_only:
        from .supervisors import SCOPES, persons_of_garages, resolve_scope, supervised_garage_ids, supervisor_person_ids
        active_ids = {p.id for p in persons}
        by_scope = {"mine": persons_of_garages(supervised_garage_ids(g.user.person_id)) & active_ids,
                    "seniors": supervisor_person_ids() & active_ids}
        scopes = [(code, SCOPES[code], len(ids)) for code, ids in by_scope.items() if ids] \
            + [("all", SCOPES["all"], active_count)]
        scope = resolve_scope("persons", [code for code, _l, _c in scopes])
        if scope != "all":
            only = by_scope[scope]
            persons = [p for p in persons if p.id in only]
        if scope == "mine":
            # Баланс — только по своим гаражам (и счетам без гаража): у
            # человека бывают гаражи и в рядах других старших.
            own_ids = supervised_garage_ids(g.user.person_id)
            for p in persons:
                balances[p.id], balance_parts[p.id] = person_balance(p.id, own_ids)
    stats, person_groups = _person_stats(len(only) if only is not None else active_count, only)

    return render_template(
        "persons/list.html",
        persons=persons,
        balances=balances, balance_parts=balance_parts,
        # Поиск в списке и по номеру лицевого счёта (из выписки/квитанции).
        account_numbers={pid: " ".join(a.account_number for a in accs) for pid, accs in accounts_by_person.items()},
        notify_channels=_notify_channels_by_person(persons),
        pending_by_person=pending_by_person,
        show_pending_only=show_pending_only,
        show_archived=show_archived,
        archived_count=archived_count,
        active_count=active_count,
        stats=stats,
        person_groups=person_groups,
        # Фильтр плашками — только во вкладке «Все» (плашки считают людей
        # не из архива); в архиве/«ожидают» плашки ведут туда.
        group=request.args.get("group", "") if not show_archived and not show_pending_only else "",
        q=q, scopes=scopes, scope=scope,
    )


def _person_stats(total: int, only: set[int] | None = None) -> tuple[dict, dict[int, list[str]]]:
    """Сводка над реестром — по людям не из архива. Человек попадает во все
    группы, к которым относится (собственник одного гаража может быть лицом
    для связи по другому), поэтому группы в сумме не обязаны давать total.
    «Для связи» — лица для связи, не арендующие гараж; арендаторы —
    отдельно (GarageContact.is_tenant).
    -> (числа по группам, {person_id: группы человека} — для фильтра
    плашками: "owner", "contact", "tenant")."""
    active = database.db_session.query(Person.id).filter(Person.is_archived.is_(False))
    if only is not None:
        active = active.filter(Person.id.in_(only))
    owners = {pid for (pid,) in database.db_session.query(GarageOwnership.person_id).filter(
        GarageOwnership.person_id.in_(active)).distinct()}
    contacts, tenants = set(), set()
    for person_id, is_tenant in database.db_session.query(GarageContact.person_id, GarageContact.is_tenant).filter(
            GarageContact.person_id.in_(active)):
        (tenants if is_tenant else contacts).add(person_id)
    groups: dict[int, list[str]] = {}
    for name, ids in (("owner", owners), ("contact", contacts), ("tenant", tenants)):
        for person_id in ids:
            groups.setdefault(person_id, []).append(name)
    stats = {"total": total, "owners": len(owners), "contacts": len(contacts), "tenants": len(tenants)}
    return stats, groups


def _notify_channels_by_person(persons) -> dict[int, list[dict] | None]:
    """Колонка «Уведомления» реестра: отмеченные в профиле способы доставки
    (User.notify_via_*) и работает ли каждый — та же проверка, что у
    notifications.channel_is_ready, но двумя запросами на весь список, а не
    по запросу на строку. None — у человека нет учётной записи для входа."""
    users = {
        u.person_id: u for u in database.db_session.query(User).filter(
            User.person_id.in_([p.id for p in persons])
        )
    }
    push_user_ids = {uid for (uid,) in database.db_session.query(WebPushSubscription.user_id).distinct()}
    result = {}
    for person in persons:
        user = users.get(person.id)
        if user is None:
            result[person.id] = None
            continue
        channels = []
        if user.notify_via_email:
            channels.append({"code": "email", "ready": bool(person.email)})
        if user.notify_via_telegram:
            channels.append({"code": "telegram", "ready": bool(person.telegram_chat_id)})
        if user.notify_via_max:
            channels.append({"code": "max", "ready": bool(person.max_user_id)})
        if user.notify_via_webpush:
            channels.append({"code": "webpush", "ready": user.id in push_user_ids})
        result[person.id] = channels
    return result


def _save_from_form(person, f):
    person.full_name = f["full_name"]
    person.registration_address = f.get("registration_address") or None
    person.residence_address = f.get("residence_address") or None
    person.email = f.get("email") or None
    person.telegram = f.get("telegram") or None
    person.vk = f.get("vk") or None
    person.max_messenger = f.get("max") or None
    birth_date = f.get("birth_date")
    person.birth_date = dt.date.fromisoformat(birth_date) if birth_date else None
    person.passport_series = f.get("passport_series") or None
    person.passport_number = f.get("passport_number") or None
    issue_date = f.get("passport_issue_date")
    person.passport_issue_date = dt.date.fromisoformat(issue_date) if issue_date else None
    membership_start = f.get("membership_start_date")
    person.membership_start_date = dt.date.fromisoformat(membership_start) if membership_start else None
    membership_end = f.get("membership_end_date")
    person.membership_end_date = dt.date.fromisoformat(membership_end) if membership_end else None
    person.comment = f.get("comment") or None


def _draft_from_form(f) -> Person:
    """Несохранённый Person с введёнными в форму данными — чтобы показать
    форму заново, ничего не потеряв. В сессию не добавляется."""
    draft = Person(full_name="")
    try:
        _save_from_form(draft, f)
    except ValueError:  # кривая дата — остальное всё равно вернём
        draft.full_name = f.get("full_name", "")
    draft.phones = [Phone(number=p.strip()) for p in f.get("phones", "").split(",") if p.strip()]
    return draft


@bp.route("/new", methods=["GET", "POST"])
@roles_required(RoleEnum.BOARD)
def create():
    if request.method == "POST":
        form_name = " ".join(request.form.get("full_name", "").split())

        # Такой человек уже есть (без учёта регистра и «ё»/«е»)? В тетрадях
        # люди часто записаны одной фамилией, так что это может быть и
        # другой человек: предупреждаем, показываем найденных, и заводим,
        # только если подтвердили «Это другой человек». Введённое не теряется.
        same = same_name_persons(form_name)
        if same and not request.form.get("allow_duplicate"):
            same_garages: dict[int, list[str]] = {}
            rows = (
                database.db_session.query(GarageOwnership.person_id, Garage.number)
                .join(Garage, Garage.id == GarageOwnership.garage_id)
                .filter(GarageOwnership.person_id.in_([p.id for p in same]))
            )
            for person_id, number in rows:
                same_garages.setdefault(person_id, []).append(number)
            for numbers in same_garages.values():
                numbers.sort(key=garage_number_key)
            return render_template(
                "persons/form.html", person=None, draft=_draft_from_form(request.form),
                same_name=same, same_garages=same_garages, next_url=request.form.get("next") or "",
            )

        person = Person(full_name="")
        _save_from_form(person, request.form)
        person.full_name = form_name
        database.db_session.add(person)

        try:
            database.db_session.flush()

            phones = [p.strip() for p in request.form.get("phones", "").split(",") if p.strip()]
            for number in phones:
                database.db_session.add(Phone(person_id=person.id, number=number))

            audit.record(
                "person.create", entity_type="person", entity_id=person.id,
                summary=f"Добавлен человек: {person.full_name}",
            )
            database.db_session.commit()
            flash(_("Человек «{name}» добавлен.", name=person.full_name), "success")

        except IntegrityError:
            # 2. Перехватываем ошибку, если кто-то успел создать запись в эту же миллисекунду
            database.db_session.rollback()
            flash("Произошла ошибка при сохранении (возможно, такой человек уже существует).", "danger")
            return render_template("persons/form.html", person=None)

        next_url = request.form.get("next")
        if is_safe_next_url(next_url):
            sep = "&" if "?" in next_url else "?"
            return redirect(f"{next_url}{sep}new_person_id={person.id}")
        return redirect(url_for("persons.detail", person_id=person.id))

    return render_template("persons/form.html", person=None)


# Поля, которые член кооператива может предложить изменить через ЛК (см.
# cabinet.profile) — те же ключи, что и в fields_snapshot ревизии. Порядок
# и подписи — как в форме редактирования персональных данных, чтобы
# сравнение в detail.html выглядело как та же форма, но с подсветкой того,
# что изменилось.
_REVISION_FIELDS = [
    ("email", "Email"),
    ("telegram", "Telegram"),
    ("vk", "VK"),
    ("max_messenger", "MAX"),
    ("registration_address", "Адрес регистрации"),
    ("residence_address", "Адрес проживания"),
    ("phones", "Телефоны"),
    ("birth_date", "Дата рождения"),
    ("passport_series", "Серия паспорта"),
    ("passport_number", "Номер паспорта"),
    ("passport_issue_date", "Дата выдачи"),
    ("membership_start_date", "Член кооператива с"),
]


def _revision_diff_rows(revision, person):
    """Построчное сравнение snapshot-а ревизии с данными person ДО неё —
    чтобы председатель видел не сырой JSON, а понятную таблицу «было/стало»
    с подсветкой изменившихся полей. «Было» берём из revision.previous_snapshot
    (снимок карточки на момент отправки, см. cabinet.profile) — НЕ из текущих
    данных person: после одобрения карточка уже содержит те же значения, что
    и fields_snapshot, поэтому сравнение с live-данными для уже одобренной
    ревизии показало бы «было == стало». Фолбэк на текущие данные person —
    только для ревизий, созданных до появления previous_snapshot."""
    try:
        snap = json.loads(revision.fields_snapshot)
    except Exception:
        snap = {}

    if revision.previous_snapshot:
        try:
            current = json.loads(revision.previous_snapshot)
        except Exception:
            current = {}
    else:
        current = {
            "email": person.email,
            "telegram": person.telegram,
            "vk": person.vk,
            "max_messenger": person.max_messenger,
            "registration_address": person.registration_address,
            "residence_address": person.residence_address,
            "phones": sorted(p.number for p in person.phones),
            "birth_date": person.birth_date.isoformat() if person.birth_date else None,
            "passport_series": person.passport_series,
            "passport_number": person.passport_number,
            "passport_issue_date": person.passport_issue_date.isoformat() if person.passport_issue_date else None,
            "membership_start_date": person.membership_start_date.isoformat() if person.membership_start_date else None,
        }

    def fmt(key, value):
        if key == "phones":
            return ", ".join(value) if value else "—"
        if key in ("birth_date", "passport_issue_date", "membership_start_date") and value:
            return dt.date.fromisoformat(value).strftime("%d.%m.%Y")
        return value or "—"

    rows = []
    for key, label in _REVISION_FIELDS:
        old_value = current.get(key)
        new_value = snap.get(key)
        rows.append({
            "label": label,
            "old": fmt(key, old_value),
            "new": fmt(key, new_value),
            "changed": old_value != new_value,
        })
    return rows


# Номер гаража, записанный в имени или комментарии человека: «Назарова
# (гараж 232)», «Макаров (гаражи 229, 230)», «Илья (141)», «гаражи 125, 126
# и 183». Так заводят людей по тетрадям, когда фамилии/имени мало, —
# карточка подсказывает привязать человека к этому гаражу.
_GARAGE_NUM = r"\d+[а-яёa-z]?"
_GARAGE_LIST = rf"{_GARAGE_NUM}(?:\s*(?:,|и)\s*{_GARAGE_NUM})*"
_GARAGE_WORD_RE = re.compile(rf"гараж\w*\s*(?:№\s*)?({_GARAGE_LIST})", re.IGNORECASE)
_GARAGE_PARENS_RE = re.compile(rf"\(\s*(?:№\s*)?({_GARAGE_LIST})\s*\)", re.IGNORECASE)


def mentioned_garage_numbers(*texts: str | None) -> list[str]:
    """Номера гаражей из текста — после слова «гараж(и)» или одни в скобках."""
    found: list[str] = []
    for text in texts:
        if not text:
            continue
        for rx in (_GARAGE_WORD_RE, _GARAGE_PARENS_RE):
            for m in rx.finditer(text):
                for num in re.findall(_GARAGE_NUM, m.group(1), re.IGNORECASE):
                    num = num.lower()
                    if num not in found:
                        found.append(num)
    return found


def garage_link_suggestions(person, linked_garage_ids: set[int]) -> list[dict]:
    """Гаражи, указанные у человека в имени/комментарии, к которым он ещё
    не привязан ни собственником, ни лицом для связи. Собственником
    предлагаем, только если у гаража собственников нет — иначе это была бы
    продажа или долевое владение, такое решают на странице гаража."""
    if person.is_archived:
        return []
    numbers = mentioned_garage_numbers(person.full_name, person.comment)
    if not numbers:
        return []
    garages = {
        g_.number.lower(): g_
        for g_ in database.db_session.query(Garage).filter(Garage.number.in_(
            numbers + [n.upper() for n in numbers]
        )).all()
    }
    result = []
    for num in numbers:
        garage = garages.get(num)
        if garage is None or garage.id in linked_garage_ids:
            continue
        owners = database.db_session.query(GarageOwnership).filter_by(garage_id=garage.id).all()
        result.append({"garage": garage, "owners": [o.person for o in owners]})
    return result


@bp.route("/<int:person_id>")
@login_required
def detail(person_id):
    person = database.db_session.get(Person, person_id)
    if person is None:
        flash(_("Человек не найден."), "danger")
        return redirect(url_for("persons.list_persons") if is_board() else url_for("cabinet.profile"))
    if not is_board() and g.user.person_id != person_id:
        abort(403)
    account = database.db_session.query(User).filter_by(person_id=person.id).first()
    # Счета с нулевым балансом (пеня без начислений, "telecom_disputes" и
    # т.п.) НЕ отфильтровываются здесь — этим занимается чекбокс
    # «Актуальные» на клиенте (data-zero-noncore, см. persons/detail.html
    # и models.CORE_FEE_TYPE_CODES), иначе для таких счетов чекбокс не
    # работал бы: строка не долетала бы до шаблона ни в каком состоянии
    # галки.
    member_accounts = (
        database.db_session.query(MemberAccount)
        .filter_by(person_id=person.id)
        .options(joinedload(MemberAccount.charges))
        .all()
    )
    # Кнопка «Пеня» (Удалить/Списать) над таблицей счетов — только если есть
    # что удалять/списывать: хотя бы один пенный счёт с непогашенным
    # остатком. См. finance.write_off_person_penalties/delete_person_penalties.
    has_unpaid_penalty = any(
        ma.fee_type.is_penalty and balance(ma) < 0 for ma in member_accounts
    )
    revision_rows = {}
    court_sections = []
    revertable_revision_id = None
    if is_chairman():
        revision_rows = {rev.id: _revision_diff_rows(rev, person) for rev in person.revisions}
        latest_approved = person_revisions.last_approved(person.id)
        revertable_revision_id = latest_approved.id if latest_approved else None
        court_sections = database.db_session.query(CourtSection).order_by(CourtSection.name).all()
    # Гаражи человека — блок ссылок «Гаражи» на карточке (собственник и
    # лицо для связи), обратная сторона ссылок на людей в карточке гаража.
    ownerships = sorted(
        database.db_session.query(GarageOwnership).filter_by(person_id=person.id).all(),
        key=lambda o: garage_sort_key(o.garage),
    )
    owned_ids = {o.garage_id for o in ownerships}
    # Счёт гаража за электричество (PersonalAccount) — общий у всех
    # собственников гаража, но показывается и в лицевых счетах каждого из
    # них, чтобы долг/переплату по электричеству было видно, не переходя
    # на карточку гаража.
    electricity_garages = [o.garage for o in ownerships if o.garage.account is not None]
    # Старшему — счета только по его гаражам, остальные под галочкой.
    from .supervisors import own_garage_filter
    own_garage_ids = own_garage_filter(
        person.id, {ma.garage_id for ma in member_accounts if ma.garage_id} | {x.id for x in electricity_garages})
    contact_links = sorted(
        (c for c in database.db_session.query(GarageContact).filter_by(person_id=person.id).all()
         if c.garage_id not in owned_ids),
        key=lambda c: garage_sort_key(c.garage),
    )
    garage_suggestions = (
        garage_link_suggestions(person, owned_ids | {c.garage_id for c in contact_links})
        if is_board() else []
    )
    # Зачёт встречных требований (app/offsets.py): кооператив должен
    # человеку и человек — кооперативу. Кнопка — когда есть и то, и другое.
    offset_creditors, offset_debts = [], []
    if is_privileged():
        from . import offsets
        offset_creditors = offsets.creditors(person)
        offset_debts = offsets.debts(person) if offset_creditors else []
    # Оплата долга одной суммой — когда долг не по одному счёту.
    debt_queue = []
    if is_privileged():
        from .debt_payment import debt_queue as build_queue
        debt_queue = build_queue(person)
        if len({part["key"] for part in debt_queue}) < 2:
            debt_queue = []
    # Локальный импорт: applications тянет legal_docs, а тот — persons.
    from .applications import visible_applications
    from .documents import visible_documents
    return render_template(
        "persons/detail.html", person=person, account=account, member_accounts=member_accounts,
        # «+ Счёт» — только виды взноса по гаражу: прочие (per_garage=False)
        # заводятся сами (accounting.ensure_personal_member_accounts).
        account_fee_types=(
            database.db_session.query(FeeType).filter(FeeType.per_garage.is_(True)).order_by(FeeType.name).all()
            if is_board() and ownerships else []
        ),
        has_unpaid_penalty=has_unpaid_penalty, ownerships=ownerships, contact_links=contact_links,
        offset_creditors=offset_creditors, offset_debts=offset_debts, debt_queue=debt_queue,
        electricity_garages=electricity_garages, own_garage_ids=own_garage_ids, garage_suggestions=garage_suggestions,
        revision_rows=revision_rows, revertable_revision_id=revertable_revision_id, court_sections=court_sections, today=dt.date.today(),
        applications=visible_applications(person_id=person.id),
        documents=visible_documents(person_id=person.id),
    )


def _statement_row(account_number: str, url: str, label: str, charges, payments) -> dict:
    """Одна сводная строка выписки — один лицевой счёт, весь его баланс за
    всё время (сумма начислений/сумма платежей), без построчной разбивки
    по годам/платежам — за деталями (кто когда платил, комментарии к
    отдельным начислениям) правление и сам владелец счёта переходят по
    ссылке на карточку счёта (url)."""
    charged = sum((c.amount for c in charges), Decimal("0"))
    paid = sum((p.amount for p in payments), Decimal("0"))
    years = [c.year for c in charges]
    return {
        "account_number": account_number, "url": url, "label": label,
        "charged": charged, "paid": paid, "balance": paid - charged,
        "year_from": min(years) if years else None, "year_to": max(years) if years else None,
    }


def build_statement(person, categories: set[str] | None = None) -> dict:
    """
    Сводная выписка по ВСЕМ лицевым счетам человека сразу — взносы/налог
    (MemberAccount) и, если он собственник гаража(ей), электричество
    (PersonalAccount, счёт общий на гараж, не персональный, но раз человек
    им пользуется — включаем и его тоже). Одна строка на счёт (см.
    _statement_row) — не постатейно по каждому начислению/платежу: для
    печатной выписки, которую видит и рядовой член, это оказалось
    избыточно подробно (годы, статусы оплаты каждого начисления по
    отдельности), а полная история всё равно есть на карточке конкретного
    счёта, куда ведёт ссылка по номеру.

    Счета вида взноса «пеня» — отдельным блоком (penalty_rows), не строкой
    в общем списке: их баланс расчётно другой природы (не долг за товар/
    услугу, а санкция за просрочку), поэтому итог считается явно в два
    слагаемых — «Баланс» (без пени) и «Пеня» — и складывается в
    penalty_rows/grand_total ниже.

    categories — если задано (см. legal_docs.debt_categories), в rows
    попадают только счета из этого набора: правление не судится и не
    рассылает претензии за электричество (должника просто отключают до
    погашения, см. app/power.py) — при формировании настоящего требования
    (уведомление о задолженности/иск, см. legal_docs.py) электричество по
    умолчанию исключается из суммы, хотя председатель может включить его
    вручную. penalty_rows фильтру не подчиняются: пеня считается только по
    MemberAccount независимо от вида взноса (у электричества своего вида
    пени в системе нет вовсе). persons.statement() (личная выписка члена
    кооператива) вызывает build_statement БЕЗ categories — видит вообще
    всё, это не легальное требование, а просто справочная информация.
    """
    member_accounts = (
        database.db_session.query(MemberAccount)
        .filter_by(person_id=person.id)
        .options(joinedload(MemberAccount.charges), joinedload(MemberAccount.payments))
        .all()
    )
    # Пени без единого начисления (нечего показывать) отфильтровываем
    # насовсем — в отличие от detail(), тут нет чекбокса «Актуальные»,
    # который мог бы раскрыть счёт обратно.
    member_accounts = [ma for ma in member_accounts if not ma.fee_type.is_penalty or ma.charges]
    member_accounts.sort(key=lambda ma: (garage_number_key(ma.garage.number if ma.garage else ""), ma.fee_type.name))

    owned_garage_ids = [
        o.garage_id for o in
        database.db_session.query(GarageOwnership).filter_by(person_id=person.id).order_by(GarageOwnership.id).all()
    ]
    personal_accounts = []
    if owned_garage_ids:
        personal_accounts = (
            database.db_session.query(PersonalAccount)
            .filter(PersonalAccount.garage_id.in_(owned_garage_ids))
            .options(joinedload(PersonalAccount.garage))
            .all()
        )
        personal_accounts.sort(key=lambda pa: garage_sort_key(pa.garage))

    rows, penalty_rows = [], []
    for ma in member_accounts:
        if not ma.fee_type.is_penalty and categories is not None and f"fee:{ma.fee_type_id}" not in categories:
            continue
        label = f"{ma.fee_type.name}, {_('гараж')} №{ma.garage.number}" if ma.garage else ma.fee_type.name
        row = _statement_row(
            ma.account_number, url_for("finance.member_account_detail", account_id=ma.id),
            label, ma.charges, ma.payments,
        )
        (penalty_rows if ma.fee_type.is_penalty else rows).append(row)
    if categories is None or "electricity" in categories:
        for pa in personal_accounts:
            rows.append(_statement_row(
                pa.account_number, url_for("garages.detail", garage_id=pa.garage_id),
                f"{_('Электричество')}, {_('гараж')} №{pa.garage.number}", pa.garage.charges, pa.garage.payments,
            ))

    all_rows = rows + penalty_rows
    years = [r["year_from"] for r in all_rows if r["year_from"]] + [r["year_to"] for r in all_rows if r["year_to"]]
    balance_excl_penalty = sum((r["balance"] for r in rows), Decimal("0"))
    penalty_total = sum((r["balance"] for r in penalty_rows), Decimal("0"))

    return {
        "rows": rows, "penalty_rows": penalty_rows,
        "balance_excl_penalty": balance_excl_penalty, "penalty_total": penalty_total,
        "grand_total": balance_excl_penalty + penalty_total,
        "year_from": min(years) if years else None, "year_to": max(years) if years else None,
    }


@bp.route("/<int:person_id>/statement")
@login_required
def statement(person_id):
    person = database.db_session.get(Person, person_id)
    if person is None:
        flash(_("Человек не найден."), "danger")
        return redirect(url_for("persons.list_persons") if is_board() else url_for("cabinet.profile"))
    if not is_board() and g.user.person_id != person_id:
        abort(403)

    summary = build_statement(person)

    return render_template(
        "persons/statement.html", person=person, **summary,
        today=dt.date.today(),
        # Для официальной шапки/подписей на печатной форме (см.
        # persons/statement.html: .print-letterhead/.print-signatures) —
        # никак не влияют на суммы, только на оформление печатного листа.
        coop=database.db_session.query(Cooperative).first(),
        chairman=database.db_session.query(Person).filter(Person.is_chairman.is_(True)).first(),
        accountant=database.db_session.query(Person).filter(Person.is_accountant.is_(True)).first(),
    )


@bp.route("/<int:person_id>/penalty-calculation")
@roles_required(RoleEnum.BOARD)
def penalty_calculation(person_id):
    """
    Официальный расчёт пени — отдельным приложением к выписке, для подачи
    в суд (истец — кооператив — обязан сам приложить такой расчёт к
    исковому заявлению, не может сослаться на факт начисления без него).
    День за днём, с раскладкой по периодам действия ставки ЦБ РФ и
    знаменателя (1/300 первые 30 дней просрочки, 1/150 далее) — см.
    penalty.compute_charge_penalty_breakdown. Считает заново от самого
    начала просрочки по сегодня, НЕ то же самое, что уже начисленная пеня
    (accrue_penalties, привязана к тому, что и когда формально проводила
    бухгалтерия — может отставать, если начисление давно не запускали).
    Только правление — расчёт готовится для суда, не для самого члена
    кооператива.
    """
    person = database.db_session.get(Person, person_id)
    if person is None:
        abort(404)

    coop = database.db_session.query(Cooperative).first()
    target_date = dt.date.today()

    key_rows = database.db_session.query(KeyRate).order_by(KeyRate.effective_date).all()
    key_dates = [r.effective_date for r in key_rows]
    key_rates = [r.rate_percent for r in key_rows]

    charges = (
        database.db_session.query(Charge)
        .join(MemberAccount, Charge.account_id == MemberAccount.id)
        .join(FeeType, MemberAccount.fee_type_id == FeeType.id)
        .filter(FeeType.is_penalty.is_(False), MemberAccount.person_id == person.id)
        .all()
    )

    amnesties = penalty.load_amnesty_periods(coop)
    entries = []
    grand_total = Decimal("0")
    for charge in charges:
        periods = penalty.compute_charge_penalty_breakdown(charge, coop, target_date, key_dates, key_rates, amnesties)
        if not periods:
            continue
        subtotal = sum((p["amount"] for p in periods), Decimal("0"))
        entries.append({"charge": charge, "account": charge.account, "periods": periods, "subtotal": subtotal})
        grand_total += subtotal
    entries.sort(key=lambda e: (e["account"].fee_type.name, e["charge"].year))

    return render_template(
        "persons/penalty_calculation.html", person=person, coop=coop,
        entries=entries, grand_total=grand_total, target_date=target_date,
        chairman=database.db_session.query(Person).filter(Person.is_chairman.is_(True)).first(),
    )


def archive_problem(person: Person) -> str | None:
    """Почему g.user не может отправить человека в архив (None — может)."""
    user = database.db_session.query(User).filter_by(person_id=person.id).first()
    if user is None:
        return None
    if user.id == g.user.id:
        return _("Себя в архив отправить нельзя.")
    if user.is_admin and not is_admin():
        return _("Учётную запись администратора меняет только администратор.")
    if _is_last_admin(user):
        return _("Это последний администратор — сначала назначьте другого.")
    if not (is_chairman() or is_admin()) and (person.is_chairman or person.is_accountant):
        return _("Председателя и бухгалтера в архив отправляет председатель.")
    return None


def archive(person: Person, reason: str | None, note: str = "") -> None:
    """Отправить в архив (см. archive_person); проверка прав — archive_problem.
    note — дописать в журнал (например «без сети»). Не коммитит."""
    from .garages import _remove_owner_and_redistribute  # локальный импорт: избегаем цикла persons<->garages

    user = database.db_session.query(User).filter_by(person_id=person.id).first()
    ownerships = database.db_session.query(GarageOwnership).filter_by(person_id=person.id).all()
    for ownership in ownerships:
        _remove_owner_and_redistribute(ownership.garage, ownership, reason, g.user.id)

    person.is_archived = True
    person.archived_at = dt.datetime.utcnow()
    person.archived_reason = reason
    person.archived_by_user_id = g.user.id
    access_note = ""
    if user is not None and user.is_active:
        user.is_active = False
        access_note = f", доступ учётной записи «{user.username}» отключён"
    audit.record(
        "person.archive", entity_type="person", entity_id=person.id,
        summary=f"Человек «{person.short_name}» отправлен в архив" + (f": {reason}" if reason else "") + access_note
                + (f" ({note})" if note else ""),
    )


@bp.route("/<int:person_id>/archive", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def archive_person(person_id):
    """
    Отправляет человека в архив — скрывается из общего реестра (см.
    list_persons), но карточка/выписка остаются доступны по прямой ссылке
    («мало ли какие вопросы»). Синхронизировано с выбытием из
    собственников: для каждого гаража, где человек СОвладелец, он
    автоматически убирается из собственников (см.
    garages._remove_owner_and_redistribute) той же причиной — доли
    оставшихся пересчитываются, остаток его лицевых счетов по этому
    гаражу остаётся за ним (нулевые счета — в архив); перенести остаток на
    оставшихся можно, удалив его из собственников вручную на карточке
    гаража с отметкой «перенести».
    Если он был ЕДИНСТВЕННЫМ собственником — гараж и его лицевые счета не
    трогаются вовсе (см. docstring _remove_owner_and_redistribute) —
    остаются как есть до появления нового собственника.
    Учётная запись человека (если есть) отключается — вход на сайт и уже
    открытые сессии перестают работать (auth.load_logged_in_user). Себя не
    отправить; председателя и бухгалтера — только председатель (или админ),
    админа — только админ.
    """
    person = database.db_session.get(Person, person_id)
    if person is None:
        abort(404)

    next_url = request.form.get("next")
    fallback_url = url_for("persons.detail", person_id=person.id)
    redirect_url = next_url if is_safe_next_url(next_url) else fallback_url

    if person.is_archived:
        flash(_("Этот человек уже в архиве."), "warning")
        return redirect(redirect_url)

    problem = archive_problem(person)
    if problem:
        flash(problem, "danger")
        return redirect(redirect_url)
    archive(person, (request.form.get("reason") or "").strip() or None)
    database.db_session.commit()
    flash(_("Человек отправлен в архив."), "success")
    return redirect(redirect_url)


@bp.route("/<int:person_id>/unarchive", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def unarchive_person(person_id):
    """
    Возврат из архива — только снимает пометку, НЕ восстанавливает
    доступ к сайту (отключённый при архивации — включается кнопкой на
    карточке) и собственников гаражей автоматически (решить, с какой долей и на каких
    условиях — дело председателя, автоматика тут гадать не должна;
    добавить обратно можно обычной формой «Добавить собственника» на
    странице гаража).
    """
    person = database.db_session.get(Person, person_id)
    if person is None:
        abort(404)
    person.is_archived = False
    person.archived_at = None
    person.archived_reason = None
    person.archived_by_user_id = None
    audit.record(
        "person.unarchive", entity_type="person", entity_id=person.id,
        summary=f"Человек «{person.short_name}» возвращён из архива",
    )
    database.db_session.commit()
    flash(_("Человек возвращён из архива."), "success")
    return redirect(url_for("persons.detail", person_id=person.id))


@bp.route("/<int:person_id>/edit", methods=["GET", "POST"])
@roles_required(RoleEnum.BOARD)
def edit(person_id):
    person = database.db_session.get(Person, person_id)
    if person is None:
        flash(_("Человек не найден."), "danger")
        return redirect(url_for("persons.list_persons"))

    if request.method == "POST":
        _save_from_form(person, request.form)

        # телефоны просто пересобираем заново из строки через запятую
        for phone in list(person.phones):
            database.db_session.delete(phone)
        phones = [p.strip() for p in request.form.get("phones", "").split(",") if p.strip()]
        for number in phones:
            database.db_session.add(Phone(person_id=person.id, number=number))

        audit.record(
            "person.edit", entity_type="person", entity_id=person.id,
            summary=f"Изменена карточка человека: {person.full_name}",
        )
        database.db_session.commit()
        flash(_("Изменения сохранены."), "success")
        return redirect(url_for("persons.detail", person_id=person.id))

    delete_info = _delete_info(person) if is_admin() else None
    return render_template("persons/form.html", person=person, delete_info=delete_info)


def _delete_info(person):
    """Что удалится вместе с человеком — для предупреждения в окне удаления."""
    from .models import Payment
    s = database.db_session
    account_ids = [a.id for a in s.query(MemberAccount.id).filter_by(person_id=person.id)]
    owned = (s.query(GarageOwnership).options(joinedload(GarageOwnership.garage))
             .filter_by(person_id=person.id).all())
    return {
        "owned": sorted((o.garage.number for o in owned), key=garage_number_key),
        "co_owned": sorted((o.garage.number for o in owned if o.share < 1), key=garage_number_key),
        "contacts": s.query(GarageContact).filter_by(person_id=person.id).count(),
        "accounts": len(account_ids),
        "charges": s.query(Charge).filter(Charge.account_id.in_(account_ids)).count() if account_ids else 0,
        "payments": s.query(Payment).filter(Payment.account_id.in_(account_ids)).count() if account_ids else 0,
        "user": s.query(User).filter_by(person_id=person.id).first(),
    }


@bp.route("/<int:person_id>/delete", methods=["POST"])
@admin_required
def delete_person(person_id):
    """
    Полное удаление человека из базы — только председатель и только с
    подтверждением (галочка в окне предупреждения). В отличие от архива
    удаляется всё, что на нём: телефоны, доли в гаражах (доли остальных
    совладельцев НЕ пересчитываются — поправить на карточке гаража), лица для
    связи, членство в правлении и ревизионной комиссии, бюллетени, правки
    данных и лицевые счета вместе с начислениями и оплатами (каскадом в БД).
    Учётная запись для входа не удаляется (на ней журнал действий), а
    отвязывается и блокируется. Себя удалить нельзя.
    """
    from sqlalchemy import delete as sql_delete
    from .models import BoardMember, GarageSupervisor, RevisionCommissionMember, VoteBallot, VoteBallotEvent
    s = database.db_session
    person = s.get(Person, person_id)
    if person is None:
        abort(404)
    if g.user.person_id == person.id:
        flash(_("Нельзя удалить самого себя."), "danger")
        return redirect(url_for("persons.edit", person_id=person.id))
    if request.form.get("confirm") != "1":
        flash(_("Подтвердите удаление галочкой."), "warning")
        return redirect(url_for("persons.edit", person_id=person.id))

    info = _delete_info(person)
    name = person.full_name
    user = info["user"]
    if user is not None:
        user.is_active = False
        user.person_id = None
        s.flush()
    for model in (VoteBallotEvent, VoteBallot, BoardMember, RevisionCommissionMember, GarageContact,
                  GarageOwnership, GarageSupervisor, PersonDataRevision, MemberAccount, Phone):
        s.execute(sql_delete(model).where(model.person_id == person.id))
    s.execute(sql_delete(Person).where(Person.id == person.id))
    parts = []
    if info["owned"]:
        parts.append("собственник гаражей " + ", ".join(info["owned"]))
    if info["accounts"]:
        parts.append(f"лицевых счетов {info['accounts']}, начислений {info['charges']}, оплат {info['payments']}")
    if user is not None:
        parts.append(f"учётная запись {user.username} заблокирована")
    audit.record(
        "person.delete", entity_type="person", entity_id=person_id,
        summary=f"Удалён человек «{name}»" + (f" ({'; '.join(parts)})" if parts else ""),
    )
    s.commit()
    s.expire_all()
    flash(_("Человек «{name}» удалён.", name=name), "success")
    return redirect(url_for("persons.list_persons"))


@bp.route("/<int:person_id>/account/create", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def create_account(person_id):
    person = database.db_session.get(Person, person_id)
    if person is None:
        abort(404)

    existing = database.db_session.query(User).filter_by(person_id=person.id).first()
    if existing:
        flash(_("У этого человека уже есть учётная запись."), "warning")
        return redirect(url_for("persons.detail", person_id=person.id))

    # Пустые поля — сгенерировать по тем же правилам, что и мастер настройки
    # (см. login_generation): логин из ФИО со сменой при занятости, пароль
    # случайный, при первом входе человек обязан его сменить.
    username = request.form.get("username", "").strip()
    password = request.form.get("password", "")
    login_generated = not username
    password_generated = not password
    if login_generated:
        username = generate_unique_login(
            person.full_name, (u for (u,) in database.db_session.query(User.username)),
        )
    elif login_taken(username):
        flash(_("Такой логин уже занят."), "danger")
        return redirect(url_for("persons.detail", person_id=person.id))
    if password_generated:
        password = generate_password()

    initial_role = RoleEnum.CHAIRMAN if person.is_chairman else (
        RoleEnum.ACCOUNTANT if person.is_accountant else (
            RoleEnum.BOARD if person.is_board_member else RoleEnum.MEMBER
        )
    )
    user = User(
        username=username,
        password_hash=generate_password_hash(password),
        role=initial_role,
        person_id=person.id,
        is_active=True,
        must_change_password=password_generated,
    )
    database.db_session.add(user)
    database.db_session.flush()
    audit.record(
        "account.create", entity_type="user", entity_id=user.id,
        summary=f"Создана учётная запись «{username}» для {person.full_name}, роль — {initial_role.value}",
    )
    database.db_session.commit()
    if login_generated or password_generated:
        # Пароль в открытом виде больше нигде не сохраняется — показать сейчас.
        flash(_("Учётная запись создана. Логин: {login}, пароль: {password}. Сообщите их человеку — пароль больше показан не будет.",
                login=username, password=password if password_generated else _("введённый вами")),
              "alert-success")  # плашкой: надо успеть прочитать
    else:
        flash(_("Учётная запись создана. Сообщите человеку логин и пароль."), "alert-success")  # плашкой: надо успеть прочитать
    return redirect(url_for("persons.detail", person_id=person.id))


def _account_forbidden(user: User | None, person: Person | None = None) -> str | None:
    """Что из учётных записей можно только администратору (правление
    сбрасывает пароли и отключает доступ рядовым): записи админа,
    председателя и бухгалтера и привязка к их карточкам — иначе можно войти
    под ними или получить их роль; свою учётную запись — тоже только админ."""
    if is_admin():
        return None
    if user is not None and user.is_admin:
        return _("Учётную запись администратора меняет только администратор.")
    privileged = (RoleEnum.CHAIRMAN, RoleEnum.ACCOUNTANT)
    if (user is not None and access_role(user) in privileged) or (
            person is not None and (person.is_chairman or person.is_accountant or has_supervisor_access(person.id))):
        return _("Учётные записи председателя и бухгалтера меняет только администратор.")
    if user is not None and user.id == g.user.id:
        return _("Свою учётную запись меняет администратор.")
    return None


@bp.route("/<int:person_id>/account/reset-password", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def reset_password(person_id):
    person = database.db_session.get(Person, person_id)
    if person is None:
        abort(404)
    user = database.db_session.query(User).filter_by(person_id=person.id).first()
    if user is None:
        abort(404)
    problem = _account_forbidden(user, person)
    if problem:
        flash(problem, "danger")
        return redirect(url_for("persons.detail", person_id=person.id))

    # Пустое поле — случайный пароль. Обычно его генерирует JS на карточке
    # (data-random-password в base.html), чтобы скопировать в буфер прямо в
    # обработчике клика, и присылает generated=1; без JS генерируем здесь.
    # Случайный пароль, как и в create_account, при входе нужно сменить.
    password = request.form.get("password", "")
    copied = request.form.get("generated") == "1" and bool(password)
    password_generated = copied or not password
    if not password:
        password = generate_password()
    user.password_hash = generate_password_hash(password)
    user.failed_login_count = 0  # сброс пароля снимает и закрытие входа (auth.TEMP_PASSWORD_MAX_FAILURES)
    if password_generated:
        user.must_change_password = True
    rotate_transfer_key(user)  # сброс пароля — и новый ключ обмена с телефоном
    audit.record(
        "account.password_reset", entity_type="user", entity_id=user.id,
        summary=f"Правление сбросило пароль пользователю «{user.username}» ({person.short_name})",
    )
    database.db_session.commit()
    if copied:
        flash(_("Новый пароль: {password}. Он скопирован в буфер обмена — сообщите его человеку, при входе пароль нужно будет сменить.",
                password=password), "alert-success")  # плашкой: надо успеть прочитать
    elif password_generated:
        flash(_("Новый пароль: {password}. Сообщите его человеку — пароль больше показан не будет, при входе его нужно будет сменить.",
                password=password), "alert-success")
    else:
        flash(_("Пароль обновлён."), "success")
    return redirect(url_for("persons.detail", person_id=person.id))


@bp.route("/<int:person_id>/account/change-username", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def change_username(person_id):
    person = database.db_session.get(Person, person_id)
    if person is None:
        abort(404)
    user = database.db_session.query(User).filter_by(person_id=person.id).first()
    if user is None:
        abort(404)
    problem = _account_forbidden(user, person)
    if problem:
        flash(problem, "danger")
        return redirect(url_for("persons.detail", person_id=person.id))

    new_username = request.form["username"].strip()
    if not new_username:
        flash(_("Логин не может быть пустым."), "danger")
        return redirect(url_for("persons.detail", person_id=person.id))

    if login_taken(new_username, exclude_user_id=user.id):
        flash(_("Такой логин уже занят."), "danger")
        return redirect(url_for("persons.detail", person_id=person.id))

    old_username = user.username
    user.username = new_username
    audit.record(
        "account.username_change", entity_type="user", entity_id=user.id,
        summary=f"Логин «{old_username}» ({person.short_name}) изменён на «{new_username}»",
    )
    database.db_session.commit()
    flash(_("Логин обновлён."), "success")
    return redirect(url_for("persons.detail", person_id=person.id))


def _toggle_user_active(user: User) -> None:
    """Общая часть toggle_active (по person_id, с карточки человека) и
    toggle_account_active (по user_id, со страницы /persons/accounts —
    единственное место, откуда можно включить/отключить служебную учётную
    запись без привязанного человека, например «admin» из seed.py: у
    неё просто нет карточки персоны, откуда иначе можно было бы её
    отключить)."""
    user.is_active = not user.is_active
    if not user.is_active:
        rotate_transfer_key(user)  # потеряли телефон — его файлы обмена больше не примутся
    person_note = f" ({user.person.short_name})" if user.person else ""
    audit.record(
        "account.toggle_active", entity_type="user", entity_id=user.id,
        summary=f"Доступ пользователю «{user.username}»{person_note} {'включён' if user.is_active else 'отключён'}",
    )


@bp.route("/<int:person_id>/account/toggle-active", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def toggle_active(person_id):
    person = database.db_session.get(Person, person_id)
    if person is None:
        abort(404)
    user = database.db_session.query(User).filter_by(person_id=person.id).first()
    if user is None:
        abort(404)
    problem = _account_forbidden(user, person)
    if problem:
        flash(problem, "danger")
        return redirect(url_for("persons.detail", person_id=person.id))

    if _is_last_admin(user):
        flash(_("Это последний администратор — сначала назначьте другого."), "warning")
        return redirect(url_for("persons.detail", person_id=person.id))
    _toggle_user_active(user)
    database.db_session.commit()
    flash(_("Доступ включён.") if user.is_active else _("Доступ отключён."), "success")
    return redirect(url_for("persons.detail", person_id=person.id))


# ---------------------------------------------------------------------------
# Управление учётными записями: привязка/отвязка к человеку (только председатель)
# ---------------------------------------------------------------------------

@bp.route("/accounts")
@grant_required("accounts_bank")
def accounts_list():
    users = database.db_session.query(User).order_by(User.username).all()
    unlinked_persons = (
        database.db_session.query(Person)
        .outerjoin(User, User.person_id == Person.id)
        .filter(User.id.is_(None))
        .order_by(Person.full_name)
        .all()
    )
    return render_template("persons/accounts.html", users=users, unlinked_persons=unlinked_persons,
                           admin_count=_admin_count(), coop=database.db_session.query(Cooperative).first())


@bp.route("/accounts/supervisor-rights", methods=["POST"])
@grant_required("accounts_bank")
def supervisor_rights():
    """«Старшие с правами председателя» (Cooperative.supervisors_full_access,
    auth.access_role) — раздача прав, поэтому здесь и только админу."""
    coop = database.db_session.query(Cooperative).first()
    if coop is None:
        flash(_("Сначала заполните сведения о кооперативе."), "warning")
        return redirect(url_for("persons.accounts_list"))
    on = bool(request.form.get("supervisors_full_access"))
    if bool(coop.supervisors_full_access) != on:
        coop.supervisors_full_access = on
        audit.record("cooperative.settings_edit",
                     "Старшие по гаражам: " + ("с правами председателя" if on else "без прав председателя"))
        database.db_session.commit()
    return redirect(url_for("persons.accounts_list"))


@bp.route("/accounts/<int:user_id>/link", methods=["POST"])
@grant_required("accounts_bank")
def link_account(user_id):
    user = database.db_session.get(User, user_id)
    if user is None:
        abort(404)
    if user.person_id is not None:
        flash(_("Эта учётная запись уже привязана к человеку — сначала отвяжите."), "warning")
        return redirect(url_for("persons.accounts_list"))

    person_id = request.form.get("person_id", type=int)
    person = database.db_session.get(Person, person_id) if person_id else None
    if person is None:
        flash(_("Выберите человека для привязки."), "danger")
        return redirect(url_for("persons.accounts_list"))

    existing = database.db_session.query(User).filter_by(person_id=person.id).first()
    if existing:
        flash(_("У этого человека уже есть другая учётная запись."), "warning")
        return redirect(url_for("persons.accounts_list"))
    problem = _account_forbidden(user, person)
    if problem:
        flash(problem, "danger")
        return redirect(url_for("persons.accounts_list"))

    user.person_id = person.id
    database.db_session.flush()
    sync_user_role(person)  # роль подтягивается под флаги этого человека
    audit.record(
        "account.link", entity_type="user", entity_id=user.id,
        summary=f"Учётная запись «{user.username}» привязана к {person.full_name}",
    )
    database.db_session.commit()
    flash(_("Учётная запись привязана."), "success")
    return redirect(url_for("persons.accounts_list"))


@bp.route("/accounts/<int:user_id>/unlink", methods=["POST"])
@grant_required("accounts_bank")
def unlink_account(user_id):
    user = database.db_session.get(User, user_id)
    if user is None:
        abort(404)
    problem = _account_forbidden(user, user.person)
    if problem:
        flash(problem, "danger")
        return redirect(url_for("persons.accounts_list"))
    linked_person_name = user.person.full_name if user.person else None
    user.person_id = None
    audit.record(
        "account.unlink", entity_type="user", entity_id=user.id,
        summary=f"Учётная запись «{user.username}» отвязана от {linked_person_name or 'человека'}",
    )
    database.db_session.commit()
    flash(_("Учётная запись отвязана от человека."), "success")
    return redirect(url_for("persons.accounts_list"))


@bp.route("/accounts/<int:user_id>/toggle-active", methods=["POST"])
@grant_required("accounts_bank")
def toggle_account_active(user_id):
    user = database.db_session.get(User, user_id)
    if user is None:
        abort(404)
    problem = _account_forbidden(user, user.person)
    if problem:
        flash(problem, "danger")
        return redirect(url_for("persons.accounts_list"))

    if _is_last_admin(user):
        flash(_("Это последний администратор — сначала назначьте другого."), "warning")
        return redirect(url_for("persons.accounts_list"))
    _toggle_user_active(user)
    database.db_session.commit()
    flash(_("Доступ включён.") if user.is_active else _("Доступ отключён."), "success")
    return redirect(url_for("persons.accounts_list"))


def _admin_count() -> int:
    return database.db_session.query(User).filter(User.is_admin.is_(True), User.is_active.is_(True)).count()


def _is_last_admin(user: User) -> bool:
    """Единственный действующий админ — его нельзя отключить, снять или
    отправить в архив через сайт (иначе техразделы недоступны никому)."""
    return bool(user.is_admin and user.is_active and _admin_count() <= 1)


@bp.route("/accounts/<int:user_id>/admin", methods=["POST"])
@admin_required
def toggle_admin(user_id):
    """Назначить / снять администратора сайта — только админ. Последнего
    действующего админа не снять (иначе технические разделы станут
    недоступны всем) — только командой на сервере: scripts/set_admin.py."""
    user = database.db_session.get(User, user_id)
    if user is None:
        abort(404)
    if _is_last_admin(user):
        flash(_("Это последний администратор — сначала назначьте другого."), "warning")
        return redirect(url_for("persons.accounts_list"))
    user.is_admin = not user.is_admin
    person_note = f" ({user.person.short_name})" if user.person else ""
    audit.record(
        "account.admin", entity_type="user", entity_id=user.id,
        summary=f"«{user.username}»{person_note} " + ("назначен администратором сайта" if user.is_admin else "больше не администратор сайта"),
    )
    database.db_session.commit()
    flash(_("Назначен администратором.") if user.is_admin else _("Права администратора сняты."), "success")
    return redirect(url_for("persons.accounts_list"))


# ---------------------------------------------------------------------------
# Одобрение / отклонение изменений персональных данных (только председатель)
# ---------------------------------------------------------------------------

@bp.route("/persons/<int:person_id>/revisions/approve/<int:revision_id>", methods=["POST"])
@roles_required(RoleEnum.CHAIRMAN)
def approve_revision(person_id, revision_id):
    person = database.db_session.get(Person, person_id)
    if person is None:
        abort(404)
    revision = database.db_session.get(PersonDataRevision, revision_id)
    if revision is None or revision.person_id != person_id:
        abort(404)
    if revision.status != PersonDataRevisionStatus.PENDING:
        flash(_("Эта ревизия уже обработана."), "warning")
        return redirect(url_for("persons.detail", person_id=person.id))

    newer = person_revisions.newer_revision(revision)
    if newer is not None:
        # Устаревший запрос: человек позже отправил другой. Одобрение затёрло
        # бы свежие данные старыми — помечаем заменённым.
        person_revisions.supersede_pending(person.id, older_than=newer.submitted_at)
        database.db_session.commit()
        flash(_("Этот запрос устарел: позже отправлен другой — рассмотрите его."), "warning")
        return redirect(url_for("persons.detail", person_id=person.id))

    person_revisions.approve(revision, g.user.id)
    audit.record(
        "person.revision_approve", entity_type="person", entity_id=person.id,
        summary=f"Одобрены и применены изменённые данные: {person.full_name}",
    )
    notifications.after_commit(
        notifications.notify_user_id, revision.submitted_by_user_id, "my_requests",
        "Изменения данных одобрены", "Председатель одобрил изменения ваших данных — они уже применены в карточке.",
        notifications.path_for("cabinet.profile"),
    )
    database.db_session.commit()
    flash(_("Изменения для «{name}» одобрены и применены.", name=person.full_name), "success")
    return redirect(url_for("persons.detail", person_id=person.id))


@bp.route("/persons/<int:person_id>/revisions/reject/<int:revision_id>", methods=["POST"])
@roles_required(RoleEnum.CHAIRMAN)
def reject_revision(person_id, revision_id):
    person = database.db_session.get(Person, person_id)
    if person is None:
        abort(404)
    revision = database.db_session.get(PersonDataRevision, revision_id)
    if revision is None or revision.person_id != person_id:
        abort(404)
    if revision.status != PersonDataRevisionStatus.PENDING:
        flash(_("Эта ревизия уже обработана."), "warning")
        return redirect(url_for("persons.detail", person_id=person.id))

    revision.status = PersonDataRevisionStatus.REJECTED
    revision.reviewed_at = dt.datetime.utcnow()
    revision.reviewer_user_id = g.user.id
    audit.record(
        "person.revision_reject", entity_type="person", entity_id=person.id,
        summary=f"Отклонены изменённые данные: {person.full_name}",
    )
    notifications.after_commit(
        notifications.notify_user_id, revision.submitted_by_user_id, "my_requests",
        "Изменения данных отклонены",
        "Председатель отклонил изменения ваших данных. Уточнить причину можно у правления.",
        notifications.path_for("cabinet.profile"),
    )
    database.db_session.commit()
    flash(_("Изменения для «{name}» отклонены.", name=person.full_name), "info")
    return redirect(url_for("persons.detail", person_id=person.id))


@bp.route("/persons/<int:person_id>/revisions/revert/<int:revision_id>", methods=["POST"])
@roles_required(RoleEnum.CHAIRMAN)
def revert_revision(person_id, revision_id):
    """Отмена последнего одобрения: карточка возвращается к данным перед
    ним (см. person_revisions.revert)."""
    person = database.db_session.get(Person, person_id)
    if person is None:
        abort(404)
    revision = database.db_session.get(PersonDataRevision, revision_id)
    if revision is None or revision.person_id != person_id:
        abort(404)
    if not person_revisions.revert(revision, g.user.id):
        flash(_("Отменить можно только последнее одобрение по карточке."), "warning")
        return redirect(url_for("persons.detail", person_id=person.id))

    audit.record(
        "person.revision_revert", entity_type="person", entity_id=person.id,
        summary=f"Отменено одобрение изменённых данных, карточка возвращена к прежним: {person.full_name}",
    )
    notifications.after_commit(
        notifications.notify_user_id, revision.submitted_by_user_id, "my_requests",
        "Одобрение изменений данных отменено",
        "Председатель отменил одобрение изменений ваших данных — в карточке прежние данные. "
        "Проверьте профиль и при необходимости отправьте изменения заново.",
        notifications.path_for("cabinet.profile"),
    )
    database.db_session.commit()
    flash(_("Одобрение отменено, карточка «{name}» возвращена к прежним данным.", name=person.full_name), "success")
    return redirect(url_for("persons.detail", person_id=person.id))
