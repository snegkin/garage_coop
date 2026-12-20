"""Оплата долга одной суммой: взносы (старые первыми) → электроэнергия → пеня → переплата."""
from decimal import Decimal

from app.accounting import balance
from app.models import AuditLog, Charge, FeeType, Garage, MemberAccount, Payment, PersonalAccount, RoleEnum
from tests.conftest import login, make_garage, make_ownership, make_person, make_user


def _setup(db, role=RoleEnum.CHAIRMAN):
    """Долг 1382: членские 300 (2025) + 500 (2026), целевой 200 (2025), свет 282, пеня 100."""
    garage, person = make_garage(db, number="7"), make_person(db, "Должник Иван Иванович")
    make_ownership(db, garage, person)
    fees = [FeeType(code="membership", name="Членский взнос", type_code="02"),
            FeeType(code="target", name="Целевой взнос", type_code="03"),
            FeeType(code="membership_penalty", name="Пеня", type_code="02", is_penalty=True)]
    power = FeeType(code="electricity", name="Электричество")
    db.add_all([*fees, power, PersonalAccount(garage_id=garage.id, account_number="90070")])
    db.flush()
    accounts = []
    for i, fee in enumerate(fees):
        accounts.append(MemberAccount(person_id=person.id, garage_id=garage.id, fee_type_id=fee.id, account_number=f"700{i}"))
    db.add_all(accounts)
    db.flush()
    for account, year, amount in ((0, 2025, 300), (0, 2026, 500), (1, 2025, 200), (2, 2025, 100)):
        db.add(Charge(account_id=accounts[account].id, fee_type_id=fees[account].id, year=year, amount=Decimal(amount)))
    db.add(Charge(garage_id=garage.id, fee_type_id=power.id, year=2024, amount=Decimal("282")))
    make_user(db, "user", "pass12345", role=role)
    db.commit()
    return person.id, garage.id, [a.id for a in accounts]


def _state(db, gid, aids):
    db.expire_all()
    return [balance(db.get(MemberAccount, a)) for a in aids] + [balance(db.get(Garage, gid))]


def test_order_and_surplus(client, db):
    pid, gid, aids = _setup(db)
    login(client, "user", "pass12345")
    url = f"/finance/persons/{pid}/pay-debt"
    body = client.get(f"/persons/{pid}").get_data(as_text=True)
    assert 'id="debtPaymentModal"' in body and f'data-debt-key="garage-{gid}"' in body

    # 400: сначала 2025 год обоих взносов (500), до 2026 и света дело не доходит
    client.post(url, data={"amount": "400", "date": "2026-12-20"})
    member, target, penalty, power = _state(db, gid, aids)
    assert member + target == Decimal("-600") and member <= -500 and target <= 0
    assert (penalty, power) == (-100, -282)
    # ещё 700: остаток взносов 600, затем 100 на свет; пеня ждёт
    client.post(url, data={"amount": "700", "date": "2026-12-20", "comment": "наличными"})
    assert _state(db, gid, aids) == [0, 0, -100, -182]
    # неверная сумма и дата ничего не пишут
    count = db.query(Payment).count()
    for data in ({"amount": "0", "date": "2026-12-20"}, {"amount": "х", "date": "2026-12-20"}, {"amount": "5", "date": ""}):
        client.post(url, data=data)
    assert db.query(Payment).count() == count
    # 382 при долге 282: свет, пеня и 100 переплатой на членский
    client.post(url, data={"amount": "382", "date": "2026-12-20"})
    assert _state(db, gid, aids) == [100, 0, 0, 0]
    assert sum(p.amount for p in db.query(Payment)) == 400 + 700 + 382
    assert any("всего 700,00" in p.comment and "наличными" in p.comment for p in db.query(Payment))
    assert db.query(AuditLog).filter_by(action="payment.create", entity_type="person", entity_id=pid).count() == 3
    assert 'id="debtPaymentModal"' not in client.get(f"/persons/{pid}").get_data(as_text=True)


def test_forbidden_for_member(client, db):
    pid, _gid, _aids = _setup(db, role=RoleEnum.MEMBER)
    login(client, "user", "pass12345")
    assert client.post(f"/finance/persons/{pid}/pay-debt", data={"amount": "5", "date": "2026-12-20"}).status_code == 403
    assert db.query(Payment).count() == 0
