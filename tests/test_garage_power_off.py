"""Гараж отключён от сети (Garage.power_off): не начисляется, счётчик остаётся."""
from decimal import Decimal

from app.accounting import garage_fee_excluded
from app.collection_sheets import _garage_rows
from app.garage_map import _garage_states
from app.models import AuditLog, Charge, ElectricityMeter, ElectricityReading, FeeType, Garage, RoleEnum
from tests.conftest import login
from tests.test_garage_abandoned import _setup


def test_power_off(client, db):
    (g1, g2), (a1, a2), fee = _setup(db)
    for garage in (g1, g2):
        db.add(ElectricityMeter(garage_id=garage.id, meter_number=garage.number, initial_reading=Decimal("10")))
    db.commit()
    login(client, "chair", "pass12345")
    page = f"/garages/{g2.id}?tab=account"
    assert "Внести показания" in client.get(page).get_data(as_text=True)
    # кнопка — в шапке, на любой вкладке
    assert "Отключён от ЭЭ" in client.get(f"/garages/{g2.id}").get_data(as_text=True)
    back = client.post(f"/garages/{g1.id}/power-off", data={"power_off": "0", "tab": "account"})
    assert back.location.endswith("tab=account")
    client.post(f"/garages/{g2.id}/power-off", data={"power_off": "1"})
    db.expire_all()
    garage = db.get(Garage, g2.id)
    assert garage.power_off and len(garage.meters) == 1
    assert db.query(AuditLog).filter_by(action="garage.power_off").count() == 1

    # взнос не начисляется и без галочки «без счётчика», даже если гараж выбран
    mass = {"year": "2027", "strategy": "total_area", "fee_type_id": fee.id, "total_amount": "1000", "garage_id": [g1.id, g2.id]}
    body = client.post("/finance/mass-charge", data=mass).get_data(as_text=True)
    assert [(c.account_id, c.amount) for c in db.query(Charge)] == [(a1.id, Decimal("1000"))]
    assert "отключён от сети: №902" in body
    assert not garage_fee_excluded(garage, FeeType(code="land_tax", name="Земельный налог"))

    # показания не принимаются, формы нет
    client.post(f"/garages/{g2.id}/electricity/reading/add", data={"reading": "50"})
    assert db.query(ElectricityReading).count() == 0
    body = client.get(page).get_data(as_text=True)
    assert "Внести показания" not in body and "Подключён к ЭЭ" in body

    # в реестре и ведомости остаётся
    body = client.get("/garages/").get_data(as_text=True)
    assert "отключён от сети" in body and "nopower" in body
    row = _garage_rows([garage], 2027, False)[0]
    assert not row["electricity"]["meter"] and row["people"][0]["dues"]["exempt"]
    assert _garage_states([garage])[g2.id]["power"] == "nometer"

    # правка гаража отметку не сбрасывает; подключили — всё как раньше
    client.post(f"/garages/{g2.id}/edit", data={"number": "902", "area_sqm": "18"})
    db.expire_all()
    assert db.get(Garage, g2.id).power_off
    client.post(f"/garages/{g2.id}/power-off", data={"power_off": "0"})
    client.post(f"/garages/{g2.id}/electricity/reading/add", data={"reading": "50"})
    client.post("/finance/mass-charge", data=mass)
    assert db.query(ElectricityReading).count() == 1
    assert db.query(Charge).filter_by(account_id=a2.id).count() == 1
