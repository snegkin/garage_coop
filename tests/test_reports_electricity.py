"""Галочка «Электроэнергия» в отчётах по взносам: счёт гаража — по владельцам, по их долям."""
import datetime as dt
from decimal import Decimal

from app.accounting import reallocate_garage_charges
from app.finance import _collection_progress, _dues_by_garage, _electricity_by_owner, account_stats_now
from app.models import Charge, Payment, RoleEnum
from tests.conftest import login, make_garage, make_ownership, make_person, make_user


def _setup(db):
    shared, empty = make_garage(db, number="801"), make_garage(db, number="802")
    first, second = make_person(db, "Первый Владелец"), make_person(db, "Второй Владелец")
    make_ownership(db, shared, first, share="0.75")
    make_ownership(db, shared, second, share="0.25")
    db.add_all([
        Charge(garage_id=shared.id, year=2025, amount=Decimal("400")),
        Payment(garage_id=shared.id, date=dt.date(2025, 5, 1), amount=Decimal("100")),
        Charge(garage_id=empty.id, year=2025, amount=Decimal("50")),
    ])
    db.flush()
    for garage in (shared, empty):
        reallocate_garage_charges(garage)
    make_user(db, "chair", "pass12345", role=RoleEnum.CHAIRMAN)
    db.commit()
    return shared, empty


def test_split_by_shares(app, db):
    shared, empty = _setup(db)
    rows = {r["label"]["person"]: (r["charged"], r["paid"]) for r in _electricity_by_owner()}
    assert rows == {"Первый Владелец": (300, 75), "Второй Владелец": (100, 25), "Собственник не указан": (50, 0)}

    assert account_stats_now()["by_type"] == []
    stats = account_stats_now(electricity=True)["by_type"][0]
    assert stats["count"] == 3 and stats["total_debt"] == -350

    assert _collection_progress(None, 2025) is None
    progress = _collection_progress(None, 2025, electricity=True)
    assert progress["total"]["charged"] == 450 and progress["total"]["collected"] == 100
    assert progress["points"][1] == {"date": "2025-05-01", "rate": 22.2}
    assert {a["person"]: a["debt"] for a in progress["by_type"][0]["accounts"]} == {
        "Первый Владелец": 225, "Второй Владелец": 75, "Собственник не указан": 50}

    assert _dues_by_garage(2025)["fee_types"] == []
    total = {r["garage"].number: r["total"]["debt"] for r in _dues_by_garage(2025, electricity=True)["rows"]}
    assert total == {"801": 300, "802": 50}
    # гаражи старшего
    assert len(_electricity_by_owner({empty.id})) == 1


def test_pages_off_by_default(client, db):
    _setup(db)
    login(client, "chair", "pass12345")
    for url in ("/finance/member-accounts/stats", "/finance/member-accounts/stats/print", "/finance/dues-by-garage"):
        assert "Второй Владелец" not in client.get(url).get_data(as_text=True) or url.endswith("garage")
        body = client.get(url + "?electricity=1").get_data(as_text=True)
        assert "Второй Владелец" in body and "Первый Владелец" in body
    data = client.get("/finance/member-accounts/collection-progress?electricity=1&year=2025").get_json()
    assert data["total"]["charged"] == 450
    assert client.get("/finance/member-accounts/collection-progress?year=2025").status_code == 404
