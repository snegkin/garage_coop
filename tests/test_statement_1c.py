"""Выписка файлом 1С (app/bank_api/statement_1c.py, bank_sync.upload_statement_file)."""
import datetime as dt
import io
from decimal import Decimal

import pytest

from app import database
from app.bank_api import statement_1c
from app.models import (
    BankAccount, BankStatementLine, Counterparty, CounterpartyPayment, Expense, ExpenseKind, RoleEnum,
)
from tests.conftest import make_user, login

OWN = "40703810777030002079"
OZON_INN = "7704217370"


def _doc(number, date, amount, payer_acc, payer_inn, payer, payee_acc, payee_inn, payee, purpose, debit=True):
    when = f"ДатаСписано={date}" if debit else f"ДатаПоступило={date}"
    return f"""СекцияДокумент=Платежное поручение
Номер={number}
Дата={date}
Сумма={amount}
ПлательщикСчет={payer_acc}
ПлательщикИНН={payer_inn}
Плательщик1={payer}
ПолучательСчет={payee_acc}
ПолучательИНН={payee_inn}
Получатель1={payee}
{when}
НазначениеПлатежа={purpose}
КонецДокумента
"""


def _file(*docs, account=OWN, closing="0.00"):
    text = f"""1CClientBankExchange
ВерсияФормата=1.03
Кодировка=Windows
ДатаНачала=26.11.2026
ДатаКонца=01.12.2026
РасчСчет={account}
СекцияРасчСчет
ДатаНачала=26.11.2026
ДатаКонца=01.12.2026
РасчСчет={account}
НачальныйОстаток=20847.04
КонечныйОстаток={closing}
КонецРасчСчет
""" + "".join(docs) + "КонецФайла\n"
    return text.replace("\n", "\r\n").encode("cp1251")


OZON_0012 = _doc("118", "30.11.2026", "1774.00", OWN, "7610037501", 'ГМ "ВОСХОД"', "40702810200000598886",
                 OZON_INN, "ООО \"Интернет Решения\"", "Оплата по заказу 0161382282-0012 от 30.11.2026 Без НДС")
OZON_0011 = _doc("117", "26.11.2026", "561.00", OWN, "7610037501", 'ГМ "ВОСХОД"', "40702810200000598886",
                 OZON_INN, "ООО \"Интернет Решения\"", "Оплата по заказу 0161382282-0011 от 26.11.2026 В том числе НДС")
CLOSE = _doc("119", "01.12.2026", "18022.04", OWN, "7610037501", 'ГМ "ВОСХОД"', "40703810270010004488",
             "7610037501", 'ГМ "ВОСХОД"', "Перевод остатка при закрытии счёта")
INCOME = _doc("55", "27.11.2026", "1710.00", "40817810000000000001", "", "Иванов Иван Иванович", OWN,
              "7610037501", 'ГМ "ВОСХОД"', "ЛС 99999 членский взнос", debit=False)


def test_parse_directions_dates_and_counterparties():
    parsed = statement_1c.parse(_file(OZON_0012, INCOME, CLOSE), "40703 810 7 7703 0002079")
    assert parsed.closing_balance == Decimal("0.00") and parsed.date_to == dt.date(2026, 12, 1)
    ozon, income, close = parsed.lines
    assert (ozon.direction, ozon.operation_date, ozon.amount) == ("debit", dt.date(2026, 11, 30), Decimal("1774.00"))
    assert ozon.counterparty_inn == OZON_INN and ozon.counterparty_name == 'ООО "Интернет Решения"'
    assert ozon.document_number == "118"
    assert income.direction == "credit" and income.counterparty_name == "Иванов Иван Иванович"
    assert close.counterparty_account == "40703810270010004488"


def test_parse_rejects_other_account_and_other_format():
    with pytest.raises(statement_1c.Statement1CError):
        statement_1c.parse(_file(OZON_0012, account="40703810000000000999"), OWN)
    with pytest.raises(statement_1c.Statement1CError):
        statement_1c.parse("Дата;Сумма\n".encode(), OWN)


def test_upload_adds_missing_lines_settles_invoice_and_skips_api_duplicates(app, db, client):
    account = BankAccount(bank_name="Сбербанк", checking_account="40703 810 7 7703 0002079",
                          balance=Decimal("20286.04"), balance_updated_at=dt.date(2026, 11, 26))
    db.add(account)
    ozon = Counterparty(name="Интернет Решения", inn=OZON_INN)
    db.add(ozon)
    db.flush()
    unpaid = Expense(counterparty_id=ozon.id, date=dt.date(2026, 11, 30), amount=Decimal("1774.00"),
                     category="Канцелярия", description="Картридж", kind=ExpenseKind.CHARGE)
    db.add(unpaid)
    # 26.11 уже загружено через API — с другим uid.
    db.add(BankStatementLine(bank_account_id=account.id, external_uid="sber-op-1", operation_date=dt.date(2026, 11, 26),
                             direction="debit", amount=Decimal("561.00"), counterparty_inn=OZON_INN,
                             payment_purpose="Оплата по заказу 0161382282-0011 от 26.11.2026 В том числе НДС"))
    make_user(db, "chair", "pass12345", role=RoleEnum.CHAIRMAN, is_admin=True)
    db.commit()
    login(client, "chair", "pass12345")

    def upload():
        return client.post(f"/cooperative/bank-accounts/{account.id}/statement/upload", data={
            "file": (io.BytesIO(_file(OZON_0011, OZON_0012, CLOSE)), "kl_to_1c.txt"),
        }, content_type="multipart/form-data")

    assert upload().status_code == 302
    lines = db.query(BankStatementLine).filter_by(bank_account_id=account.id).all()
    assert len(lines) == 3  # 561 не задвоилась
    payment = db.query(CounterpartyPayment).filter_by(counterparty_id=ozon.id).one()
    assert payment.amount == Decimal("1774.00")
    db.expire_all()
    assert sum(a.amount for a in db.get(Expense, unpaid.id).allocations) == Decimal("1774.00")
    acc = db.get(BankAccount, account.id)
    assert acc.balance == Decimal("0.00") and acc.balance_updated_at == dt.date(2026, 12, 1)

    # Повторная загрузка того же файла ничего не добавляет.
    assert upload().status_code == 302
    assert db.query(BankStatementLine).filter_by(bank_account_id=account.id).count() == 3
    assert db.query(CounterpartyPayment).count() == 1


def _sber_day(day, start, end, *docs):
    """Как СберБизнес: UTF-8, по секции остатков на каждый день."""
    sections = "".join(
        f"СекцияРасчСчет\nДатаНачала={d}\nДатаКонца={d}\nНачальныйОстаток={s}\nРасчСчет={OWN}\nКонечныйОстаток={e}\nКонецРасчСчет\n"
        for d, s, e in day)
    return (f"1CClientBankExchange\nВерсияФормата=1.03\nКодировка=UTF-8\nДатаНачала={start}\nДатаКонца={end}\n"
            f"РасчСчет={OWN}\n" + sections + "".join(docs) + "КонецФайла\n").encode("utf-8")


def test_zip_with_several_files_and_daily_balance_sections():
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("kl_to_1c.txt", _sber_day([("29.11.2026", "20286.04", "19796.04"),
                                               ("30.11.2026", "19796.04", "18022.04")],
                                              "29.11.2026", "30.11.2026", OZON_0012))
        z.writestr("kl_to_1c_1.txt", _sber_day([("26.11.2026", "20847.04", "20286.04")],
                                                "26.11.2026", "26.11.2026", OZON_0011))
    first, second = statement_1c.parse_upload(buf.getvalue(), OWN)
    assert (first.date_from, first.date_to, first.closing_balance) == (
        dt.date(2026, 11, 29), dt.date(2026, 11, 30), Decimal("18022.04"))
    assert second.closing_balance == Decimal("20286.04")
    assert [len(first.lines), len(second.lines)] == [1, 1]
