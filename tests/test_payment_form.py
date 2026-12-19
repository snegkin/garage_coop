"""Формы платежа: долг не подставляется в сумму, лишнее уходит в переплату."""
import re
from decimal import Decimal

from app.accounting import balance
from app.models import Charge, FeeType, Garage, MemberAccount, PersonalAccount, RoleEnum
from tests.conftest import login, make_garage, make_ownership, make_person, make_user


def test_debt_is_a_button_and_surplus_is_overpayment(client, db):
    fee = FeeType(code="membership", name="Членский взнос", type_code="02")
    power = FeeType(code="electricity", name="Электричество")
    garage, person = make_garage(db, number="159"), make_person(db, "Владелец Гаража")
    make_ownership(db, garage, person)
    db.add_all([fee, power])
    db.flush()
    account = MemberAccount(person_id=person.id, garage_id=garage.id, fee_type_id=fee.id, account_number="20190")
    db.add_all([account, PersonalAccount(garage_id=garage.id, account_number="90190")])
    db.flush()
    db.add_all([Charge(garage_id=garage.id, fee_type_id=power.id, year=2026, amount=Decimal("286.97")),
                Charge(account_id=account.id, fee_type_id=fee.id, year=2026, amount=Decimal("1000"))])
    make_user(db, "chair", "pass12345", role=RoleEnum.CHAIRMAN)
    db.commit()
    login(client, "chair", "pass12345")
    for url, debt in ((f"/garages/{garage.id}?tab=account", "286.97"), (f"/finance/member-accounts/{account.id}", "1000.00")):
        body = client.get(url).get_data(as_text=True)
        field = re.search(r'<input[^>]*id="paymentAmount"[^>]*>', body).group(0)
        assert "value=" not in field and "required" in field
        assert "весь долг" in body and f"value = '{debt}'" in body

    client.post(f"/garages/{garage.id}/payments/add", data={"date": "2026-12-19", "amount": "2000"})
    db.expire_all()
    assert balance(db.get(Garage, garage.id)) == Decimal("1713.03")
    assert "весь долг" not in client.get(f"/garages/{garage.id}?tab=account").get_data(as_text=True)
