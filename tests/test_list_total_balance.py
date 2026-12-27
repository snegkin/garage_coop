"""
Списки гаражей и людей: «Баланс» — итог по электроэнергии гаража и лицевым
счетам членов (взносы, налог, пеня), расшифровка по видам — подсказкой.
Раньше в списке гаражей был виден только долг за электроэнергию, а в
списке людей — только по лицевым счетам.
"""
import re
from decimal import Decimal
import datetime as dt

from app.models import Charge, FeeType, MemberAccount, Payment, RoleEnum

from tests.conftest import make_garage, make_ownership, make_person, make_user, login


def _setup(db):
    person = make_person(db, full_name="Должников Пётр")
    garage = make_garage(db, number="172")
    make_ownership(db, garage, person)
    membership = FeeType(code="membership", name="Членский взнос", type_code="2", is_penalty=False, per_garage=True)
    db.add(membership)
    db.flush()
    account = MemberAccount(person_id=person.id, garage_id=garage.id, fee_type_id=membership.id, account_number="20172")
    db.add(account)
    db.flush()
    db.add_all([
        Charge(account_id=account.id, fee_type_id=membership.id, year=2026, amount=Decimal("1000")),
        Charge(account_id=account.id, fee_type_id=membership.id, year=2027, amount=Decimal("1000")),
        Payment(account_id=account.id, date=dt.date(2026, 3, 31), amount=Decimal("1000")),
        Charge(garage_id=garage.id, year=2026, amount=Decimal("300")),
        Payment(garage_id=garage.id, date=dt.date(2026, 5, 1), amount=Decimal("100")),
    ])
    make_user(db, "boardtb", "pass12345", role=RoleEnum.BOARD)
    db.commit()
    return garage, person


def _balance_cell(body, row_marker):
    row = body[body.index(row_marker):]
    row = row[:row.index("</tr>")]
    return re.search(r'<td class="text-(?:danger|success)" data-sort-value="(-?[\d.]+)"', row).group(1), row


def test_garage_list_balance_includes_member_accounts(app, db, client):
    garage, _person = _setup(db)
    login(client, "boardtb", "pass12345")
    body = client.get("/garages/").get_data(as_text=True)
    value, row = _balance_cell(body, 'data-sort-value="172"')
    assert Decimal(value) == Decimal("-1200")
    assert "Членский взнос: -1 000,00 ₽" in row or "Членский взнос: -1000" in row.replace("\u00a0", " ")
    assert "Электроэнергия" in row


def test_person_list_balance_includes_electricity(app, db, client):
    _garage, person = _setup(db)
    login(client, "boardtb", "pass12345")
    body = client.get("/persons/").get_data(as_text=True)
    value, row = _balance_cell(body, "Должников Пётр")
    assert Decimal(value) == Decimal("-1200")
    assert "Электроэнергия" in row and "Членский взнос" in row
