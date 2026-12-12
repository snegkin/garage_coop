"""
Блок статистики по видам счетов на /finance/member-accounts/stats
(app/finance.py:_account_stats) — число счетов, число с долгом, сумма долга
и итоговый баланс по каждому виду взноса + строка "Итого".

Считается в Python из уже вычисленных балансов (rows), без отдельных
SQL-запросов — балансы и так нужны для самой таблицы. Архивные счета
(закрытые при смене собственника гаража) в статистику не входят — тот же
смысл "долга", что и на дашборде (см. test_dashboard.py).
"""
import datetime as dt
from decimal import Decimal

from app.models import RoleEnum, FeeType, MemberAccount, Charge, Payment

from tests.conftest import make_person, make_garage, make_ownership, make_user, login


def _board_user(db, username="board1"):
    make_user(db, username, "pass1234", role=RoleEnum.BOARD)
    db.commit()


def test_stats_block_absent_without_accounts(db, client):
    _board_user(db)
    login(client, "board1", "pass1234")

    resp = client.get("/finance/member-accounts/stats")
    assert resp.status_code == 200
    assert "Статистика по видам счетов" not in resp.get_data(as_text=True)


def test_stats_grouped_by_fee_type_and_totals(db, client):
    membership = FeeType(code="membership", name="Членский взнос", type_code="1")
    land_tax = FeeType(code="land_tax", name="Земельный налог", type_code="2")
    db.add_all([membership, land_tax])
    db.flush()

    person1 = make_person(db, full_name="Должник Один")
    garage1 = make_garage(db, number="401")
    make_ownership(db, garage1, person1)
    acc1 = MemberAccount(person_id=person1.id, garage_id=garage1.id, fee_type_id=membership.id, account_number="14001")

    person2 = make_person(db, full_name="Плательщик Два")
    garage2 = make_garage(db, number="402")
    make_ownership(db, garage2, person2)
    acc2 = MemberAccount(person_id=person2.id, garage_id=garage2.id, fee_type_id=membership.id, account_number="14002")

    acc3 = MemberAccount(person_id=person1.id, garage_id=garage1.id, fee_type_id=land_tax.id, account_number="14003")

    db.add_all([acc1, acc2, acc3])
    db.flush()

    # членский взнос: acc1 в долгу на 100, acc2 переплачен на 50
    db.add(Charge(account_id=acc1.id, year=2026, amount=Decimal("100.00")))
    db.add(Charge(account_id=acc2.id, year=2026, amount=Decimal("100.00")))
    db.add(Payment(account_id=acc2.id, date=dt.date(2026, 1, 1), amount=Decimal("150.00")))
    # земельный налог: acc3 полностью оплачен, долга нет
    db.add(Charge(account_id=acc3.id, year=2026, amount=Decimal("30.00")))
    db.add(Payment(account_id=acc3.id, date=dt.date(2026, 1, 1), amount=Decimal("30.00")))

    _board_user(db)
    login(client, "board1", "pass1234")
    db.commit()

    resp = client.get("/finance/member-accounts/stats")
    html = resp.get_data(as_text=True)
    assert "Статистика по видам счетов" in html
    stats_html = html.split("Статистика по видам счетов")[1]

    membership_block = stats_html.split("Членский взнос")[1].split("</tr>")[0]
    assert ">2<" in membership_block  # 2 счёта
    assert ">1<" in membership_block  # 1 из них с долгом
    assert "100,00" in membership_block  # долг
    assert "50,00" in membership_block  # итоговый баланс: -100 (acc1) + 50 (acc2) = -50

    land_tax_block = stats_html.split("Земельный налог")[1].split("</tr>")[0]
    assert ">1<" in land_tax_block
    assert ">0<" in land_tax_block  # ни одного счёта с долгом

    # итог: 1 счёт с долгом (100), итоговый баланс -100 + 50 + 0 = -50
    assert "Итого" in stats_html


def test_archived_accounts_excluded_from_stats(db, client):
    membership = FeeType(code="membership", name="Членский взнос", type_code="1")
    db.add(membership)
    db.flush()

    person = make_person(db, full_name="Бывший Собственник")
    garage = make_garage(db, number="403")
    make_ownership(db, garage, person)
    acc = MemberAccount(
        person_id=person.id, garage_id=garage.id, fee_type_id=membership.id,
        account_number="14004", is_archived=True,
    )
    db.add(acc)
    db.flush()
    db.add(Charge(account_id=acc.id, year=2026, amount=Decimal("500.00")))

    _board_user(db)
    login(client, "board1", "pass1234")
    db.commit()

    resp = client.get("/finance/member-accounts/stats")
    html = resp.get_data(as_text=True)
    # архивный счёт — единственный в базе, значит статистика не показывается вовсе
    assert "Статистика по видам счетов" not in html


def test_stats_expandable_accounts_with_debt_and_overpay(db, client):
    """Под строкой вида взноса — счета с долгом и переплатой (скрытые до
    разворачивания), счёт с нулевым балансом не показывается."""
    membership = FeeType(code="membership", name="Членский взнос", type_code="1")
    db.add(membership)
    db.flush()
    accounts = []
    for i, name in enumerate(["Должник Раз", "Переплатил Два", "Ноль Три"]):
        person = make_person(db, full_name=name)
        garage = make_garage(db, number=str(501 + i))
        make_ownership(db, garage, person)
        acc = MemberAccount(person_id=person.id, garage_id=garage.id, fee_type_id=membership.id,
                            account_number=f"1500{i}")
        db.add(acc)
        db.flush()
        db.add(Charge(account_id=acc.id, year=2026, amount=Decimal("100.00")))
        accounts.append(acc)
    db.add(Payment(account_id=accounts[1].id, date=dt.date(2026, 1, 1), amount=Decimal("130.00")))
    db.add(Payment(account_id=accounts[2].id, date=dt.date(2026, 1, 1), amount=Decimal("100.00")))

    _board_user(db)
    login(client, "board1", "pass1234")
    db.commit()

    html = client.get("/finance/member-accounts/stats").get_data(as_text=True)
    stats_html = html.split('id="accountStats"')[1].split("</table>")[0]
    assert 'data-kind="debt" hidden' in stats_html
    assert 'data-kind="over" hidden' in stats_html
    assert "Должник Раз" in stats_html and "Переплатил Два" in stats_html
    assert "Ноль Три" not in stats_html
    # долг идёт первым
    assert stats_html.index("Должник Раз") < stats_html.index("Переплатил Два")
    assert "30,00" in stats_html  # переплата


def test_stats_print_version_lists_follow_filters(db, client):
    membership = FeeType(code="membership", name="Членский взнос", type_code="1")
    db.add(membership)
    db.flush()
    accounts = []
    for i, name in enumerate(["Печать Должник", "Печать Переплата"]):
        person = make_person(db, full_name=name)
        garage = make_garage(db, number=str(601 + i))
        make_ownership(db, garage, person)
        acc = MemberAccount(person_id=person.id, garage_id=garage.id, fee_type_id=membership.id,
                            account_number=f"1600{i}")
        db.add(acc)
        db.flush()
        db.add(Charge(account_id=acc.id, year=2026, amount=Decimal("100.00")))
        accounts.append(acc)
    db.add(Payment(account_id=accounts[1].id, date=dt.date(2026, 1, 1), amount=Decimal("130.00")))
    db.flush()
    from app.accounting import reallocate_member_charges
    for acc in accounts:
        reallocate_member_charges(acc)
    _board_user(db)
    login(client, "board1", "pass1234")
    db.commit()

    page = client.get("/finance/member-accounts/stats").get_data(as_text=True)
    assert 'id="statsPrintLink"' in page

    html = client.get("/finance/member-accounts/stats/print").get_data(as_text=True)
    assert "Балансы лицевых счетов" in html and "Собираемость взносов за 2026 год" in html
    assert "Счета с долгом (1, владельцев: 1)" in html and "Счета с переплатой (1, владельцев: 1)" in html
    assert "Счета с долгом за 2026 год (1, владельцев: 1)" in html

    html = client.get("/finance/member-accounts/stats/print?debt=0&over=1&unpaid=0").get_data(as_text=True)
    assert "Счета с долгом (" not in html and "Счета с переплатой (1, владельцев: 1)" in html
    assert "Счета с долгом за 2026 год" not in html


def test_stats_print_groups_accounts_by_owner(db, client):
    """Печатный список: счета одного владельца — одной группой, владелец
    указан один раз, под ним итог по всем его счетам."""
    membership = FeeType(code="membership", name="Членский взнос", type_code="1")
    land_tax = FeeType(code="land_tax", name="Земельный налог", type_code="2")
    db.add_all([membership, land_tax])
    db.flush()
    person = make_person(db, full_name="Группа Владелец")
    garage = make_garage(db, number="701")
    make_ownership(db, garage, person)
    for ft, number, amount in [(membership, "17001", "300.00"), (land_tax, "27001", "50.00")]:
        acc = MemberAccount(person_id=person.id, garage_id=garage.id, fee_type_id=ft.id, account_number=number)
        db.add(acc)
        db.flush()
        db.add(Charge(account_id=acc.id, year=2026, amount=Decimal(amount)))
    _board_user(db)
    login(client, "board1", "pass1234")
    db.commit()

    html = client.get("/finance/member-accounts/stats/print?over=0").get_data(as_text=True)
    debts = html.split("Счета с долгом (2, владельцев: 1)")[1].split("</table>")[0]
    assert debts.count("Группа Владелец") == 1
    assert "всего 350,00 ₽" in debts
    assert debts.index("17001") < debts.index("27001")  # внутри группы — по убыванию суммы
