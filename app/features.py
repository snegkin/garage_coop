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
появляется сам. Исключение — DEFAULT_OFF (запасное или нужное не всем):
выключено, пока не включат; включённое хранится как «+код».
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
    "member_chat": ("Общий чат",
                    "Чат всех, кто входит на сайт: кнопка в углу страницы. Правление может удалить любое сообщение "
                    "и закрепить важное.", ("member_chat",), ()),
    "board_chat": ("Чат правления",
                   "Закрытый чат правления и бухгалтера: кнопка в углу страницы. Отключённый не обменивается "
                   "сообщениями и с группами правления в Telegram и MAX.", ("board_chat",), ()),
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
    "offline": ("Режим белых списков",
                "Данные на телефонах правления и записи без сети — для территории, где мобильный интернет "
                "только по белым спискам или его нет. Не нужен, если на территории сайт открывается нормально.",
                ("offline", "offline_sync", "yadisk_probe", "yadisk_probe_legacy"), ()),
    "offline_disk": ("Обмен режима белых списков через Яндекс Диск",
                     "Когда сайт с телефона не открывается, записи и свежие данные идут через Яндекс Диск "
                     "(подключение — «Администрирование» → «Связь на территории»).", ("disk_exchange",), ()),
    "offline_max": ("Обмен режима белых списков через MAX",
                    "Запасной канал: записи файлом в диалог с ботом MAX и файл ответа обратно, команда «слепок». "
                    "Обычно не нужен — записи уходят на сайт или через Яндекс Диск сами.", (), ()),
    "garage_modules": ("Автоматика гаражей",
                       "Модули для гаража: владелец подключает свой модуль и управляет им на странице гаража. "
                       "Первый — управление твердотопливным котлом.", ("garage_modules", "device_api"), ()),
}
# Выключены, пока админ не включит (запасное или нужное не всем). В
# disabled_features включённый такой раздел хранится как «+код».
DEFAULT_OFF = {"offline_max", "garage_modules", "member_chat"}
# Вложенные: работают, только пока включён родитель (на странице — отступом).
PARENT = {"offline_disk": "offline", "offline_max": "offline"}

_BLUEPRINT_FEATURE = {bp: code for code, (_l, _h, bps, _e) in FEATURES.items() for bp in bps}
_ENDPOINT_FEATURE = {ep: code for code, (_l, _h, _b, eps) in FEATURES.items() for ep in eps}


def _parse(value: str | None) -> set[str]:
    """disabled_features -> множество ОТКЛЮЧЁННЫХ кодов (с учётом DEFAULT_OFF)."""
    tokens = {t.strip() for t in (value or "").split(",")}
    off = {code for code in tokens if code in FEATURES and code not in DEFAULT_OFF}
    return off | {code for code in DEFAULT_OFF if "+" + code not in tokens}


def _serialize(off: set[str]) -> str | None:
    parts = sorted(c for c in off if c not in DEFAULT_OFF) + sorted("+" + c for c in DEFAULT_OFF if c not in off)
    return ",".join(parts) or None


def disabled() -> set[str]:
    """Отключённые разделы; считается раз за запрос (кеш в environ, как
    permissions.section_ready)."""
    cache = request.environ if has_request_context() else {}
    if "coop.disabled_features" not in cache:
        coop = database.db_session.query(Cooperative.disabled_features).first()
        cache["coop.disabled_features"] = _parse(coop[0] if coop else None)
    return cache["coop.disabled_features"]


def enabled(code: str) -> bool:
    off = disabled()
    return code not in off and (code not in PARENT or PARENT[code] not in off)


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
    items = [(code, label, hint, code not in off, PARENT.get(code)) for code, (label, hint, _b, _e) in FEATURES.items()]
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
        coop.disabled_features = _serialize(after)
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
