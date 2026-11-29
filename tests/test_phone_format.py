"""Единый вид телефонов «+7 912 345-67-89» (app/phone_format.py)."""
import pytest

from app.contact_format import phone_link
from app.models import Counterparty, Phone
from app.phone_format import format_phone, format_phones


@pytest.mark.parametrize("raw, expected", [
    ("+7 912 345 6789", "+7 912 345-67-89"),
    ("+79123456789", "+7 912 345-67-89"),
    ("8 (912) 345-67-89", "+7 912 345-67-89"),
    ("9123456789", "+7 912 345-67-89"),
    (" 8-800-555-35-35 ", "+7 800 555-35-35"),
    # не российский / не распознан — как есть
    ("+380123456789", "+380123456789"),
    ("12-34-56", "12-34-56"),
    ("+7 912 345 67 89 доб. 5", "+7 912 345 67 89 доб. 5"),
])
def test_format_phone(raw, expected):
    assert format_phone(raw) == expected


def test_format_phones_several():
    assert format_phones("+79123456789; 8 912 345 67 80,") == "+7 912 345-67-89, +7 912 345-67-80"


def test_models_store_formatted():
    assert Phone(number="89123456789").number == "+7 912 345-67-89"
    assert Counterparty(name="x", phone="89123456789, 9123456780").phone == "+7 912 345-67-89, +7 912 345-67-80"
    assert Counterparty(name="x", phone=" ").phone is None


def test_phone_link_shows_formatted():
    html = str(phone_link("8 (912) 3456789"))
    assert 'href="tel:89123456789"' in html
    assert ">+7 912 345-67-89<" in html
