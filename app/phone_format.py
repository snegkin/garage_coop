"""
Единый вид российских телефонов: «+7 912 345-67-89».

Номер приводится к этому виду и при сохранении (валидаторы Phone.number,
Counterparty.phone, Cooperative.phone в models.py), и при показе
(contact_format.phone_link, фильтр шаблонов «phone») — чтобы старые записи
и снимки (заявления) выглядели так же, как новые.

Переписывается только то, что однозначно российский номер: 11 цифр с 7/8
в начале или 10 цифр без «+» (код города/оператора без восьмёрки), и только
если кроме цифр в строке лишь пробелы, скобки, дефисы, точки и «+». Всё
остальное (короткий местный номер, иностранный, «доб. 12», пояснения)
остаётся как ввели.
"""
import re

_ALLOWED = re.compile(r"^[\d\s+()\-.]+$")
_SPLIT = re.compile(r"[,;]+")


def format_phone(raw: str | None) -> str | None:
    """Один номер в едином виде; нераспознанный — как есть (без краевых пробелов)."""
    if raw is None:
        return None
    text = raw.strip()
    if not text or not _ALLOWED.match(text):
        return text
    digits = re.sub(r"\D", "", text)
    if len(digits) == 11 and digits[0] in "78":
        digits = digits[1:]
    elif len(digits) == 10 and not text.startswith("+"):
        pass
    else:
        return text
    return f"+7 {digits[:3]} {digits[3:6]}-{digits[6:8]}-{digits[8:]}"


def format_phones(raw: str | None) -> str | None:
    """Несколько номеров в одной строке (через запятую/точку с запятой) —
    каждый в едином виде, через «, »."""
    if raw is None:
        return None
    parts = [format_phone(p) for p in _SPLIT.split(raw)]
    return ", ".join(p for p in parts if p)
