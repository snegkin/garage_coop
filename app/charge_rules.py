"""
Правила начисления взносов (страница «Правила начисления»): у каждого
кооператива свои. По каждому виду взноса отмечено, каким группам гаражей он
начисляется (FeeType.no_charge_groups, группы — accounting.GARAGE_GROUPS), а
отдельным гаражам — исключения с причиной (GarageFeeExclusion).

Страница показывает и итог: каким гаражам взнос не начисляется и почему.
Само решение — accounting.fee_exclusion_reason, по нему считают массовое
начисление, земельный налог и бланки ведомостей.
"""
import re

from flask import Blueprint, flash, redirect, render_template, request, url_for
from sqlalchemy.orm import selectinload

from . import audit, database
from .accounting import GARAGE_GROUPS, fee_exclusion_reason, group_exclusion, no_charge_groups
from .auth import roles_required
from .garages import chargeable_fee_types
from .i18n import translate as _
from .models import Cooperative, FeeType, Garage, GarageFeeExclusion, GarageOwnership, RoleEnum, garage_sort_key

bp = Blueprint("charge_rules", __name__, url_prefix="/charge-rules")

_RANGE = re.compile(r"^(\d+)(\D*?)\s*[-–—]\s*(\d+)(\D*)$")


def parse_garage_spec(text: str, garages: list[Garage]) -> tuple[list[Garage], list[str]]:
    """«149, 152, 127-129, 1н-5н» → (гаражи, нераспознанные куски). Диапазон
    берёт те номера, что есть в реестре; буква хвоста — у обоих концов одна."""
    by_number = {garage.number.strip().lower(): garage for garage in garages}
    found: dict[int, Garage] = {}
    unknown = []
    for raw in re.split(r"[,;\n]+", text or ""):
        token = raw.strip().lstrip("№").strip().lower()
        if not token:
            continue
        hits = [by_number[token]] if token in by_number else []
        m = _RANGE.match(token)
        if not hits and m and m.group(2) in ("", m.group(4)):
            low, high = int(m.group(1)), int(m.group(3))
            suffix = m.group(4)
            hits = [garage for number, garage in by_number.items()
                    if (n := re.fullmatch(r"(\d+)(\D*)", number)) and n.group(2) == suffix and low <= int(n.group(1)) <= high]
        if not hits:
            unknown.append(raw.strip())
        found.update((garage.id, garage) for garage in hits)
    return sorted(found.values(), key=garage_sort_key), unknown


def _all_garages() -> list[Garage]:
    return sorted(database.db_session.query(Garage).options(
        selectinload(Garage.meters), selectinload(Garage.fee_exceptions),
        selectinload(Garage.ownerships).selectinload(GarageOwnership.person)), key=garage_sort_key)


def excluded_by_reason(garages: list[Garage], fee_type: FeeType) -> list[tuple[str, list[Garage]]]:
    """Кому из гаражей взнос не начисляется, по причинам."""
    result: dict[str, list[Garage]] = {}
    for garage in garages:
        reason = fee_exclusion_reason(garage, fee_type)
        if reason is not None:
            result.setdefault(reason, []).append(garage)
    return sorted(result.items(), key=lambda item: -len(item[1]))


def exception_groups(garages: list[Garage], fee_types: list[FeeType]) -> list[dict]:
    """Исключения для таблицы: одинаковые (взнос, решение, причина) — одной
    строкой. redundant — и по правилу вышло бы то же самое."""
    fees = {fee_type.id: fee_type for fee_type in fee_types}
    rows: dict[tuple, dict] = {}
    for garage in garages:
        for exception in garage.fee_exceptions:
            fee_type = fees.get(exception.fee_type_id)
            if fee_type is None:
                continue
            redundant = exception.charge == (group_exclusion(garage, fee_type) is None)
            key = (fee_type.name, exception.charge, exception.reason or "", redundant)
            rows.setdefault(key, {
                "fee_type": fee_type, "charge": exception.charge, "reason": exception.reason,
                "redundant": redundant, "garages": [],
            })["garages"].append(garage)
    return [rows[key] for key in sorted(rows)]


@bp.route("/")
@roles_required(RoleEnum.CHAIRMAN)
def page():
    fee_types = chargeable_fee_types()
    garages = _all_garages()
    rules = []
    for fee_type in fee_types:
        excluded = excluded_by_reason(garages, fee_type)
        rules.append({
            "fee_type": fee_type, "off": no_charge_groups(fee_type), "excluded": excluded,
            "charged": len(garages) - sum(len(items) for _reason, items in excluded),
        })
    return render_template(
        "charge_rules/page.html", rules=rules, groups=GARAGE_GROUPS, total=len(garages), fee_types=fee_types,
        exceptions=exception_groups(garages, fee_types), preselect=request.args.get("garage", ""),
        coop=database.db_session.query(Cooperative).first(),
    )


@bp.route("/", methods=["POST"])
@roles_required(RoleEnum.CHAIRMAN)
def save():
    changes = []
    for fee_type in chargeable_fee_types():
        # Взноса не было на открытой странице (завели тем временем) — не трогаем.
        if request.form.get(f"fee_{fee_type.id}") != "1":
            continue
        before = no_charge_groups(fee_type)
        after = {code for code in GARAGE_GROUPS if request.form.get(f"on_{fee_type.id}_{code}") != "1"}
        if after == before:
            continue
        fee_type.no_charge_groups = ",".join(code for code in GARAGE_GROUPS if code in after)
        off = ", ".join(GARAGE_GROUPS[code][0].lower() for code in GARAGE_GROUPS if code in after)
        changes.append(f"«{fee_type.name}» — " + (f"не начисляется: {off}" if off else "начисляется всем гаражам"))
    coop = database.db_session.query(Cooperative).first()
    if coop is not None and request.form.get("contacts_shown") == "1":
        on = request.form.get("supervisor_contact_garages") == "1"
        if bool(coop.supervisor_contact_garages) != on:
            coop.supervisor_contact_garages = on
            changes.append("гаражи старших — " + ("и где старший указан лицом для связи" if on else "только которыми старший владеет"))
    if changes:
        audit.record("charge_rules.edit", "Правила начисления: " + "; ".join(changes))
        database.db_session.commit()
    flash(_("Правила начисления сохранены."), "success")
    return redirect(url_for("charge_rules.page"))


@bp.route("/exceptions", methods=["POST"])
@roles_required(RoleEnum.CHAIRMAN)
def set_exceptions():
    """Исключение выбранным гаражам: action=skip — не начислять, charge —
    начислять всегда, rule — снять исключение (дальше по правилам)."""
    f = request.form
    action = f.get("action")
    fee_type = next((x for x in chargeable_fee_types() if str(x.id) == f.get("fee_type_id")), None)
    garages, unknown = parse_garage_spec(f.get("garages", ""), _all_garages())
    reason = (f.get("reason") or "").strip()[:200] or None
    if fee_type is None or action not in ("skip", "charge", "rule"):
        flash(_("Выберите вид взноса и что с ним делать."), "danger")
    elif unknown:
        flash(_("Не нашлись гаражи: {list}. Ничего не изменено.", list=", ".join(unknown)), "danger")
    elif not garages:
        flash(_("Укажите номера гаражей."), "danger")
    elif action != "rule" and reason is None:
        flash(_("Укажите причину — по ней потом будет понятно, почему гараж исключён."), "danger")
    else:
        for garage in garages:
            exception = next((x for x in garage.fee_exceptions if x.fee_type_id == fee_type.id), None)
            if action == "rule":
                if exception is not None:
                    garage.fee_exceptions.remove(exception)
                continue
            if exception is None:
                exception = GarageFeeExclusion(fee_type_id=fee_type.id)
                garage.fee_exceptions.append(exception)
            exception.charge = action == "charge"
            exception.reason = reason
        what = {"skip": "не начислять", "charge": "начислять всегда", "rule": "исключение снято"}[action]
        audit.record(
            "charge_rules.exception", f"«{fee_type.name}», гаражи № {', '.join(x.number for x in garages)}: {what}"
            + (f" ({reason})" if reason and action != "rule" else ""))
        database.db_session.commit()
        flash(_("Исключения сохранены."), "success")
    return redirect(url_for("charge_rules.page"))
