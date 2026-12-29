"""
Разделы меню «Кооператив». Раньше дропдаун перечислял все пункты подряд
под заголовками — он разросся так, что на телефоне листался экранами.
Теперь в дропдауне только заголовки разделов (с иконками), каждый ведёт
на свою страницу /menu/<код> с плитками пунктов.

Единственный источник состава разделов — SECTIONS ниже: по нему строятся
и дропдаун (base.html), и страницы разделов. Условия показа пунктов — те
же проверки, что стояли в шаблоне (роль, отключённые разделы, «Мои
разделы в меню» администратора).
"""
from dataclasses import dataclass
from typing import Callable

from flask import Blueprint, abort, render_template, request

from .auth import login_required
from .features import enabled as feature_on
from .permissions import is_admin, is_board, is_chairman, is_privileged, section_visible, shows

bp = Blueprint("nav_sections", __name__, url_prefix="/menu")


def _always() -> bool:
    return True


def _prints_sheets() -> bool:
    from .collection_sheets import can_print
    return can_print()


@dataclass(frozen=True)
class Item:
    title: str
    endpoint: str
    icon: str
    hint: str = ""
    visible: Callable[[], bool] = _always
    badge: str | None = None  # "mailbox" — счётчик непрочитанных писем


@dataclass(frozen=True)
class Section:
    code: str
    title: str
    icon: str
    visible: Callable[[], bool]
    items: tuple[Item, ...]


SECTIONS: tuple[Section, ...] = (
    Section("electricity", "Электроэнергия", "lightning-charge", is_board, (
        Item("Контрольные счётчики", "control_meters.list_tree", "diagram-3",
             "Дерево счётчиков и потери в сети", lambda: feature_on("control_meters")),
        Item("Счётчик", "power.view", "speedometer2", "Ввод кооператива, тарифы, показания"),
        Item("Показания по фото", "meter_photos.index", "camera",
             "Распознать показания по фотографии", lambda: feature_on("meter_photos")),
    )),
    Section("registries", "Реестры", "card-list", is_board, (
        Item("Гаражи", "garages.list_garages", "house-door", "Гаражи, владельцы, счётчики"),
        Item("Схема территории", "garage_map.view", "map", "Ряды, гаражи и объекты на карте",
             lambda: feature_on("garage_map")),
        Item("Люди", "persons.list_persons", "people", "Члены кооператива и контакты"),
        Item("Старшие по гаражам", "supervisors.page", "person-badge", "Кто за какими гаражами смотрит",
             lambda: is_chairman() or is_admin()),
        Item("Контрагенты", "counterparties.list_counterparties", "building", "Поставщики и организации"),
    )),
    Section("finance", "Финансы", "wallet2", is_board, (
        Item("Расчётные счета", "finance.bank_accounts", "bank", "Выписки и движение денег"),
        Item("Пеня", "penalty.view", "percent", "Расчёт пени за просрочку"),
        Item("Массовое начисление", "finance.mass_charge", "receipt", "Начислить взносы всем сразу", is_chairman),
        Item("Правила начисления", "charge_rules.page", "sliders", "Каким гаражам какие взносы начисляются", is_chairman),
        Item("Бланки ведомостей", "collection_sheets.view", "table", "Печать для сбора взносов и оплаты света",
             _prints_sheets),
    )),
    Section("reports", "Отчёты", "bar-chart", lambda: is_board() and is_privileged(), (
        Item("Статистика взносов", "finance.member_account_stats", "graph-up", "Сколько начислено и оплачено"),
        Item("Оплата взносов по гаражам", "finance.dues_by_garage", "grid-3x3", "Кто заплатил, кто нет"),
        Item("Финансы за год", "year_report.view", "calendar3", "Доходы и расходы за год", is_chairman),
        Item("Статьи доходов и расходов", "year_report.categories_view", "tags", "Разнесение по статьям", is_chairman),
    )),
    Section("paperwork", "Делопроизводство", "folder2-open", is_board, (
        Item("Должники", "legal_docs.debtors", "exclamation-triangle", "Уведомления, госпошлина, иски",
             lambda: feature_on("debtors")),
        Item("Заказные письма", "postal_letters.list_view", "envelope-paper", "Отправления Почтой России",
             lambda: feature_on("debtors")),
        Item("Судебные участки", "legal_docs.court_sections_list", "briefcase", "Адреса и реквизиты судов",
             lambda: feature_on("debtors")),
        Item("Бланки и шаблоны", "documents.index", "file-earmark-text", "Справки, объявления"),
    )),
    Section("communications", "Коммуникации", "chat-dots", is_board, (
        Item("Почта", "mailbox.inbox", "envelope", "Почтовый ящик правления",
             lambda: section_visible("mailbox"), badge="mailbox"),
        Item("Группы уведомлений", "notification_groups.view", "bell", "Кому какие уведомления приходят"),
    )),
    Section("admin", "Администрирование", "gear", is_admin, (
        Item("Учётные записи", "persons.accounts_list", "person-lock", "Логины и роли",
             lambda: shows("accounts_bank")),
        Item("СМС и мессенджеры", "sms_settings.view", "chat-text", "СМС, Telegram, MAX",
             lambda: shows("messengers")),
        Item("Вход через Яндекс и VK", "external_login.settings_page", "box-arrow-in-right",
             "Внешний вход на сайт", lambda: shows("mail_login")),
        Item("Мастер первоначальной настройки", "setup_wizard.index", "magic", "Пошаговая настройка сайта"),
        Item("Разделы сайта", "features.page", "toggles", "Включить и отключить разделы"),
        Item("Связь на территории", "yadisk_probe.logs", "broadcast",
             "Обмен через Яндекс Диск, логи проверки связи", lambda: feature_on("offline")),
        Item("Состояние сети", "garage_map.net_monitor_page", "router",
             "Кто в сети, сигнал Wi-Fi, время работы", lambda: feature_on("garage_map")),
        Item("Копии настроек сети", "garage_map.net_backups_page", "hdd-network",
             "Ежесуточные копии роутеров и точек доступа", lambda: feature_on("garage_map")),
        Item("Прошивки модулей", "garage_modules.firmware_page", "cpu", "Библиотека прошивок для автоматики гаражей",
             lambda: feature_on("garage_modules")),
        Item("Формат лицевых счетов", "finance.account_format", "123", "Как нумеруются лицевые счета"),
        Item("Сервер", "system_logs.index", "hdd-rack", "Журналы и состояние сервера",
             lambda: shows("equipment")),
    )),
)

_BY_CODE = {section.code: section for section in SECTIONS}
# Адрес страницы, если у пункта есть параметры (url_for по одному эндпоинту их не знает).
_URL_ARGS = {"system_logs.index": {"section": "server"}}


def url_args(item: Item) -> dict:
    return _URL_ARGS.get(item.endpoint, {})


def visible_items(section: Section) -> list[Item]:
    if not section.visible():
        return []
    return [item for item in section.items if item.visible()]


def visible_sections() -> list[tuple[Section, list[Item]]]:
    """Разделы, где человеку есть что показать, — для дропдауна; пустой раздел скрыт."""
    result = []
    for section in SECTIONS:
        items = visible_items(section)
        if items:
            result.append((section, items))
    return result


def current_section_code() -> str | None:
    """Раздел текущей страницы — подсветить его в дропдауне."""
    endpoint = request.endpoint
    if endpoint == "nav_sections.view":
        return (request.view_args or {}).get("code")
    for section in SECTIONS:
        if any(item.endpoint == endpoint for item in section.items):
            return section.code
    return None


@bp.route("/<code>")
@login_required
def view(code):
    section = _BY_CODE.get(code)
    items = visible_items(section) if section else []
    if not items:
        abort(404)
    return render_template("nav_sections/view.html", section=section, items=items, url_args=url_args)
