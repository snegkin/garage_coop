"""Фильтр видов взноса в отчётах; электроэнергия — счёт гаража по владельцам, по их долям."""
import datetime as dt
from decimal import Decimal

from app.accounting import reallocate_garage_charges
from app.finance import _collection_progress, _dues_by_garage, _electricity_by_owner, account_stats_now
from app.models import Charge, FeeType, MemberAccount, Payment, RoleEnum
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
    stats = account_stats_now(fees={"electricity"})["by_type"][0]
    assert stats["count"] == 3 and stats["total_debt"] == -350

    assert _collection_progress(None, 2025) is None
    progress = _collection_progress(None, 2025, fees={"electricity"})
    assert progress["total"]["charged"] == 450 and progress["total"]["collected"] == 100
    assert progress["points"][1] == {"date": "2025-05-01", "rate": 22.2}
    assert {a["person"]: a["debt"] for a in progress["by_type"][0]["accounts"]} == {
        "Первый Владелец": 225, "Второй Владелец": 75, "Собственник не указан": 50}

    assert _dues_by_garage(2025)["fee_types"] == []
    total = {r["garage"].number: r["total"]["debt"] for r in _dues_by_garage(2025, fees={"electricity"})["rows"]}
    assert total == {"801": 300, "802": 50}
    # гаражи старшего
    assert len(_electricity_by_owner({empty.id})) == 1


def test_pages(client, db):
    _setup(db)
    login(client, "chair", "pass12345")
    for url in ("/finance/member-accounts/stats", "/finance/member-accounts/stats/print", "/finance/dues-by-garage"):
        for query in ("", "?fees=electricity"):
            body = client.get(url + query).get_data(as_text=True)
            assert "Второй Владелец" in body and "Первый Владелец" in body
        assert url.endswith("garage") or "Второй Владелец" not in client.get(url + "?fees=").get_data(as_text=True)
    data = client.get("/finance/member-accounts/collection-progress?fees=electricity&year=2025").get_json()
    assert data["total"]["charged"] == 450
    assert client.get("/finance/member-accounts/collection-progress?fees=&year=2025").status_code == 404


def test_fee_type_filter(client, db):
    shared, _empty = _setup(db)
    person_id = shared.ownerships[0].person_id
    ids = {}
    for i, (code, name, penalty) in enumerate((("membership", "Членский взнос", False), ("target", "Целевой взнос", False),
                                               ("membership_penalty", "Пеня членская", True), ("unused", "Без движения", False))):
        fee = FeeType(code=code, name=name, is_penalty=penalty)
        db.add(fee)
        db.flush()
        ids[code] = fee.id
        account = MemberAccount(person_id=person_id, garage_id=shared.id, fee_type_id=fee.id, account_number=f"88{i}")
        db.add(account)
        db.flush()
        if code != "unused":
            db.add(Charge(account_id=account.id, year=2025, amount=Decimal("10")))
    db.commit()
    m = ids["membership"]
    assert [s["name"] for s in account_stats_now(fees={m})["by_type"]] == ["Членский взнос"]
    assert _collection_progress(None, 2025, fees={m, ids["target"]})["total"]["charged"] == 20
    assert _collection_progress(None, 2025, fees={m, "electricity"})["total"]["charged"] == 460
    assert [ft.name for ft in _dues_by_garage(2025, fees={m, "electricity"})["fee_types"]][0] == "Членский взнос"
    assert _collection_progress(None, 2025, fees=set()) is None

    login(client, "chair", "pass12345")
    body = client.get("/finance/member-accounts/stats").get_data(as_text=True)
    # галочки — только у видов с начислениями или платежами; по умолчанию отмечены все
    assert f'value="{m}" checked' in body and 'value="electricity" checked' in body
    assert "Пеня членская" in body and "Без движения" not in body.split('id="feeFilter"')[1].split("<script>")[0]
    for url in ("/finance/member-accounts/stats", "/finance/member-accounts/stats/print", "/finance/dues-by-garage"):
        for value in (str(m), "", "мусор,0", f"{m},electricity"):
            assert client.get(url, query_string={"fees": value}).status_code == 200
    dues = client.get(f"/finance/dues-by-garage?fees={m}&year=2025").get_data(as_text=True)
    table = dues.split('id="duesTable"')[1]
    assert "Членский взнос" in table and "Целевой взнос" not in table
    assert "Пеня членская" not in dues
