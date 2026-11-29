"""«+ Счёт» на карточке человека — вместо общего списка лицевых счетов."""
from app.models import RoleEnum, FeeType, MemberAccount
from tests.conftest import make_person, make_garage, make_ownership, make_user, login


def test_person_card_creates_member_account(app, db, client):
    person = make_person(db, full_name="Счётов Сергей Сергеевич")
    garage = make_garage(db, number="410")
    make_ownership(db, garage, person)
    fee = FeeType(code="target_410", name="Целевой взнос", type_code="7")
    db.add(fee)
    make_user(db, "board_acc1", "pass12345", role=RoleEnum.BOARD)
    db.commit()
    login(client, "board_acc1", "pass12345")

    html = client.get(f"/persons/{person.id}").get_data(as_text=True)
    assert 'id="createMemberAccountModal"' in html
    assert "Целевой взнос" in html

    resp = client.post("/finance/member-accounts/new", data={
        "person_id": person.id, "garage_id": garage.id, "fee_type_id": fee.id, "account_number": "",
    })
    assert resp.status_code == 302
    acc = db.query(MemberAccount).filter_by(person_id=person.id, fee_type_id=fee.id).one()
    assert resp.headers["Location"].endswith(f"/finance/member-accounts/{acc.id}")

    # Удаление счёта возвращает на карточку человека.
    resp = client.post(f"/finance/member-accounts/{acc.id}/delete")
    assert resp.headers["Location"].endswith(f"/persons/{person.id}")
