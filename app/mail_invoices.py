"""Счета из почты правления — заводятся сами, без ручного ввода.

Поддержаны Озон (ниже), комплект документов ТНС энерго за месяц
(app/tns_mail.py: расход за электроэнергию и показания общего счётчика) и
УПД Бегета за месяц (app/beget_mail.py: начисление с аванса).

Озон (Ozon для бизнеса): на каждый заказ приходит письмо
«Счет для оплаты заказа № 0161382282-0011 от 26.11.2026» от
mailer@sender.ozon.ru с PDF «Счет-оферта на заказ.pdf» (в письме он помечен
как Excel — формат определяем по содержимому). Из PDF (pdftotext,
poppler-utils) берутся номер и дата заказа, плательщик, товары и «Сумма к
оплате»; у контрагента Озона заводится счёт на оплату (у предоплатного) или
расход, PDF прикладывается документом «Счёт» с номером заказа. Повторное
письмо по тому же заказу ничего не создаёт: признак — документ Озона с этим
номером. Если расход по заказу уже заведён вручную или по выписке (номер
заказа в описании), счёт только прикладывается к нему.

Оплата закрывается позже, при загрузке выписки — по номеру заказа в
назначении платежа (accounting.settle_statement_line). Если часть заказа
оплачена с баланса Озона, по выписке приходит остаток — он тоже идёт на
этот заказ, а недостающее покрывает аванс (переплата прошлых заказов).

Когда заказ получен, Озон присылает «Сопроводительные документы по заказу
№ …» с УПД (PDF, тоже помечен как Excel). УПД прикладывается документом
«УПД» к расходу этого заказа; если счёта не было — расход заводится по УПД.
Товар стороннего продавца (маркетплейс): счёт выставляет Озон, а в УПД —
продавец с другим ИНН. Такая УПД принимается, только если покупатель —
мы, а расход этого заказа уже заведён на ту же сумму; продавец указывается
в названии документа.
Заказ, который не забрали, УПД не получает, а деньги остаются на балансе
Озона: такой расход удаляют в карточке контрагента — оплата станет авансом.

Запуск — из cron вместе с опросом почты (scripts/poll_mailbox.py).
Письма читаются через BODY.PEEK — прочитанными не помечаются.
"""
import datetime as dt
import email
import email.policy
import email.utils
import os
import re
import subprocess
import uuid
from dataclasses import dataclass, field
from decimal import Decimal

from flask import current_app

from . import audit
from . import beget_mail
from . import database
from . import mail_client
from . import mail_rules
from . import tns_mail
from .accounting import reallocate_counterparty_expenses
from .mail_client import MailError
from .models import (
    Cooperative, Counterparty, Document, DocumentType, Expense, ExpenseKind, MailboxSettings, MailProtocol,
)

# Встроенный ИНН Озона; действующий — в правилах (app/mail_rules.py),
# админ может его поменять.
OZON_INN = mail_rules.OZON_INN
ORDER_RE = re.compile(r"(?<![\d-])(\d{10}-\d{4})(?![\d-])")
# Письма за последние дни — старее уже разобраны прошлыми прогонами (и
# первый прогон после выкатки подберёт счета за этот срок).
LOOKBACK_DAYS = 30

_IMAP_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_MONEY = r"(\d[\d\s ]*,\d{2})"


@dataclass
class InvoiceItem:
    name: str
    quantity: Decimal
    total: Decimal


@dataclass
class MailInvoice:
    number: str
    date: dt.date
    amount: Decimal
    seller_inn: str | None = None
    payer_inn: str | None = None
    items: list[InvoiceItem] = field(default_factory=list)

    def description(self) -> str:
        names = []
        for item in self.items:
            qty = f" × {item.quantity.normalize():f}" if item.quantity != 1 else ""
            names.append(f"{item.name}{qty}")
        text = f"Заказ Ozon {self.number}"
        return f"{text}: {'; '.join(names)}" if names else text


def _money(text: str) -> Decimal:
    return Decimal(re.sub(r"[\s ]", "", text).replace(",", "."))


def pdf_text(data: bytes) -> str | None:
    """Текст PDF с сохранением колонок (pdftotext -layout). None — нет
    pdftotext на сервере или PDF не читается."""
    try:
        result = subprocess.run(["pdftotext", "-layout", "-enc", "UTF-8", "-", "-"], input=data,
                                capture_output=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.decode("utf-8", errors="replace")


def _parse_items(lines: list[str]) -> list[InvoiceItem]:
    """Строки таблицы товаров между заголовком «№ Товар …» и «Итого:».
    Строка товара: «1 Название   Тип товара   Цена   Кол-во   Ед.   Сумма»
    (колонки разделены двумя и более пробелами); название и тип переносятся
    на следующие строки — часть левее колонки «Тип» дописывается к названию."""
    items: list[InvoiceItem] = []
    type_col = None
    for line in lines:
        if not line.strip():
            continue
        parts = re.split(r"\s{2,}", line.strip())
        head = re.match(r"(\d+)\s+(.+)", parts[0])
        tail_ok = (len(parts) >= 5 and re.fullmatch(_MONEY, parts[-1]) and re.fullmatch(_MONEY, parts[-4])
                   and re.fullmatch(r"\d+(?:[.,]\d+)?", parts[-3]))
        if head and tail_ok:
            middle = parts[1:-4]
            type_col = line.index(middle[0], line.index(head.group(2)) + len(head.group(2))) if middle else None
            items.append(InvoiceItem(
                name=head.group(2).strip(), quantity=Decimal(parts[-3].replace(",", ".")), total=_money(parts[-1]),
            ))
        elif items:
            continuation = (line[:type_col] if type_col else parts[0]).strip()
            if continuation:
                items[-1].name = f"{items[-1].name} {continuation}"
    return items


def parse_ozon_invoice(text: str) -> MailInvoice | None:
    """Счёт-оферта Озона из текста PDF; None — не он или не разобрать сумму."""
    header = re.search(r"Сч[её]т-Оферта\s*№\s*(\d{10}-\d{4})\s+от\s+(\d{2})\.(\d{2})\.(\d{4})", text, re.IGNORECASE)
    amount = re.search(r"Сумма к оплате:\s*" + _MONEY, text)
    if not header or not amount:
        return None
    seller = re.search(r"ИНН\s+(\d{10,12})", text)
    payer = re.search(r"Плательщик:.*?ИНН\s*(\d{10,12})", text)
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if re.match(r"\s*№\s+Товар", line)), None)
    end = next((i for i, line in enumerate(lines) if "Итого:" in line), None)
    items = _parse_items(lines[start + 1:end]) if start is not None and end is not None and end > start else []
    return MailInvoice(
        number=header.group(1),
        date=dt.date(int(header.group(4)), int(header.group(3)), int(header.group(2))),
        amount=_money(amount.group(1)),
        seller_inn=seller.group(1) if seller else None,
        payer_inn=payer.group(1) if payer else None,
        items=items,
    )


@dataclass
class ClosingDocument:
    """УПД Озона (счёт-фактура и передаточный документ) по заказу."""
    number: str
    date: dt.date
    order: str
    amount: Decimal
    seller_inn: str | None = None
    buyer_inn: str | None = None
    seller_name: str | None = None
    items_text: str = ""

    def as_invoice(self) -> MailInvoice:
        """Для сопоставления с расходом и подбора статьи — как счёт."""
        items = [InvoiceItem(self.items_text, Decimal(1), self.amount)] if self.items_text else []
        return MailInvoice(number=self.order, date=self.date, amount=self.amount,
                           seller_inn=self.seller_inn, payer_inn=self.buyer_inn, items=items)


def _upd_items_text(lines: list[str]) -> str:
    """Названия товаров УПД: колонка «1а» между колонками «1» (№ п/п) и
    «1б». Названия в PDF переносятся на строки выше и ниже строки с
    цифрами — берём весь текст этой колонки до «Всего к оплате»."""
    head = next((i for i, line in enumerate(lines) if re.match(r"\s*A\s+1\s+1а\s+1б\s", line)), None)
    if head is None:
        return ""
    header = lines[head]
    left = re.search(r"A\s+1(?=\s)", header).end()
    right = header.index("1б")
    parts = []
    for line in lines[head + 1:]:
        if "Всего к оплате" in line:
            break
        for match in re.finditer(r"\S+(?: \S+)*", line):
            if left < match.start() < right:
                text = match.group(0)
                if not re.fullmatch(r"[\d\s,.—-]*", text):
                    parts.append(text)
    return re.sub(r"\s*/$", "", " ".join(parts)).strip()


def parse_ozon_closing(text: str) -> ClosingDocument | None:
    """УПД Озона из текста PDF; None — не он или без заказа/суммы."""
    header = re.search(r"Сч[её]т-фактура\s*№\s*(\S+)\s+от\s+(\d{2})\.(\d{2})\.(\d{4})", text, re.IGNORECASE)
    order = (re.search(r"Сч[её]т-Оферта\s*№\s*(\d{10}-\d{4})", text, re.IGNORECASE)
             or re.search(r"номер заказа:\s*(\d{10}-\d{4})", text, re.IGNORECASE))
    # «Всего к оплате  459,84  101,16  561,00»: без НДС, НДС, с НДС —
    # последняя колонка (колонки разделены двумя и более пробелами).
    total_line = next((line for line in text.splitlines() if "Всего к оплате" in line), "")
    total = re.split(r"\s{2,}", total_line.strip())[-1] if total_line else ""
    if not header or not order or not re.fullmatch(_MONEY, total):
        return None
    seller = re.search(r"ИНН/КПП продавца\s+(\d{10,12})", text)
    seller_name = re.search(r"^.*?\bПродавец[ \t]{2,}(\S.*?)(?:[ \t]{2,}.*)?$", text, re.MULTILINE)
    buyer = re.search(r"ИНН/КПП покупателя\s+(\d{10,12})", text)
    return ClosingDocument(
        number=header.group(1),
        date=dt.date(int(header.group(4)), int(header.group(3)), int(header.group(2))),
        order=order.group(1),
        amount=_money(total),
        seller_inn=seller.group(1) if seller else None,
        buyer_inn=buyer.group(1) if buyer else None,
        seller_name=seller_name.group(1) if seller_name else None,
        items_text=_upd_items_text(text.splitlines()),
    )


def pdf_attachments(raw: bytes) -> list[bytes]:
    """Вложения письма, которые по содержимому — PDF (Озон помечает свой
    PDF как xlsx, поэтому смотрим на сигнатуру, а не на тип)."""
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    found = []
    for part in msg.walk():
        if part.is_multipart():
            continue
        payload = part.get_payload(decode=True)
        if payload and payload.lstrip()[:5] == b"%PDF-":
            found.append(payload)
    return found


def _ozon_inn(source: str = mail_rules.OZON_INVOICE) -> str:
    return mail_rules.rules()[source].counterparty_inn or OZON_INN


def _ozon_counterparty(inn: str | None = None) -> Counterparty:
    inn = inn or _ozon_inn()
    cp = database.db_session.query(Counterparty).filter(Counterparty.inn == inn).first()
    if cp is None:
        cp = Counterparty(name='ООО "ИНТЕРНЕТ РЕШЕНИЯ" (Ozon)', inn=inn, category="маркет", prepaid=True)
        database.db_session.add(cp)
        database.db_session.flush()
        audit.record("counterparty.create", f"Добавлен контрагент: {cp.name} (по счёту из почты)",
                     entity_type="counterparty", entity_id=cp.id)
    return cp


def _existing_document(counterparty: Counterparty, number: str) -> Document | None:
    return (database.db_session.query(Document)
            .filter(Document.counterparty_id == counterparty.id, Document.number == number,
                    Document.doc_type == DocumentType.INVOICE)
            .first())


def _save_pdf(data: bytes) -> str:
    stored = f"{uuid.uuid4().hex}.pdf"
    with open(os.path.join(current_app.config["UPLOAD_FOLDER"], stored), "wb") as f:
        f.write(data)
    return stored


def _category(invoice: MailInvoice) -> str:
    # Только названия товаров: «Тип товара» Озона («Электроника и
    # электротовары» у картриджа) увёл бы в «Электрику».
    from .year_report import category_rules
    rules = category_rules()
    return rules.by_keywords(" ".join(item.name for item in invoice.items)) or rules.default


def _norm(text: str | None) -> str:
    return re.sub(r"[^0-9a-zа-яё]+", "", (text or "").lower())


def _same_order(expense: Expense, invoice: MailInvoice) -> bool:
    """Расход по этому заказу, заведённый раньше письма: номер заказа в
    описании или в назначении платежа, которым он заведён по выписке
    (booked_payment), либо та же сумма, дата рядом и название товара в
    описании (внесён вручную из личного кабинета Озона)."""
    if invoice.number in (expense.description or ""):
        return True
    payment = expense.booked_payment
    if payment is not None and invoice.number in (payment.comment or ""):
        return True
    if expense.amount != invoice.amount or abs((expense.date - invoice.date).days) > 10 or not invoice.items:
        return False
    first = _norm(invoice.items[0].name)[:25]
    return bool(first) and first in _norm(expense.description)


def import_ozon_invoice(invoice: MailInvoice, pdf: bytes) -> str | None:
    """Заводит счёт (или прикладывает его к уже заведённому по заказу
    расходу). Возвращает строку для лога; None — уже был. Без commit."""
    counterparty = _ozon_counterparty()
    if _existing_document(counterparty, invoice.number) is not None:
        return None
    coop = database.db_session.query(Cooperative).first()
    if coop is not None and coop.inn and invoice.payer_inn and invoice.payer_inn != coop.inn:
        return f"Счёт Ozon {invoice.number}: плательщик ИНН {invoice.payer_inn} — не наш, пропущен"

    expense = next((e for e in counterparty.expenses
                    if not any(d.doc_type == DocumentType.INVOICE for d in e.documents)
                    and _same_order(e, invoice)), None)
    created = expense is None
    if created:
        expense = Expense(
            counterparty_id=counterparty.id, date=invoice.date, amount=invoice.amount,
            category=_category(invoice), description=invoice.description()[:500],
            kind=ExpenseKind.INVOICE if counterparty.prepaid else ExpenseKind.CHARGE,
        )
        database.db_session.add(expense)
        database.db_session.flush()
    database.db_session.add(Document(
        doc_type=DocumentType.INVOICE, number=invoice.number, date=invoice.date,
        title=f"Счёт-оферта № {invoice.number}", file_path=_save_pdf(pdf), file_name=f"ozon-{invoice.number}.pdf",
        counterparty_id=counterparty.id, expense_id=expense.id, is_internal=True,
    ))
    database.db_session.flush()
    if created:
        reallocate_counterparty_expenses(counterparty)
        audit.record(
            "expense.create", entity_type="counterparty", entity_id=counterparty.id,
            summary=f"Счёт Ozon № {invoice.number} {audit.format_amount(invoice.amount)} от "
                    f"{audit.format_date(invoice.date)} — заведён из письма",
        )
        return f"Счёт Ozon {invoice.number} на {invoice.amount} ₽ заведён ({expense.category})"
    return f"Счёт Ozon {invoice.number} приложен к уже заведённому расходу #{expense.id}"


def _order_expense(counterparty: Counterparty, order: str) -> Expense | None:
    """Расход заказа: к нему приложен счёт-оферта с этим номером или номер
    заказа — в описании."""
    invoice_doc = _existing_document(counterparty, order)
    if invoice_doc is not None and invoice_doc.expense is not None:
        return invoice_doc.expense
    return next((e for e in counterparty.expenses if ORDER_RE.search(e.description or "")
                 and order in ORDER_RE.findall(e.description or "")), None)


def _has_utd(expense: Expense | None) -> bool:
    return expense is not None and any(d.doc_type == DocumentType.UTD for d in expense.documents)


def _has_closing(counterparty: Counterparty, order: str) -> bool:
    """УПД по заказу уже есть: приложен из письма (номер заказа в названии
    документа) или вручную к расходу заказа."""
    found = (database.db_session.query(Document.id)
             .filter(Document.counterparty_id == counterparty.id, Document.doc_type == DocumentType.UTD,
                     Document.title.contains(order))
             .first())
    if found is not None:
        return True
    expense = _order_expense(counterparty, order)
    return _has_utd(expense) and (expense.kind == ExpenseKind.CHARGE or not counterparty.prepaid)


def _other_seller_problem(upd: ClosingDocument) -> str | None:
    """Почему нельзя принять УПД стороннего продавца; None — можно: расход
    заказа заведён по счёту Озона, сумма и покупатель сходятся."""
    coop = database.db_session.query(Cooperative).first()
    if coop is None or not coop.inn or upd.buyer_inn != coop.inn:
        return f"покупатель ИНН {upd.buyer_inn or 'не указан'} — не наш"
    expense = _order_expense(_ozon_counterparty(_ozon_inn(mail_rules.OZON_CLOSING)), upd.order)
    if expense is None:
        return "расход по заказу не заведён"
    if expense.amount != upd.amount:
        return f"в УПД {upd.amount} ₽, в расходе {expense.amount} ₽"
    return None


def import_ozon_closing(upd: ClosingDocument, pdf: bytes) -> str | None:
    """Прикладывает УПД к расходу заказа; без счёта — заводит расход по УПД.
    Возвращает строку для лога; None — уже был. Без commit."""
    counterparty = _ozon_counterparty(_ozon_inn(mail_rules.OZON_CLOSING))
    if _has_closing(counterparty, upd.order):
        return None
    coop = database.db_session.query(Cooperative).first()
    if coop is not None and coop.inn and upd.buyer_inn and upd.buyer_inn != coop.inn:
        return f"УПД Ozon по заказу {upd.order}: покупатель ИНН {upd.buyer_inn} — не наш, пропущен"

    as_invoice = upd.as_invoice()
    # Расход по УПД — начисление (CHARGE). У предоплатного контрагента
    # счёт (INVOICE) — это оплата, а начисление гасится авансом и
    # заводится отдельно, если его ещё нет.
    expense = _order_expense(counterparty, upd.order)
    if expense is not None and expense.kind != ExpenseKind.CHARGE:
        expense = None
    if expense is None:
        expense = next((e for e in counterparty.expenses
                        if e.kind == ExpenseKind.CHARGE and _same_order(e, as_invoice)), None)
    if _has_utd(expense):
        return None  # УПД к этому заказу уже приложен вручную
    created = expense is None
    if created:
        expense = Expense(
            counterparty_id=counterparty.id, date=upd.date, amount=upd.amount, category=_category(as_invoice),
            description=as_invoice.description()[:500], kind=ExpenseKind.CHARGE,
        )
        database.db_session.add(expense)
        database.db_session.flush()
    title = f"УПД № {upd.number} по заказу {upd.order}"
    if upd.seller_inn and upd.seller_inn != counterparty.inn:
        title += f", продавец {upd.seller_name or 'ИНН ' + upd.seller_inn}"
    database.db_session.add(Document(
        doc_type=DocumentType.UTD, number=upd.number, date=upd.date,
        title=title[:255], file_path=_save_pdf(pdf),
        file_name=f"ozon-upd-{upd.order}.pdf", counterparty_id=counterparty.id, expense_id=expense.id,
        is_internal=True,
    ))
    database.db_session.flush()
    if created:
        reallocate_counterparty_expenses(counterparty)
        audit.record(
            "expense.create", entity_type="counterparty", entity_id=counterparty.id,
            summary=f"Заказ Ozon № {upd.order} {audit.format_amount(upd.amount)} по УПД № {upd.number} от "
                    f"{audit.format_date(upd.date)} — заведён из письма",
        )
        return f"УПД Ozon {upd.number} по заказу {upd.order}: заведён расход на {upd.amount} ₽"
    note = "" if expense.amount == upd.amount else f" (в УПД {upd.amount} ₽, в расходе {expense.amount} ₽)"
    return f"УПД Ozon {upd.number} приложен к заказу {upd.order}{note}"


def _imap_since(days: int) -> str:
    d = dt.date.today() - dt.timedelta(days=days)
    return f"{d.day:02d}-{_IMAP_MONTHS[d.month - 1]}-{d.year}"


INVOICE, CLOSING, TNS, BEGET = "invoice", "closing", "tns", "beget"


_KIND_BY_SOURCE = {mail_rules.OZON_INVOICE: INVOICE, mail_rules.OZON_CLOSING: CLOSING, mail_rules.TNS: TNS,
                   mail_rules.BEGET: BEGET}


def _imap_from(domains: list[str]) -> str:
    """FROM по любому из доменов: OR FROM a OR FROM b FROM c."""
    keys = [f'FROM "{d}"' for d in domains]
    criterion = keys[-1]
    for key in reversed(keys[:-1]):
        criterion = f"OR {key} {criterion}"
    return criterion


def _subject_key(kind: str, subject: str | None, sent: dt.datetime | None = None):
    """Номер заказа Озона или (год, месяц) комплекта ТНС из темы; у Бегета
    — (год, месяц) документов по дате письма (может быть None — тогда
    письмо всё равно разбирается, повтор отсекается по номерам УПД)."""
    if kind == TNS:
        return tns_mail.subject_period(subject)
    if kind == BEGET:
        return beget_mail.letter_period(sent) or ()
    match = ORDER_RE.search(subject or "")
    return match.group(1) if match else None


def _classify(active, sender, subject, sent):
    """(вид, ключ) письма по правилам; None — не наше."""
    for rule in active:
        if not mail_rules.matches(rule, sender, subject):
            continue
        kind = _KIND_BY_SOURCE[rule.source]
        key = _subject_key(kind, subject, sent)
        if key is not None:
            return kind, key
    return None


def _candidate_messages(client, settings: MailboxSettings, days: int = LOOKBACK_DAYS) -> list:
    """Письма Озона, ТНС и Бегета за days дней по правилам
    (app/mail_rules.py): (uid, INVOICE|CLOSING|TNS|BEGET, ключ — номер
    заказа Озона или (год, месяц) комплекта ТНС / УПД Бегета)."""
    active = [rule for rule in mail_rules.rules().values() if rule.enabled]
    if not active:
        return []
    if settings.incoming_protocol == MailProtocol.IMAP:
        domains = sorted({rule.sender_domain for rule in active})
        uids = client.search_uids(f"{_imap_from(domains)} SINCE {_imap_since(days)}")
        summaries = client.message_summaries(sorted(uids, key=int))
    else:
        summaries = client.list_messages(page=1, page_size=200).messages
        since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
        summaries = [m for m in summaries if m.date is None or m.date >= since]
    result = []
    for m in summaries:
        found = _classify(active, m.from_addr, m.subject, m.date)
        if found is not None:
            result.append((m.uid, *found))
    # Счета раньше УПД: УПД должен найти расход, заведённый по счёту.
    # Комплекты ТНС — по месяцам: показания идут по порядку.
    result.sort(key=lambda item: (item[1] != INVOICE, item[2] if item[1] in (TNS, BEGET) else ()))
    return result


def _parse_message(client, uid, kind):
    """(документ, PDF) из первого читаемого PDF письма; (None, None) — нет."""
    parser = {INVOICE: parse_ozon_invoice, CLOSING: parse_ozon_closing, TNS: tns_mail.parse_tns_bill,
              BEGET: beget_mail.parse_beget_upd}[kind]
    for data in pdf_attachments(client.get_raw(uid)):
        text = pdf_text(data)
        parsed = parser(text) if text else None
        if parsed is not None:
            return parsed, data
    return None, None


def _import_tns_message(client, uid, period) -> str | None:
    """Комплект ТНС за (год, месяц); None — уже разобран."""
    from .accounting import get_electricity_settings
    year, month = period
    if tns_mail.has_period_document(get_electricity_settings().supplier, year, month):
        return None
    bill, pdf = _parse_message(client, uid, TNS)
    if bill is None:
        return f"ТНС за {month}.{year}: не удалось прочитать счёт в PDF"
    inn = mail_rules.rules()[mail_rules.TNS].counterparty_inn
    if inn and bill.seller_inn != inn:
        return f"ТНС за {month}.{year}: ИНН продавца {bill.seller_inn}, в правиле {inn} — пропущен"
    result = tns_mail.import_tns_bill(bill, pdf, _save_pdf)
    database.db_session.commit()
    return result


def _import_beget_message(client, uid, period) -> str | None:
    """УПД Бегета из одного письма; None — уже заведены."""
    inn = mail_rules.rules()[mail_rules.BEGET].counterparty_inn or beget_mail.BEGET_INN
    if beget_mail.has_period_documents(beget_mail.beget_counterparty(inn), period or None):
        return None
    found, unreadable = [], 0
    for data in pdf_attachments(client.get_raw(uid)):
        text = pdf_text(data)
        upd = beget_mail.parse_beget_upd(text) if text else None
        if upd is None:
            unreadable += 1
        elif upd.seller_inn and upd.seller_inn != inn:
            return f"Бегет: УПД № {upd.number} — ИНН продавца {upd.seller_inn}, в правиле {inn}, пропущен"
        else:
            found.append((upd, data))
    if not found:
        return "Бегет: не удалось прочитать УПД в PDF" if unreadable else None
    result = beget_mail.import_beget_upds(found, inn, _save_pdf)
    database.db_session.commit()
    if unreadable:
        result = f"{result or 'Бегет: УПД уже заведены'}; ещё {unreadable} PDF не прочитано"
    return result


def _import_ozon_message(client, uid, kind, number) -> str | None:
    """Счёт или УПД Озона из одного письма; None — уже заведён."""
    ozon_inn = _ozon_inn(mail_rules.OZON_INVOICE if kind == INVOICE else mail_rules.OZON_CLOSING)
    counterparty = database.db_session.query(Counterparty).filter(
        Counterparty.inn == _ozon_inn(mail_rules.OZON_INVOICE)).first()
    if counterparty is not None and (
            _existing_document(counterparty, number) is not None if kind == INVOICE
            else _has_closing(counterparty, number)):
        return None
    label = "Счёт" if kind == INVOICE else "УПД"
    parsed, pdf = _parse_message(client, uid, kind)
    if parsed is None:
        return f"{label} Ozon {number}: не удалось прочитать PDF"
    if parsed.seller_inn and parsed.seller_inn != ozon_inn:
        problem = "" if kind == INVOICE else _other_seller_problem(parsed)
        if problem is not None:
            return (f"{label} Ozon {number}: ИНН продавца {parsed.seller_inn}, пропущен"
                    + (f" — {problem}" if problem else ""))
    result = import_ozon_invoice(parsed, pdf) if kind == INVOICE else import_ozon_closing(parsed, pdf)
    database.db_session.commit()
    return result


_IMPORTERS = {INVOICE: _import_ozon_message, CLOSING: _import_ozon_message, TNS: _import_tns_message,
              BEGET: _import_beget_message}


def _import_message(client, uid, kind, key) -> str | None:
    importer = _IMPORTERS[kind]
    return importer(client, uid, kind, key) if importer is _import_ozon_message else importer(client, uid, key)


def import_mail_invoices(days: int = LOOKBACK_DAYS) -> str:
    """Проход по почте правления — для cron (scripts/poll_mailbox.py).
    days — за сколько дней смотреть письма (больше — разовый догон после
    выкатки). Исключений не поднимает: возвращает строку для лога."""
    settings = database.db_session.query(MailboxSettings).first()
    if settings is None or not (settings.incoming_host and settings.username and settings.password_encrypted):
        return "Счета из почты: почта не настроена."
    log = []
    try:
        with mail_client.get_incoming_client(settings) as client:
            for uid, kind, key in _candidate_messages(client, settings, days):
                result = _import_message(client, uid, kind, key)
                if result:
                    log.append(result)
    except MailError as exc:
        database.db_session.rollback()
        return f"Счета из почты: ошибка почты — {exc}"
    except Exception as exc:  # cron не должен падать из-за одного письма
        database.db_session.rollback()
        current_app.logger.exception("Сбой разбора счетов из почты")
        return f"Счета из почты: сбой — {exc!r}"
    return "Счета из почты: " + ("; ".join(log) if log else "новых нет.")


class _RawMessage:
    """Письмо из файла вместо почтового ящика — для _import_message."""

    def __init__(self, raw: bytes):
        self.raw = raw

    def get_raw(self, uid):
        return self.raw


def import_eml(raw: bytes, file_name: str = "") -> tuple[bool, str]:
    """Письмо из файла .eml (бэкап, пересланное, удалённое с сервера) —
    тот же разбор, что и при опросе почты, без ограничения по давности.
    (разобрано ли, строка результата). Без исключений."""
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    try:
        sender = email.utils.parseaddr(str(msg["From"] or ""))[1]
        subject = str(msg["Subject"] or "")
        sent = email.utils.parsedate_to_datetime(msg["Date"]) if msg["Date"] else None
    except (TypeError, ValueError, IndexError):
        return False, f"{file_name}: не читается как письмо (.eml)"
    active = [rule for rule in mail_rules.rules().values() if rule.enabled]
    found = _classify(active, sender, subject, sent)
    if found is None:
        return False, f"{file_name}: не письмо со счётом по правилам ({sender or 'без отправителя'}, «{subject}»)"
    kind, key = found
    try:
        result = _import_message(_RawMessage(raw), None, kind, key)
    except Exception as exc:
        database.db_session.rollback()
        current_app.logger.exception("Сбой разбора письма из файла")
        return False, f"{file_name}: сбой — {exc!r}"
    return True, result or f"{file_name}: уже разобрано раньше"
