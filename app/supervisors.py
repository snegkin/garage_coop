"""
Старшие по гаражам (рядам). В небольшом кооперативе правления фактически
нет, но есть старшие по рядам, и каждому не нужен весь реестр с кучей
одинаковых фамилий: по умолчанию его списки гаражей и людей показывают
только «его» гаражи и людей при них, остальное — фильтром «Все».

Кто за какие гаражи отвечает, назначают председатель и админ (страница
«Старшие по гаражам»): гаражи выделяются прямо на схеме территории — по
одному или рамкой; не нанесённые на схему — галочками под ней.

Охват списка (scope) запоминается за пользователем (User.garages_scope /
persons_scope): председатель, выбравший в людях «Старшие», и дальше видит
только их.
"""
import re
from functools import wraps

from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for

from . import audit, database
from .auth import login_required
from .i18n import translate as _
from .models import (
    Garage, GarageContact, GarageMapSettings, GarageMapShape, GarageOwnership, GarageSupervisor, Person, RoleEnum,
    garage_number_key, garage_sort_key,
)
from .permissions import is_admin, is_chairman

SCOPES = {"mine": "Мои гаражи", "seniors": "Старшие", "all": "Все"}

_NUMBER = re.compile(r"^(\d+)(\D*)$")


def format_spec(garages: list[Garage]) -> str:
    """Гаражи кратко — «1-38, 40, 1н-5н»: подряд идущие номера с одним буквенным
    хвостом — диапазоном (хвосты — каждый своей группой, номера без цифр — в конце)."""
    by_suffix: dict[str, list[int]] = {}
    other = []
    for garage in sorted(garages, key=garage_sort_key):
        m = _NUMBER.match(garage.number.strip())
        if m:
            by_suffix.setdefault(m.group(2), []).append(int(m.group(1)))
        else:
            other.append(garage.number)
    out = []
    for suffix, numbers in by_suffix.items():
        runs: list[list[int]] = []
        for n in numbers:
            if runs and runs[-1][1] == n - 1:
                runs[-1][1] = n
            else:
                runs.append([n, n])
        for low, high in runs:
            if low == high:
                out.append(f"{low}{suffix}")
            elif high == low + 1:
                out += [f"{low}{suffix}", f"{high}{suffix}"]
            else:
                out.append(f"{low}{suffix}-{high}{suffix}")
    return ", ".join(out + other)


def supervised_garage_ids(person_id: int | None) -> set[int]:
    if person_id is None:
        return set()
    return {gid for (gid,) in database.db_session.query(GarageSupervisor.garage_id).filter(
        GarageSupervisor.person_id == person_id)}


def supervisor_person_ids() -> set[int]:
    return {pid for (pid,) in database.db_session.query(GarageSupervisor.person_id).distinct()}


def persons_of_garages(garage_ids: set[int]) -> set[int]:
    """Люди при гаражах: собственники, лица для связи, арендаторы."""
    if not garage_ids:
        return set()
    s = database.db_session
    owners = {pid for (pid,) in s.query(GarageOwnership.person_id).filter(GarageOwnership.garage_id.in_(garage_ids))}
    contacts = {pid for (pid,) in s.query(GarageContact.person_id).filter(GarageContact.garage_id.in_(garage_ids))}
    return owners | contacts


def own_garage_filter(person_id: int, garage_ids: set[int]) -> set[int] | None:
    """Карточка чужого человека у старшего: гаражи, счета по которым
    показывать сразу (остальные — снятием галочки «Только мои гаражи»).
    У человека бывают гаражи в рядах разных старших. None — не сужать:
    смотрит председатель или не старший, это он сам, либо среди гаражей
    человека (garage_ids) нет своих или нет чужих."""
    if g.user.role == RoleEnum.CHAIRMAN or g.user.person_id == person_id:
        return None
    own = supervised_garage_ids(g.user.person_id)
    return own if garage_ids & own and garage_ids - own else None


def resolve_scope(kind: str, available: list[str], default: str = "mine") -> str:
    """Охват списка kind ("garages"/"persons") из доступных: явный выбор в
    адресе (?scope=) — запоминается; иначе запомненный; иначе default
    (обычно «мои»), если он доступен, иначе «все»."""
    field = f"{kind}_scope"
    asked = request.args.get("scope")
    if asked in available:
        if getattr(g.user, field) != asked:
            setattr(g.user, field, asked)
            database.db_session.commit()
        return asked
    saved = getattr(g.user, field)
    if saved in available:
        return saved
    return default if default in available else "all"


def data_scope() -> dict:
    """Сводки по гаражам и взносам (статистика, оплата по гаражам, должники,
    панель): по своим гаражам или по всему кооперативу. Выбор — общий со
    списком гаражей (User.garages_scope). Председателю без выбора — всё.
    -> scopes (для _scope_tabs.html; у не старшего — одна вкладка, то есть
    переключателя нет), scope, garage_ids — чьи данные считать, None — все."""
    s = database.db_session
    mine = supervised_garage_ids(g.user.person_id)
    live = {gid for (gid,) in s.query(Garage.id).filter(Garage.abandoned.is_(False))}
    scopes = ([("mine", SCOPES["mine"], len(mine & live))] if mine else []) + [("all", SCOPES["all"], len(live))]
    scope = resolve_scope("garages", [code for code, _l, _c in scopes],
                          default="all" if g.user.role == RoleEnum.CHAIRMAN else "mine")
    return {"scopes": scopes, "scope": scope, "garage_ids": mine if scope == "mine" else None}


def can_manage() -> bool:
    return is_chairman() or is_admin()


def manage_required(view):
    @wraps(view)
    @login_required
    def wrapped(*args, **kwargs):
        if not can_manage():
            abort(403)
        return view(*args, **kwargs)
    return wrapped


def _chairman() -> Person | None:
    return database.db_session.query(Person).filter(Person.is_chairman.is_(True)).first()


def coverage() -> dict | None:
    """Все ли гаражи распределены между старшими: без старшего и
    закреплённые сразу за несколькими. None — старших нет вовсе: тогда за
    все гаражи отвечает председатель, проверять нечего."""
    s = database.db_session
    by_garage: dict[int, list[int]] = {}
    for garage_id, person_id in s.query(GarageSupervisor.garage_id, GarageSupervisor.person_id):
        by_garage.setdefault(garage_id, []).append(person_id)
    if not by_garage:
        return None
    garages = s.query(Garage).all()
    unassigned = [x for x in garages if x.id not in by_garage]
    orphans = sorted((x for x in unassigned if not x.not_ours and not x.abandoned), key=garage_sort_key)
    shared: dict[tuple[int, ...], list[Garage]] = {}
    for x in garages:
        people = by_garage.get(x.id, [])
        if len(people) > 1:
            shared.setdefault(tuple(sorted(people)), []).append(x)
    ids = {pid for key in shared for pid in key}
    names = {p.id: p.short_name for p in s.query(Person).filter(Person.id.in_(ids))} if ids else {}
    return {
        "orphans": orphans, "orphan_spec": format_spec(orphans), "chairman": _chairman(),
        "not_ours": format_spec([x for x in unassigned if x.not_ours]),
        "overlaps": sorted((format_spec(xs), ", ".join(sorted(names[pid] for pid in key)))
                           for key, xs in shared.items()),
    }


bp = Blueprint("supervisors", __name__, url_prefix="/garages/supervisors")


@bp.route("/")
@manage_required
def page():
    s = database.db_session
    rows: dict[int, list[Garage]] = {}
    for sup in s.query(GarageSupervisor).all():
        rows.setdefault(sup.person_id, []).append(sup.garage)
    people = {p.id: p for p in s.query(Person).filter(Person.id.in_(rows)).all()} if rows else {}
    supervisors = sorted(
        ((people[pid], len(garages), format_spec(garages)) for pid, garages in rows.items()),
        key=lambda row: row[0].full_name,
    )
    # Выбор человека: к ФИО — номера его гаражей, иначе одинаковые фамилии не различить.
    owned: dict[int, list[str]] = {}
    for person_id, number in s.query(GarageOwnership.person_id, Garage.number).join(Garage):
        owned.setdefault(person_id, []).append(number)
    candidates = [
        (p.id, p.full_name + (" (№ " + ", ".join(sorted(owned[p.id], key=garage_number_key)) + ")" if p.id in owned else ""))
        for p in s.query(Person).filter(Person.is_archived.is_(False)).order_by(Person.full_name)
        if p.id not in rows
    ]
    return render_template("supervisors/page.html", supervisors=supervisors, candidates=candidates,
                           coverage=coverage(), chairman=_chairman())


@bp.route("/orphans", methods=["POST"])
@manage_required
def orphans():
    """Гаражи без старшего: action=chairman — за председателем, not_ours —
    не нашего кооператива (больше не напоминать), ours — снять эту отметку
    со всех. Гаражи — garage_id; уже закреплённые пропускаются."""
    s = database.db_session
    action = request.form.get("action")
    if action == "ours":
        garages = s.query(Garage).filter(Garage.not_ours.is_(True)).all()
        for x in garages:
            x.not_ours = False
        if garages:
            audit.record("supervisor.save", f"Снова в проверке старших: {format_spec(garages)}")
            s.commit()
        return redirect(url_for("supervisors.page"))

    wanted = request.form.getlist("garage_id", type=int)
    # Старших нет вовсе — за всё и так отвечает председатель, записи не нужны.
    garages = s.query(Garage).filter(
        Garage.id.in_(wanted), Garage.id.notin_(s.query(GarageSupervisor.garage_id))).all() \
        if wanted and s.query(GarageSupervisor.id).first() else []
    person = _chairman()
    if not garages:
        flash(_("Гаражи не выбраны."), "warning")
    elif action == "not_ours":
        for x in garages:
            x.not_ours = True
        audit.record("supervisor.save", f"Гаражи не нашего кооператива: {format_spec(garages)}")
        s.commit()
    elif action == "chairman" and person is None:
        flash(_("Председатель в правлении не указан."), "danger")
    elif action == "chairman":
        s.add_all(GarageSupervisor(person_id=person.id, garage_id=x.id) for x in garages)
        audit.record("supervisor.save", f"Гаражи без старшего — за председателем {person.full_name}: {format_spec(garages)}",
                     "person", person.id)
        s.commit()
        flash(_("Сохранено: {name} — {count} гаражей.", name=person.short_name, count=len(garages)), "success")
    return redirect(url_for("supervisors.page"))


@bp.route("/edit", methods=["GET", "POST"])
@manage_required
def edit():
    """Гаражи старшего — выделением на схеме (supervisors/edit.html)."""
    s = database.db_session
    person = s.get(Person, request.args.get("person_id", type=int) or 0)
    if person is None:
        flash(_("Выберите человека."), "warning")
        return redirect(url_for("supervisors.page"))
    if request.method == "POST":
        return _save(person)

    garages = sorted(s.query(Garage).all(), key=garage_sort_key)
    names = {p.id: p.short_name for p in s.query(Person).filter(
        Person.id.in_(s.query(GarageSupervisor.person_id))).all()}
    others: dict[int, list[str]] = {}
    for sup in s.query(GarageSupervisor).filter(GarageSupervisor.person_id != person.id):
        others.setdefault(sup.garage_id, []).append(names[sup.person_id])
    shapes = s.query(GarageMapShape).filter(GarageMapShape.kind.in_(("garage", "road", "building"))).all()
    placed = {shape.garage_id for shape in shapes if shape.garage_id}
    settings = s.query(GarageMapSettings).first()
    return render_template(
        "supervisors/edit.html", person=person, coverage=coverage(),
        selected=sorted(supervised_garage_ids(person.id)),
        unplaced=[x for x in garages if x.id not in placed],
        map_data={
            "width": settings.width if settings else 1000, "height": settings.height if settings else 1000,
            "shapes": [{"kind": shape.kind, "garage_id": shape.garage_id, "label": shape.label,
                        "points": shape.point_list()} for shape in shapes],
            "garages": {str(x.id): {"number": x.number, "others": ", ".join(others.get(x.id, []))} for x in garages},
        },
    )


def _save(person: Person):
    s = database.db_session
    wanted = {gid for gid in request.form.getlist("garage_id", type=int)}
    garages = s.query(Garage).filter(Garage.id.in_(wanted)).all() if wanted else []
    wanted = {x.id for x in garages}
    current = {sup.garage_id: sup for sup in s.query(GarageSupervisor).filter(GarageSupervisor.person_id == person.id)}
    if set(current) != wanted:
        for garage_id, sup in current.items():
            if garage_id not in wanted:
                s.delete(sup)
        for garage_id in wanted - set(current):
            s.add(GarageSupervisor(person_id=person.id, garage_id=garage_id))
        audit.record(
            "supervisor.save",
            f"Старший {person.full_name}: " + (f"гаражи {format_spec(garages)}" if garages else "снят со всех гаражей"),
            "person", person.id,
        )
        s.commit()
    flash(_("Сохранено: {name} — {count} гаражей.", name=person.short_name, count=len(garages)), "success")
    return redirect(url_for("supervisors.edit", person_id=person.id))


@bp.route("/<int:person_id>/delete", methods=["POST"])
@manage_required
def delete(person_id):
    s = database.db_session
    person = s.get(Person, person_id)
    if person is None:
        abort(404)
    s.query(GarageSupervisor).filter(GarageSupervisor.person_id == person_id).delete()
    audit.record("supervisor.delete", f"{person.full_name} больше не старший по гаражам", "person", person_id)
    s.commit()
    flash(_("{name} больше не старший.", name=person.short_name), "success")
    return redirect(url_for("supervisors.page"))
