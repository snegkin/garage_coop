"""Правила разбора писем со счетами (app/mail_invoices.py, app/tns_mail.py,
app/beget_mail.py).

Админ может на странице «Почта → Разбор писем» (mailbox.import_rules)
выключить вид писем, поменять домен отправителя, слова темы и ИНН
контрагента — на случай, если Озон или ТНС сменят адрес рассылки или
название письма. Пустое поле — встроенное значение (DEFAULTS).

Сам разбор PDF здесь не настраивается: поменяется вёрстка счёта — правит
программист (в лог пишется «не удалось прочитать … PDF»).

Номер заказа Озона и месяц комплекта ТНС берутся из темы по-прежнему
кодом (номер вида 0161382282-0011, «за октябрь 2026») — в теме они должны
остаться, иначе письмо пропускается.
"""
import re
from dataclasses import dataclass

from . import database
from .models import MailImportRule

OZON_INN = "7704217370"
BEGET_INN = "7801451618"

OZON_INVOICE, OZON_CLOSING, TNS, BEGET = "ozon_invoice", "ozon_closing", "tns", "beget"


@dataclass(frozen=True)
class Rule:
    source: str
    label: str
    hint: str
    enabled: bool
    sender_domain: str
    subject_contains: str
    counterparty_inn: str | None  # None — любой (ТНС: ИНН берётся из счёта)


DEFAULTS = {
    OZON_INVOICE: Rule(
        OZON_INVOICE, "Озон — счёт на оплату заказа",
        "Заводит счёт (или расход) у контрагента с этим ИНН и прикладывает счёт-оферту.",
        True, "ozon.ru", "Счет для оплаты заказа", OZON_INN),
    OZON_CLOSING: Rule(
        OZON_CLOSING, "Озон — сопроводительные документы (УПД)",
        "Прикладывает УПД к расходу заказа; без счёта заводит расход по УПД.",
        True, "ozon.ru", "Сопроводительные документы по заказу", OZON_INN),
    TNS: Rule(
        TNS, "ТНС энерго — комплект документов за месяц",
        "Заводит расход за электроэнергию и показания общего счётчика, срок оплаты — под колокольчик. "
        "ИНН пустой — подходит любой продавец из счёта.",
        True, "tns-e.ru", "Комплект документов", None),
    BEGET: Rule(
        BEGET, "Бегет — расчётные документы за месяц",
        "Заводит начисление по УПД и прикладывает их; списывается с аванса. "
        "У контрагента должна быть включена «Предоплата».",
        True, "beget.ru", "Расчетные документы", BEGET_INN),
}

# Латинские буквы, похожие на русские: Бегет пишет в теме «Pасчетные» с
# латинской P. Приводятся к русским и в теме, и в правиле.
_LOOKALIKES = str.maketrans("aceopxyk", "асеорхук")


def normalize(text: str | None) -> str:
    text = (text or "").lower().replace("ё", "е").translate(_LOOKALIKES)
    return re.sub(r"\s+", " ", text).strip()


def clean_domain(value: str | None) -> str:
    """«@Ozon.ru», «mailer@sender.ozon.ru» → «ozon.ru»/«sender.ozon.ru»."""
    value = (value or "").strip().lower()
    return value.rsplit("@", 1)[-1].strip(". ")


def valid_domain(value: str) -> bool:
    return bool(re.fullmatch(r"[a-z0-9а-яё-]+(\.[a-z0-9а-яё-]+)+", value))


def rules() -> dict[str, Rule]:
    """Действующие правила: встроенные с правками админа поверх."""
    rows = {r.source: r for r in database.db_session.query(MailImportRule).all()}
    result = {}
    for source, default in DEFAULTS.items():
        row = rows.get(source)
        if row is None:
            result[source] = default
            continue
        result[source] = Rule(
            source, default.label, default.hint, bool(row.enabled),
            clean_domain(row.sender_domain) or default.sender_domain,
            (row.subject_contains or "").strip() or default.subject_contains,
            (row.counterparty_inn or "").strip() or default.counterparty_inn,
        )
    return result


def from_domain(sender: str | None, domain: str) -> bool:
    sender = (sender or "").lower()
    return sender.endswith("@" + domain) or sender.endswith("." + domain)


def matches(rule: Rule, sender: str | None, subject: str | None) -> bool:
    return (rule.enabled and from_domain(sender, rule.sender_domain)
            and normalize(rule.subject_contains) in normalize(subject))
