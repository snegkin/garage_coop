"""
Разделы сайта, которые администратор может отключить для своего
кооператива (страница «Разделы сайта»). ГМ «Восход» пользуется всем, а
небольшому кооперативу часть разделов не нужна: отключённый раздел
пропадает из меню, плиток, колокольчика и ссылок с других страниц, а его
адреса отвечают 404 всем, включая админа (включить обратно — на той же
странице).

Ядро (гаражи, люди, финансы, счётчик, личный кабинет, квитанции)
отключить нельзя — без него сайт не работает.

Хранится список ОТКЛЮЧЁННЫХ кодов (Cooperative.disabled_features): по
умолчанию включено всё, новый раздел у существующих кооперативов
появляется сам.
"""
from flask import Blueprint, abort, flash, has_request_context, redirect, render_template, request, url_for

from . import audit, database
from .auth import admin_required
from .i18n import translate as _
from .models import Cooperative

# код → (название, пояснение, блюпринты целиком, отдельные эндпоинты)
FEATURES: dict[str, tuple[str, str, tuple[str, ...], tuple[str, ...]]] = {
    "bulletin": ("Доска объявлений", "Объявления членов кооператива, видны и без входа.", ("bulletin",), ()),
    "forum": ("Форум", "Обсуждения членов кооператива.", ("forum",), ()),
    "wiki": ("Вики", "Справочные страницы: оборудование, инструкции, пароли.", ("wiki",), ()),
    "voting": ("Голосования и предложения", "Электронные голосования и предложения членов правлению.",
               ("voting", "proposals"), ()),
    "elections": ("Выдвижение на выборы", "Самовыдвижение в правление и ревизионную комиссию из личного кабинета.",
                  (), ("cabinet.candidacy",)),
    "meetings": ("Собрания и годовые отчёты", "Общие собрания и отчёты правления к ним.",
                 ("meetings", "annual_reports"), ()),
    "applications": ("Заявления в правление", "Заявления членов кооператива и справки по ним.", ("applications",), ()),
    "debtors": ("Работа с должниками", "Уведомления, заказные письма, госпошлина, иски, судебные участки.",
                ("legal_docs", "postal_letters"), ()),
    "garage_map": ("Схема территории", "Карта рядов и гаражей, объекты на территории.", ("garage_map",), ()),
    "control_meters": ("Контрольные счётчики", "Дерево контрольных счётчиков и потери в сети.", ("control_meters",), ()),
    "meter_photos": ("Показания по фото", "Распознавание показаний по фотографии счётчика.", ("meter_photos",), ()),
    "surveillance": ("Видеонаблюдение", "Камеры и регистраторы.", ("surveillance",), ()),
    "electricity_monitor": ("Мониторинг электропитания", "Напряжение и мощность по фазам (eWeLink).",
                            ("electricity_monitor",), ()),
}

_BLUEPRINT_FEATURE = {bp: code for code, (_l, _h, bps, _e) in FEATURES.items() for bp in bps}
_ENDPOINT_FEATURE = {ep: code for code, (_l, _h, _b, eps) in FEATURES.items() for ep in eps}


def _parse(value: str | None) -> set[str]:
    return {code for code in (value or "").split(",") if code in FEATURES}


def disabled() -> set[str]:
    """Отключённые разделы; считается раз за запрос (кеш в environ, как
    permissions.section_ready)."""
    cache = request.environ if has_request_context() else {}
    if "coop.disabled_features" not in cache:
        coop = database.db_session.query(Cooperative.disabled_features).first()
        cache["coop.disabled_features"] = _parse(coop[0] if coop else None)
    return cache["coop.disabled_features"]


def enabled(code: str) -> bool:
    return code not in disabled()


def feature_of(endpoint: str | None) -> str | None:
    if not endpoint:
        return None
    if endpoint in _ENDPOINT_FEATURE:
        return _ENDPOINT_FEATURE[endpoint]
    return _BLUEPRINT_FEATURE.get(endpoint.rsplit(".", 1)[0]) if "." in endpoint else None


def guard():
    """before_request: адреса отключённого раздела — 404."""
    code = feature_of(request.endpoint)
    if code and not enabled(code):
        abort(404)


bp = Blueprint("features", __name__, url_prefix="/admin/features")


@bp.route("/")
@admin_required
def page():
    off = disabled()
    items = [(code, label, hint, code not in off) for code, (label, hint, _b, _e) in FEATURES.items()]
    return render_template("features/page.html", items=items)


@bp.route("/", methods=["POST"])
@admin_required
def save():
    coop = database.db_session.query(Cooperative).first()
    if coop is None:
        flash(_("Сначала заполните сведения о кооперативе."), "warning")
        return redirect(url_for("features.page"))
    before = _parse(coop.disabled_features)
    after = {code for code in FEATURES if request.form.get(f"on_{code}") != "1"}
    if after != before:
        coop.disabled_features = ",".join(sorted(after)) or None
        request.environ.pop("coop.disabled_features", None)
        turned_off = sorted(after - before)
        turned_on = sorted(before - after)
        parts = []
        if turned_off:
            parts.append("отключены: " + ", ".join(FEATURES[c][0] for c in turned_off))
        if turned_on:
            parts.append("включены: " + ", ".join(FEATURES[c][0] for c in turned_on))
        audit.record("cooperative.features", "Разделы сайта — " + "; ".join(parts), "cooperative", coop.id)
        database.db_session.commit()
    flash(_("Разделы сайта сохранены."), "success")
    return redirect(url_for("features.page"))
