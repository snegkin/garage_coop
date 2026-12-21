"""Правила начисления взносов (app/charge_rules.py): группы гаражей и исключения с причиной."""
from alembic import command
from alembic.config import Config as AlembicConfig
import sqlalchemy as sa
import pytest

from app.accounting import fee_exclusion_reason
from app.charge_rules import parse_garage_spec
from app.models import AuditLog, ElectricityMeter, FeeType, Garage, RoleEnum
from tests.conftest import login, make_garage, make_user


def _setup(db, client, role=RoleEnum.CHAIRMAN):
    fees = [FeeType(code="membership", name="Членский взнос", type_code="2"),
            FeeType(code="land_tax", name="Земельный налог", type_code="1")]
    db.add_all(fees)
    garages = {n: make_garage(db, number=n) for n in ("1", "2", "3", "4", "5")}
    db.add(ElectricityMeter(garage_id=garages["1"].id, meter_number="m1"))
    garages["3"].outside_territory = garages["4"].abandoned = garages["5"].power_off = True
    make_user(db, "chair", "pass12345", role=role)
    db.commit()
    login(client, "chair", "pass12345")
    return fees, garages


def _charged(db, fee):
    db.expire_all()
    return [x.number for x in db.query(Garage).order_by(Garage.number) if fee_exclusion_reason(x, fee) is None]


def test_rules_matrix(db, client):
    (dues, tax), garages = _setup(db, client)
    # правило не задано — как было раньше
    assert _charged(db, dues) == ["1", "2", "3"]
    assert _charged(db, tax) == ["1", "2", "3", "5"]
    assert client.get("/charge-rules/").status_code == 200

    every = {f"on_{dues.id}_{c}": "1" for c in ("abandoned", "not_ours", "outside", "power_off", "no_meter")}
    client.post("/charge-rules/", data={f"fee_{dues.id}": "1", **every})
    assert _charged(db, dues) == ["1", "2", "3", "4", "5"]
    assert _charged(db, tax) == ["1", "2", "3", "5"]  # налога в форме не было
    # без счётчика — не начислять: остаётся один со счётчиком
    client.post("/charge-rules/", data={f"fee_{dues.id}": "1", **{k: v for k, v in every.items() if "no_meter" not in k}})
    assert _charged(db, dues) == ["1"]
    assert db.query(AuditLog).filter_by(action="charge_rules.edit").count() == 2
    # заброшенному взнос может быть положен — тогда он есть и в выборе
    client.post("/charge-rules/", data={f"fee_{dues.id}": "1", **every})
    assert f'id="garageCheck{garages["4"].id}"' in client.get("/finance/mass-charge").get_data(as_text=True)


def test_exceptions(db, client):
    (dues, _tax), garages = _setup(db, client)
    data = {"fee_type_id": dues.id, "garages": "1-2", "action": "skip", "reason": "старший по ряду"}
    client.post("/charge-rules/exceptions", data={**data, "reason": ""})        # без причины нельзя
    client.post("/charge-rules/exceptions", data={**data, "garages": "1, 77"})  # опечатка — ничего
    assert _charged(db, dues) == ["1", "2", "3"]
    client.post("/charge-rules/exceptions", data=data)
    client.post("/charge-rules/exceptions", data={**data, "garages": "5", "action": "charge", "reason": "договорились"})
    assert _charged(db, dues) == ["3", "5"]
    body = client.get("/charge-rules/").get_data(as_text=True)
    assert "исключение: старший по ряду" in body and "исключение можно снять" not in body
    assert "исключение: старший по ряду" in client.get(f"/garages/{garages['1'].id}").get_data(as_text=True)

    # правило стало таким же, как исключение, — видно, что оно лишнее
    dues.no_charge_groups = "no_meter"
    db.commit()
    assert "исключение можно снять" in client.get("/charge-rules/").get_data(as_text=True)
    client.post("/charge-rules/exceptions", data={**data, "action": "rule", "reason": ""})
    assert _charged(db, dues) == ["1", "5"]


def test_board_cannot_edit(db, client):
    (dues, _tax), _garages = _setup(db, client, role=RoleEnum.BOARD)
    client.post("/charge-rules/", data={f"fee_{dues.id}": "1"})
    db.expire_all()
    assert dues.no_charge_groups is None


def test_parse_garage_spec():
    garages = [Garage(number=n) for n in ("1", "2", "3", "1н", "2н", "90а", "149/2", "15-1")]
    for i, garage in enumerate(garages):
        garage.id = i + 1
    def numbers(text):
        found, unknown = parse_garage_spec(text, garages)
        return {x.number for x in found}, unknown
    assert numbers("№1, 2–9; 90А") == ({"1", "2", "3", "90а"}, [])
    assert numbers("1н-2н, 1-2н, 149/2, 15-1") == ({"1н", "2н", "149/2", "15-1"}, [])
    assert numbers("7, 20-30, 1") == ({"1"}, ["7", "20-30"])


@pytest.mark.parametrize("outside_skipped", [2, 1])
def test_migration_keeps_who_is_charged(tmp_path, outside_skipped):
    """Взнос исключён у всех гаражей за территорией — становится правилом, у части — остаётся исключениями."""
    from app.database import run_migrations
    url = f"sqlite:///{tmp_path / 'm.db'}"
    run_migrations(url)
    config = AlembicConfig("alembic.ini")
    # без этого env.py берёт адрес из Config — то есть настоящую БД разработчика
    config.attributes["db_url_override"] = url
    config.attributes["configure_logger"] = False
    command.downgrade(config, "f3a8d1c6b2e9")
    engine = sa.create_engine(url)
    with engine.begin() as conn:
        fee = conn.execute(sa.text("SELECT id FROM fee_type WHERE per_garage = 1 LIMIT 1")).scalar()
        if fee is None:
            fee = 900
            conn.execute(sa.text("INSERT INTO fee_type (id, code, name, is_penalty, per_garage) VALUES (900, 'x', 'X', 0, 1)"))
        for i, outside in ((1, 1), (2, 1), (3, 0)):
            conn.execute(sa.text("INSERT INTO garage (id, number, area_sqm, coefficient, land_privatized, outside_territory) "
                                 "VALUES (:i, :i, 20, 1, 0, :o)"), {"i": i, "o": outside})
        for i in [1, 2][:outside_skipped] + [3]:
            conn.execute(sa.text("INSERT INTO garage_fee_exclusion VALUES (:i, :f)"), {"i": i, "f": fee})
    command.upgrade(config, "head")
    with engine.connect() as conn:
        groups = conn.execute(sa.text("SELECT no_charge_groups FROM fee_type WHERE id = :f"), {"f": fee}).scalar()
        left = [r[0] for r in conn.execute(sa.text("SELECT garage_id FROM garage_fee_exclusion ORDER BY 1"))]
    if outside_skipped == 2:
        assert "outside" in groups and left == [3]
    else:
        assert groups is None and left == [1, 3]
