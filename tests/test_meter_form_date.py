"""Новый счётчик: дата установки в форме сразу сегодняшняя."""
import datetime as dt

from app.models import RoleEnum
from tests.conftest import login, make_garage, make_user


def test_new_meter_installed_today_by_default(db, client):
    garage = make_garage(db, number="1")
    make_user(db, "board", "pass12345", role=RoleEnum.BOARD)
    db.commit()
    login(client, "board", "pass12345")
    body = client.get(f"/garages/{garage.id}?tab=account").get_data(as_text=True)
    assert f'name="installed_date" value="{dt.date.today().isoformat()}"' in body
