"""
Модели данных для сервиса ведения гаражного кооператива.

Стек: SQLAlchemy 2.x (Declarative), SQLite.
"""
from __future__ import annotations

import enum
import re
import os
import datetime as dt
import json
from decimal import Decimal

from sqlalchemy import (
    String, Integer, BigInteger, Numeric, Float, Date, DateTime, Boolean, Text, LargeBinary,
    ForeignKey, Enum, UniqueConstraint, CheckConstraint, Index, MetaData, Table, Column, text, event
)
from sqlalchemy.orm import (
    DeclarativeBase, Mapped, mapped_column, relationship, validates
)

from .phone_format import format_phone, format_phones


class Base(DeclarativeBase):
    # Именованные constraint'ы нужны для SQLite batch-режима Alembic
    # (пересоздание таблицы при ALTER TABLE) — без этого добавление нового
    # внешнего ключа к уже существующей таблице через autogenerate падает с
    # ValueError: Constraint must have a name (столкнулись на добавлении
    # master_meter_reading.expense_id). На уже существующие констрейнты не
    # влияет и лишних диффов в autogenerate не создаёт — проверено.
    metadata = MetaData(naming_convention={
        "ix": "ix_%(column_0_label)s",
        "uq": "uq_%(table_name)s_%(column_0_name)s",
        "ck": "ck_%(table_name)s_%(constraint_name)s",
        "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
        "pk": "pk_%(table_name)s",
    })


# ---------------------------------------------------------------------------
# Кооператив и контрагенты
# ---------------------------------------------------------------------------

class Cooperative(Base):
    """Юридическое лицо — сам кооператив (обычно одна запись в таблице)."""
    __tablename__ = "cooperative"

    id: Mapped[int] = mapped_column(primary_key=True)
    full_name: Mapped[str] = mapped_column(String(255))
    short_name: Mapped[str | None] = mapped_column(String(100))
    inn: Mapped[str] = mapped_column(String(12), unique=True)
    kpp: Mapped[str] = mapped_column(String(9))
    ogrn: Mapped[str] = mapped_column(String(15))
    legal_address: Mapped[str | None] = mapped_column(Text)
    postal_address: Mapped[str | None] = mapped_column(Text)
    email: Mapped[str | None] = mapped_column(String(255))
    website: Mapped[str | None] = mapped_column(String(255))
    # Второй домен сайта и почты (например, латиницей рядом с кириллическим)
    # и что из них печатать в документах — см. app/coop_contacts.py.
    domain_alias: Mapped[str | None] = mapped_column(String(255))
    site_display: Mapped[str] = mapped_column(String(8), default="main", server_default="main")
    email_display: Mapped[str] = mapped_column(String(8), default="main", server_default="main")
    phone: Mapped[str | None] = mapped_column(String(100))

    @validates("phone")
    def _format_phone(self, key, value):
        return format_phones(value) or None

    # Группы/каналы в соцсетях и мессенджерах — по ссылке на строку
    # («Telegram: https://t.me/…»); для бланков (app/documents.py, {{соцсети}}).
    social_links: Mapped[str | None] = mapped_column(Text)
    # Изображение печати (PNG с прозрачным фоном, app/facsimile.py) —
    # вставляется в документы только галочкой «Подпись и печать».
    seal_png: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)
    # Расположение печати на бланке — JSON {"dx","dy","size"} в мм
    # (app/facsimile.py: SEAL_LAYOUT), регулируется ползунками.
    seal_layout: Mapped[str | None] = mapped_column(String(200))
    # Иконка сайта и PWA-приложения (app/app_icon.py) — квадратный PNG
    # 512×512, все размеры нарезаются из него. Пусто — стандартные иконки
    # из app/static/. updated_at — версия в адресе иконки (сброс кеша).
    app_icon_png: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)
    app_icon_updated_at: Mapped[dt.datetime | None] = mapped_column(DateTime)

    registration_date: Mapped[dt.date | None] = mapped_column(Date)

    # площади (м²) — для распределения взносов пропорционально площади
    total_area: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))    # полная площадь кооператива (до приватизаций)
    common_area: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))   # площадь общего пользования (дороги и т.д.)

    # для автоматического расчёта земельного налога (см. accounting.compute_land_tax)
    # Текущая площадь кооператива на кадастровой карте — уменьшается при приватизации.
    cadastral_area: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    # Текущая кадастровая стоимость кооператива на кадастровой карте —
    # уменьшается при приватизации (вместо LandTaxYear).
    cadastral_value: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))

    standard_garage_land_area: Mapped[Decimal | None] = mapped_column(Numeric(8, 2), default=Decimal("30"))
    land_tax_rate_percent: Mapped[Decimal] = mapped_column(Numeric(5, 3), default=Decimal("1.5"))  # % от кадастровой стоимости

    # Единый по уставу срок оплаты взносов — день и месяц в году (напр. 1 июня).
    # После этой даты по неоплаченным начислениям начинает считаться пеня
    # (см. accounting.penalty). Пока не заполнено — расчёт пени недоступен.
    dues_due_day: Mapped[int | None] = mapped_column(Integer)    # 1-31
    dues_due_month: Mapped[int | None] = mapped_column(Integer)  # 1-12

    # Режим подсчёта голосов в электронных голосованиях: False (по
    # умолчанию) — вес = сумма долей владения гаражами (1 гараж — 1 голос);
    # True — «один член — один голос» (как в п. 4.2.3 устава ГМ «Восход»:
    # голос не зависит от величины пая). Применяется к голосованию в момент
    # его открытия и запоминается в нём (Vote.one_member_one_vote) — смена
    # настройки не меняет веса в уже идущих/закрытых голосованиях.
    one_member_one_vote: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")

    # Старшие по гаражам (GarageSupervisor) работают с правами председателя:
    # сама роль в учётной записи не меняется, см. auth.access_role.
    supervisors_full_access: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")

    # Правила начисления, группа «Гаражи старших» (accounting.GARAGE_GROUPS):
    # гараж старшего — и тот, где старший только указан лицом для связи
    # (например, гараж отца). По умолчанию — только гаражи, которыми старший владеет.
    supervisor_contact_garages: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")

    # Как принимаются платежи — app/pay_to.py: PAYMENT_METHODS.
    payment_method: Mapped[str] = mapped_column(String(10), default="bank", server_default="bank")

    # Отключённые администратором разделы сайта — коды через запятую
    # (app/features.py: FEATURES). Пусто — включено всё.
    disabled_features: Mapped[str | None] = mapped_column(String(500))

    # Судебный участок по месту нахождения САМОГО кооператива — фолбэк для
    # исков/госпошлины (app/legal_docs.py: resolve_court_section), когда у
    # конкретного должника (Person.court_section_id) участок не заполнен —
    # т.е. когда последнее место жительства должника неизвестно.
    default_court_section_id: Mapped[int | None] = mapped_column(
        ForeignKey("court_section.id", ondelete="SET NULL"), index=True
    )
    default_court_section: Mapped["CourtSection | None"] = relationship()

    comment: Mapped[str | None] = mapped_column(Text)

    @property
    def garage_area(self) -> "Decimal | None":
        """Площадь под гаражами = Площадь кооператива − Площадь общего пользования."""
        if self.total_area is None or self.common_area is None:
            return None
        return self.total_area - self.common_area

    @property
    def rental_price_per_sqm(self) -> "Decimal | None":
        """
        Справочная стоимость аренды 1 м² = земельный налог на 1 м² = (кадастровая
        стоимость / кадастровая площадь) × ставка налога, а не голая стоимость
        квадратного метра земли без учёта ставки — та же формула, что и у
        суммарного земельного налога (accounting.compute_land_tax:
        total_tax = cadastral_value × land_tax_rate_percent / 100), просто в
        расчёте на 1 м², без деления по гаражам/коэффициентам.
        """
        if self.cadastral_value is None or self.cadastral_area is None or self.cadastral_area == 0:
            return None
        return (self.cadastral_value / self.cadastral_area) * (self.land_tax_rate_percent / Decimal("100"))


class BankApiProvider(str, enum.Enum):
    """
    Банк, через API которого можно работать со счётом в автоматическом
    режиме — только банки, где у кооператива есть (или был) счёт:
    Сбербанк (СберБизнес) и Модульбанк, оба реализованы (см. app/bank_api/).
    Раньше здесь были «заготовки» ВТБ и Т-Банка без клиента — кооператив
    ими не пользуется, убраны (миграция d5e8a2c71f03 переводит такие счета
    в NONE).
    """
    NONE = "none"
    SBERBANK = "sberbank"
    MODULBANK = "modulbank"


class BankAccount(Base):
    """
    Расчётный счёт кооператива. Может быть несколько — как в одном банке,
    так и в разных.
    """
    __tablename__ = "bank_account"

    id: Mapped[int] = mapped_column(primary_key=True)
    bank_name: Mapped[str] = mapped_column(String(255))
    bik: Mapped[str | None] = mapped_column(String(9))
    # 30, а не 20 цифр номера: номер можно хранить с пробелами-разрядами
    # для читаемости («40703 810 7 7703 0002079»), в QR-код и API он идёт
    # одними цифрами — см. accounting.account_digits.
    checking_account: Mapped[str] = mapped_column(String(30))              # р/с
    correspondent_account: Mapped[str | None] = mapped_column(String(30))  # к/с
    is_primary: Mapped[bool] = mapped_column(Boolean, default=False)       # основной счёт, для ПД-4 и т.п.
    comment: Mapped[str | None] = mapped_column(Text)

    # Банк, через API которого можно синхронизировать баланс/выписку/реестры
    # для ЭТОГО конкретного счёта. NONE (по умолчанию) — как раньше, ручной
    # ввод баланса ниже. Реквизиты подключения — в отдельной таблице
    # BankApiCredential (см. ниже), не здесь, т.к. они не нужны, пока API
    # не включён, и содержат секрет.
    api_provider: Mapped[BankApiProvider] = mapped_column(
        Enum(BankApiProvider), default=BankApiProvider.NONE, nullable=False
    )

    # Фактический баланс именно на этом счёте — по умолчанию вносится
    # вручную; если для счёта включена интеграция с API банка (api_provider
    # != NONE), обновляется автоматически синхронизацией (см. app/bank_sync.py),
    # но поле остаётся тем же самым — редактировать вручную по-прежнему можно,
    # следующая синхронизация просто перезапишет значение. Сводный «Баланс
    # кооператива» (на дашборде и на карточке кооператива) — это сумма balance
    # по всем счетам, см. accounting.cooperative_balance().
    balance: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    balance_updated_at: Mapped[dt.date | None] = mapped_column(Date)

    # % банка за зачисление поступлений на ЭТОТ счёт (напр. 1.6 — Сбербанк)
    # — у каждого банка и тарифа свой, поэтому здесь, а не
    # у кооператива. Надбавка на него входит в сумму к оплате, если платёж
    # придёт на этот счёт (см. accounting.bank_fee_multiplier).
    bank_fee_percent: Mapped[Decimal | None] = mapped_column(Numeric(5, 3))

    # Архивный (закрытый) счёт: история — выписки, реестры, платежи —
    # остаётся, но счёт не предлагается для новых платежей, не попадает в
    # реквизиты/ПД-4 и сводный баланс, не синхронизируется с банком.
    # Удалить счёт можно, только пока за ним нет истории (см.
    # cooperative.delete_bank_account), иначе — только в архив.
    is_archived: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0", nullable=False)

    api_credential: Mapped["BankApiCredential | None"] = relationship(
        back_populates="bank_account", uselist=False, cascade="all, delete-orphan"
    )
    registry_format: Mapped["BankRegistryFormat | None"] = relationship(
        back_populates="bank_account", uselist=False, cascade="all, delete-orphan"
    )

    @property
    def is_sberbank(self) -> bool:
        """Счёт в Сбербанке — подключён API Сбера или банк назван так в
        реквизитах (счёт без API, напр. «ПАО СБЕРБАНК»)."""
        return self.api_provider == BankApiProvider.SBERBANK or "сбер" in (self.bank_name or "").lower()

    @property
    def registries_available(self) -> bool:
        """Реестры начислений/платежей — формат СберБизнес Онлайн, у других
        банков (Модульбанк и т.п.) их нет; у архивного счёта — тоже."""
        return self.is_sberbank and not self.is_archived


class BankApiCredential(Base):
    """
    Реквизиты подключения к API банка для конкретного расчётного счёта —
    отдельная таблица, а не поля в BankAccount: они не нужны, пока
    api_provider на счёте — NONE, и содержат секрет, который не должен
    попадать в обычную выборку/форму счёта. Не более одной записи на счёт
    (bank_account_id уникален).

    client_secret/refresh_token хранятся не в открытом виде, а зашифрованы
    симметрично (Fernet, см. app/bank_api/crypto.py) — в отличие от пароля
    пользователя (необратимый хэш), секреты API банка нужно расшифровывать
    обратно, чтобы подставить в запрос к банку при каждой синхронизации.

    **Важно (уточнено по официальной документации Sber API, не по
    предположению): авторизация — authorization_code + refresh_token, а
    НЕ client_credentials.** Sber API работает от имени конкретного
    пользователя СберБизнес — доступ выдаётся не парой client_id/secret
    самой по себе, а через access_token/refresh_token, которые
    председатель получает один раз через Личный кабинет Sber API
    (developers.sber.ru → сервис → «Ключи доступа») и вводит здесь.
    client_id/client_secret по-прежнему нужны (аутентификация клиента при
    обновлении access_token через refresh_token — стандартное требование
    OAuth2), но одних их недостаточно. access_token живёт 60 минут —
    хранить его в БД не нужно, приложение обновляет его через
    refresh_token перед каждым обращением к банку (см.
    app/bank_api/sberbank.py: SberbankClient._get_access_token). Банк
    может при обновлении вернуть НОВЫЙ refresh_token взамен старого
    (ротация) — тогда bank_sync.py обязан сохранить его вместо старого,
    иначе следующее обновление токена не пройдёт.

    API Сбербизнес дополнительно требует клиентский mTLS-сертификат для
    самого TLS-соединения (не только токен в заголовке) и доверенные
    корневые сертификаты УЦ Сбера И УЦ Минцифры на стороне приложения —
    см. tls_cert_filename/tls_key_filename ниже и
    Config.SBERBANK_API_CA_BUNDLE. Без обоих реальные обращения к банку не
    установят TLS-соединение вообще, независимо от корректности токенов.
    """
    __tablename__ = "bank_api_credential"

    id: Mapped[int] = mapped_column(primary_key=True)
    bank_account_id: Mapped[int] = mapped_column(ForeignKey("bank_account.id", ondelete="CASCADE"), unique=True)

    sandbox: Mapped[bool] = mapped_column(Boolean, default=True)  # тестовый контур банка, а не промышленный
    client_id: Mapped[str | None] = mapped_column(String(255))
    client_secret_encrypted: Mapped[str | None] = mapped_column(Text)
    # Получается вместе с client_id/secret в Личном кабинете Sber API
    # («Ключи доступа» → сгенерировать access_token/refresh_token) —
    # действует 180 дней с момента получения, приложение обновляет
    # access_token через него перед каждым обращением к банку. См.
    # докстринг класса выше — это НЕ то же самое, что client_secret.
    refresh_token_encrypted: Mapped[str | None] = mapped_column(Text)
    # Токен API Модульбанка (генерируется в его ЛК, «Интеграция с банком») —
    # единственный реквизит подключения к нему: ни client_id/secret, ни
    # refresh_token, ни mTLS там не нужны (см. app/bank_api/modulbank.py).
    # Отдельное поле, а не refresh_token_encrypted: это другой по смыслу
    # секрет, и при смене банка у счёта старые реквизиты не путаются с новыми.
    api_token_encrypted: Mapped[str | None] = mapped_column(Text)
    # Клиентский mTLS-сертификат — банк требует его для ЛЮБОГО обращения к
    # Sber API (не только для подписи платёжных поручений — это отдельная
    #, более редкая ЭП, её тут нет, см. app/bank_api/sberbank.py), выдаётся
    # в личном кабинете Sber API в формате PKCS#12 (.pfx/.p12) с паролем.
    # Здесь хранятся не сами файлы (это делает небезопасным чтение БД целиком
    # при бэкапе/утечке), а только имена файлов в BANK_CERTS_FOLDER — каталоге
    # ВНЕ обычного UPLOAD_FOLDER, который не отдаётся ни одним HTTP-роутом
    # (см. app/bank_sync.py: _save_client_cert). Пароль от .pfx нужен только
    # в момент загрузки/конвертации в PEM и не сохраняется вообще —
    # ни в открытом, ни в зашифрованном виде.
    tls_cert_filename: Mapped[str | None] = mapped_column(String(255))  # PEM, сертификат (+ цепочка, если была в .p12)
    tls_key_filename: Mapped[str | None] = mapped_column(String(255))  # PEM, приватный ключ (без пароля)
    # ИНН/ID организации в СберБизнес — обычно совпадает с ИНН кооператива,
    # но поле отдельное на случай расхождения (например, тестовый контур
    # банка использует отдельную тестовую организацию).
    organization_id: Mapped[str | None] = mapped_column(String(50))
    # Номер счёта для обращений к API банка, если он отличается от
    # BankAccount.checking_account (для API некоторых банков нужен именно
    # лицевой/технический номер, не р/с) — если пусто, используется checking_account.
    account_number: Mapped[str | None] = mapped_column(String(20))

    last_balance_sync_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    last_statement_sync_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    # Когда пришло последнее уведомление банка с верной подписью (веб-хук,
    # app/bank_webhooks.py) — чтобы председатель видел, что адрес в ЛК банка
    # вписан правильно: в песочнице веб-хуки не проверить.
    last_webhook_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    last_error: Mapped[str | None] = mapped_column(Text)  # текст последней ошибки синхронизации, для показа в UI

    bank_account: Mapped["BankAccount"] = relationship(back_populates="api_credential")


class BankStatementLine(Base):
    """
    Одна операция из банковской выписки (зачисление/списание), полученная
    автоматически через API банка. Хранится как факт из банка отдельно от
    внутренних Payment/Charge кооператива. external_uid — уникальный номер
    операции в банке, защищает от дублей при повторной синхронизации
    одного и того же дня.

    account_number — номер лицевого счёта, распознанный в назначении
    платежа (см. bank_sync.extract_account_number — банки нередко
    вписывают его в свободный текст вида «ЛС 10640; ЧЛЕНСКИЕ ВЗНОСЫ
    (ФАМИЛИЯ И.О.);...»). Если распознан и совпадает с существующим
    лицевым счётом, зачисление (direction == "credit") автоматически
    гасит задолженность на полную зачисленную сумму — см.
    bank_sync.sync_statement/_auto_allocate_statement_line. Комиссия банка
    (если банк удержал её до зачисления) кооперативом на сумму погашения
    не переносится — платёж гасится полной суммой, поступившей по
    выписке, комиссия — расход кооператива, не недоплата члена (тот же
    принцип, что и в реестре платежей, см. PaymentRegistryEntry).
    """
    __tablename__ = "bank_statement_line"

    id: Mapped[int] = mapped_column(primary_key=True)
    bank_account_id: Mapped[int] = mapped_column(ForeignKey("bank_account.id", ondelete="CASCADE"), index=True)
    external_uid: Mapped[str | None] = mapped_column(String(64))
    operation_date: Mapped[dt.date] = mapped_column(Date, index=True)
    direction: Mapped[str] = mapped_column(String(6))  # "credit" (зачисление) / "debit" (списание)
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    counterparty_name: Mapped[str | None] = mapped_column(String(255))
    counterparty_inn: Mapped[str | None] = mapped_column(String(12))
    # Счёт контрагента в его банке (у зачисления — счёт плательщика). Нужен
    # для «памяти» плательщика: однажды разнесённый платёж с этого счёта
    # подсказывает лицевой счёт для следующих, см.
    # bank_sync._resolve_account_by_payer_account.
    counterparty_account: Mapped[str | None] = mapped_column(String(25), index=True)
    payment_purpose: Mapped[str | None] = mapped_column(Text)
    document_number: Mapped[str | None] = mapped_column(String(50))
    account_number: Mapped[str | None] = mapped_column(String(20))  # лицевой счёт, распознанный в назначении платежа
    matched_payment_id: Mapped[int | None] = mapped_column(ForeignKey("payment.id", ondelete="SET NULL"))
    imported_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow)
    # Только для списаний: председатель отметил строку как «не трата» —
    # перевод между своими счетами, возврат переплаты члену и т.п. Такая
    # строка не предлагается в «Списаниях без расхода» на странице
    # «Финансы за год» (см. app/year_report.py) и не считается тратой.
    # У зачисления — «прочитано»: это не платёж члена (проценты банка,
    # возврат), разносить не нужно (bank_sync.mark_credit_read).
    not_expense: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("0"))

    bank_account: Mapped["BankAccount"] = relationship()
    matched_payment: Mapped["Payment | None"] = relationship()

    __table_args__ = (
        UniqueConstraint("bank_account_id", "external_uid", name="uq_bank_statement_line_external_uid"),
    )


class ChargeRegistryFile(Base):
    """
    Сформированный файл реестра начислений (см. app/bank_sync.py:
    _charge_registry_items/generate_charge_registry) — председатель скачивает
    его и загружает в СберБизнес Онлайн вручную: API Сбера для обычной
    организации реестр начислений не принимает. Хранится само содержимое
    (content, CP1251, ~25 КБ на 400 строк), а не пересобирается при
    скачивании — чтобы и через месяц можно было достать ровно тот файл,
    что ушёл в банк, хотя долги с тех пор изменились.
    """
    __tablename__ = "charge_registry_file"

    id: Mapped[int] = mapped_column(primary_key=True)
    bank_account_id: Mapped[int] = mapped_column(ForeignKey("bank_account.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow)
    created_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"))
    # Имя по требованию банка: ИНН_расчётный-счёт_номер-за-день_дд.мм.гггг.TXT
    # (см. app/bank_sync.py: generate_charge_registry). Номер за день —
    # отдельным полем, а не числом файлов за день: после удаления реестра
    # из середины дня подсчёт выдал бы номер, который уже занят.
    filename: Mapped[str] = mapped_column(String(120))
    file_date: Mapped[dt.date | None] = mapped_column(Date)
    day_seq: Mapped[int | None] = mapped_column(Integer)
    content: Mapped[bytes] = mapped_column(LargeBinary)
    rows_count: Mapped[int] = mapped_column(Integer)
    debtors_count: Mapped[int] = mapped_column(Integer)
    total_amount: Mapped[Decimal] = mapped_column(Numeric(14, 2))

    bank_account: Mapped["BankAccount"] = relationship()
    created_by: Mapped["User | None"] = relationship()


class PaymentRegistryEntry(Base):
    """
    Одна запись из реестра платежей, полученного из банка — платёж,
    сделанный по начислению из реестра начислений (файл, см.
    app/bank_sync.py: download_charge_registry_file), с номером лицевого
    счёта плательщика. matched_payment_id заполняется, когда запись
    разнесена в учёте кооператива вручную (см. app/bank_sync.py:
    allocate_payment_registry_entry — создаётся Payment и вызывается
    reallocate_garage_charges/reallocate_member_charges) — сама по себе
    запись реестра это только факт из банка, не платёж в учёте.
    """
    __tablename__ = "payment_registry_entry"

    id: Mapped[int] = mapped_column(primary_key=True)
    bank_account_id: Mapped[int] = mapped_column(ForeignKey("bank_account.id", ondelete="CASCADE"), index=True)
    external_id: Mapped[str] = mapped_column(String(64))
    payer_name: Mapped[str | None] = mapped_column(String(255))
    account_number: Mapped[str | None] = mapped_column(String(20))  # лицевой счёт, распознанный в назначении платежа
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2))  # сумма начисления — то, чем гасится долг (не за вычетом комиссии)
    operation_date: Mapped[dt.date] = mapped_column(Date)
    payment_purpose: Mapped[str | None] = mapped_column(Text)
    # Реально поступило кооперативу и удержано банком — из реального файла
    # реестра платежей это два отдельных поля (сумма начисления гасит долг
    # члена полностью, а не за вычетом комиссии — комиссия banka это
    # отдельный расход кооператива, не недоплата члена). Хранятся отдельно
    # от amount для сверки с фактическим зачислением на счёт, в разнесение
    # платежа (см. allocate_payment_registry_entry) не участвуют.
    credited_amount: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    fee_amount: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    matched_payment_id: Mapped[int | None] = mapped_column(ForeignKey("payment.id", ondelete="SET NULL"))
    fetched_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow)

    bank_account: Mapped["BankAccount"] = relationship()
    matched_payment: Mapped["Payment | None"] = relationship()

    __table_args__ = (
        UniqueConstraint("bank_account_id", "external_id", name="uq_payment_registry_entry_external_id"),
    )


class BankRegistryFormat(Base):
    """
    Настраиваемый формат текстовых файлов реестра начислений/платежей для
    конкретного расчётного счёта — по одной записи на счёт (bank_account_id
    уникален). Точный порядок и состав полей файла зависит от конкретного
    договора с банком (см. app/bank_api/registry_file.py) — тот же принцип
    настраиваемости, что и у CsvImportProfile для CSV-импорта в мастере
    первого запуска: каталог полей + порядок, а не жёсткий формат.

    charge_columns/payment_columns — JSON-список ключей полей (из
    registry_file.CHARGE_FIELD_CATALOG/PAYMENT_FIELD_CATALOG) в порядке
    файла. Если запись отсутствует для счёта — используется
    registry_file.DEFAULT_FORMAT (реальный формат из образцов файлов,
    полученных от председателя, см. context.md).
    """
    __tablename__ = "bank_registry_format"

    id: Mapped[int] = mapped_column(primary_key=True)
    bank_account_id: Mapped[int] = mapped_column(ForeignKey("bank_account.id", ondelete="CASCADE"), unique=True)

    charge_columns: Mapped[str] = mapped_column(Text)   # JSON-список ключей
    payment_columns: Mapped[str] = mapped_column(Text)  # JSON-список ключей
    charge_decimal_separator: Mapped[str] = mapped_column(String(1), default=".")
    payment_decimal_separator: Mapped[str] = mapped_column(String(1), default=",")
    delimiter: Mapped[str] = mapped_column(String(1), default=";")
    encoding: Mapped[str] = mapped_column(String(20), default="cp1251")
    trailer_prefix: Mapped[str | None] = mapped_column(String(10), default="=")  # пусто/None — сводки в конце файла нет
    service_code: Mapped[str] = mapped_column(String(20), default="0625")
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow, onupdate=dt.datetime.utcnow)

    bank_account: Mapped["BankAccount"] = relationship(back_populates="registry_format")


class CounterpartyApiProvider(str, enum.Enum):
    """
    Внешний API, из которого можно автоматически подтягивать баланс
    ЛИЧНОГО КАБИНЕТА контрагента (сколько денег там лежит у самого
    провайдера, либо сколько ему должен кооператив — см. ниже про знак) —
    отдельная цифра от "баланса расчётов" (кто кому должен по
    Expense/CounterpartyPayment, см. accounting.counterparty_balance()),
    который считается независимо от этого API. Реализованы SMS Aero,
    Beget.com и ТНС-Энерго Бизнес (см. app/counterparty_api/) — все берут
    креды из CounterpartyApiCredential ниже (login/secret_encrypted/extra);
    у ТНС-Энерго Бизнес в extra — код региона поддомена личного кабинета
    (напр. "yar" для lk-b2b-yar.tns-e.ru). SMS Aero — раньше эти же креды
    жили в отдельном SmsSettings (нужном ещё и для отправки СМС-кодов
    входа, см. app/sms/), перенесены сюда, чтобы у всех контрагентов с API
    была одна и та же точка настройки на их же карточке; SmsSettings
    теперь хранит только ССЫЛКУ (counterparty_id), какой контрагент сейчас
    обслуживает отправку.

    TNS_ENERGO_BUSINESS — именно B2B-личный кабинет (lk-b2b-<регион>.tns-e.ru,
    вход по email). Названо с суффиксом BUSINESS заранее — для физлиц у
    ТНС-Энерго отдельный личный кабинет (lk.<регион>.tns-e.ru, вход по
    номеру лицевого счёта, другой протокол входа) — если/когда до него
    дойдут руки, это будет отдельное значение (TNS_ENERGO_PERSONAL или
    подобное), не апгрейд текущего.

    Знак external_balance — единая конвенция для всех провайдеров:
    положительное = у кооператива есть деньги/кредит на стороне
    провайдера, отрицательное = кооператив должен провайдеру. ЛК
    ТНС-Энерго Бизнес показывает долг ПОЛОЖИТЕЛЬНЫМ числом (обратная
    конвенция) — TnsEnergoBusinessBalanceClient инвертирует знак перед
    сохранением, чтобы не расходиться с остальными провайдерами.
    """
    NONE = "none"
    SMSAERO = "smsaero"
    BEGET = "beget"
    TNS_ENERGO_BUSINESS = "tns_energo_business"


class ExpenseKind(str, enum.Enum):
    """
    Вид строки Expense. CHARGE — начисление: услуга оказана (акт/УПД),
    кооператив должен — уменьшает баланс расчётов. INVOICE — счёт на
    оплату у контрагента на ПРЕДОПЛАТЕ (Counterparty.prepaid: SMS Aero,
    Почта России): это не долг, а просьба внести аванс — баланс расчётов
    не трогает, платежи разносятся по счетам только чтобы показать
    «оплачен/не оплачен». У контрагента на постоплате (ТНС Энерго: счёт
    приходит вместе с УПД) — всегда CHARGE.
    """
    CHARGE = "CHARGE"
    INVOICE = "INVOICE"


# Допустимые значения Counterparty.balance_sync_interval_days: раз в сутки,
# в 2 дня, в 3 дня, в неделю, в месяц (30 дней). Подписи — в
# counterparties/_fields.html.
BALANCE_SYNC_INTERVAL_CHOICES = (1, 2, 3, 7, 30)


class Counterparty(Base):
    """Контрагент: организация или ИП, с которым кооператив расплачивается."""
    __tablename__ = "counterparty"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(255))
    inn: Mapped[str | None] = mapped_column(String(12))
    kpp: Mapped[str | None] = mapped_column(String(9))
    category: Mapped[str | None] = mapped_column(String(100))  # напр. "уборка снега", "электрика"
    # 120, а не 30 (как у Person.Phone.number, единственный номер в строке):
    # это одно текстовое поле без отдельных строк на каждый номер — несколько
    # телефонов контрагента вводятся через запятую в одну строку (см.
    # contact_format.phone_link — там же разбор на отдельные ссылки).
    phone: Mapped[str | None] = mapped_column(String(120))

    @validates("phone")
    def _format_phone(self, key, value):
        return format_phones(value) or None

    email: Mapped[str | None] = mapped_column(String(120))
    address: Mapped[str | None] = mapped_column(Text)
    comment: Mapped[str | None] = mapped_column(Text)
    # Действующий договор с контрагентом: номер и дата заключения (для
    # писем и документов — {{договор_контрагента}} в app/documents.py).
    contract_number: Mapped[str | None] = mapped_column(String(100))
    contract_date: Mapped[dt.date | None] = mapped_column(Date)

    # Баланс на момент начала учёта в системе (если отношения с
    # контрагентом уже велись раньше и на старте были не с нуля) —
    # тот же знак, что и accounting.counterparty_balance(): отрицательное
    # значит кооператив уже был должен контрагенту на эту сумму.
    opening_balance: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    opening_balance_date: Mapped[dt.date | None] = mapped_column(Date)

    # Баланс ЛИЧНОГО КАБИНЕТА контрагента у стороннего провайдера (см.
    # CounterpartyApiProvider выше) — НЕ баланс расчётов с контрагентом
    # (opening_balance/counterparty_balance() выше), а отдельная величина
    # (напр. у SMS Aero — сколько денег осталось на отправку смс).
    # Обновляется app.counterparty_sync.sync_counterparty_balance(), той же
    # кнопкой/cron, что и балансы расчётных счетов (см. app/bank_sync.py).
    api_provider: Mapped[CounterpartyApiProvider] = mapped_column(Enum(CounterpartyApiProvider), default=CounterpartyApiProvider.NONE)
    external_balance: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    external_balance_updated_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    external_balance_error: Mapped[str | None] = mapped_column(Text)
    # Как часто cron (scripts/sync_counterparty_balances.py) обновляет этот баланс,
    # в днях — см. BALANCE_SYNC_INTERVAL_CHOICES. У SMS Aero и т.п. баланс
    # меняется почти каждый день, и ежедневный синк давал запись в журнале
    # аудита на каждый день. Кнопка «Обновить баланс» на карточке — всегда.
    balance_sync_interval_days: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    # Расчёты по предоплате: контрагент выставляет счёт, кооператив платит
    # вперёд (аванс), услуги списываются с аванса по актам/УПД. Счета такого
    # контрагента — Expense с kind=INVOICE, на баланс расчётов не влияют
    # (см. ExpenseKind и accounting.counterparty_balance()).
    prepaid: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")

    expenses: Mapped[list["Expense"]] = relationship(back_populates="counterparty")
    payments: Mapped[list["CounterpartyPayment"]] = relationship(back_populates="counterparty")
    reconciliation_acts: Mapped[list["ReconciliationAct"]] = relationship(back_populates="counterparty")
    documents: Mapped[list["Document"]] = relationship(back_populates="counterparty")
    api_credential: Mapped["CounterpartyApiCredential | None"] = relationship(
        back_populates="counterparty", cascade="all, delete-orphan",
    )
    balance_snapshots: Mapped[list["CounterpartyBalanceSnapshot"]] = relationship(
        back_populates="counterparty", cascade="all, delete-orphan",
        order_by="CounterpartyBalanceSnapshot.recorded_at.desc()",
    )


class CounterpartyBalanceSnapshot(Base):
    """
    История баланса ЛИЧНОГО КАБИНЕТА контрагента (Counterparty.external_balance
    хранит только последнее значение): строка пишется
    counterparty_sync.sync_counterparty_balance() при каждом успешном
    обновлении, когда сумма изменилась (или это первое значение) — тот же
    критерий, что и для записи в журнал аудита, повторы одной и той же
    суммы историю не засоряют. История баланса РАСЧЁТОВ здесь не хранится:
    она целиком выводится из расходов/платежей (accounting.counterparty_ledger()).
    """
    __tablename__ = "counterparty_balance_snapshot"

    id: Mapped[int] = mapped_column(primary_key=True)
    counterparty_id: Mapped[int] = mapped_column(ForeignKey("counterparty.id", ondelete="CASCADE"), index=True)
    recorded_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow)  # UTC, как external_balance_updated_at
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2))

    counterparty: Mapped["Counterparty"] = relationship(back_populates="balance_snapshots")


class CounterpartyApiCredential(Base):
    """
    Реквизиты подключения к API контрагента (см. CounterpartyApiProvider
    выше) — отдельная таблица, а не поля на Counterparty напрямую: тот же
    принцип, что и у BankApiCredential (не нужны, пока api_provider —
    NONE, содержат секрет). Не более одной записи на контрагента
    (counterparty_id уникален).

    Поля названы ОБЩО (login/secret_encrypted/extra), а не под конкретного
    провайдера — у SMS Aero это email/api_key/подпись отправителя, у
    Beget — логин/пароль хостинг-аккаунта (extra не используется); при
    следующем провайдере с похожей формой кредов (ожидаемо — ТНС-Энерго)
    новой миграции под ещё одну пару колонок не потребуется.

    secret_encrypted — зашифрован Fernet (app/bank_api/crypto), не
    хэширован: секрет нужно расшифровывать обратно перед каждым запросом
    к провайдеру.
    """
    __tablename__ = "counterparty_api_credential"

    id: Mapped[int] = mapped_column(primary_key=True)
    counterparty_id: Mapped[int] = mapped_column(ForeignKey("counterparty.id", ondelete="CASCADE"), unique=True)
    login: Mapped[str | None] = mapped_column(String(255))
    secret_encrypted: Mapped[str | None] = mapped_column(Text)
    extra: Mapped[str | None] = mapped_column(String(255))

    counterparty: Mapped["Counterparty"] = relationship(back_populates="api_credential")


class CourtSection(Base):
    """
    Судебный участок (мировой судья) или суд — реквизиты для взыскания
    задолженности через суд (app/legal_docs.py: раздел «Делопроизводство»).
    Автоматически определить нужный участок по адресу должника нельзя (нет
    открытого API с привязкой «адрес → участок») — правление один раз
    вносит сюда участок, узнав его официально (напр. через mirsudrf.ru по
    адресу должника), и дальше он переиспользуется для всех должников
    этого же участка (см. Person.court_section_id) либо как участок по
    месту нахождения самого кооператива (Cooperative.default_court_section_id).
    """
    __tablename__ = "court_section"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(255))  # напр. «Судебный участок №5 Тверского судебного района г. Твери»
    court_address: Mapped[str | None] = mapped_column(Text)  # адрес суда — для шапки иска и конвертов

    # Реквизиты уплаты госпошлины (получатель — территориальный орган
    # Федерального казначейства, не сам суд) — свободные текстовые поля:
    # председатель переносит их из официального источника (сайт суда/ФНС),
    # проверять/парсить их здесь не имеет смысла.
    treasury_payee: Mapped[str | None] = mapped_column(String(255))
    treasury_inn: Mapped[str | None] = mapped_column(String(12))
    treasury_kpp: Mapped[str | None] = mapped_column(String(9))
    treasury_bank: Mapped[str | None] = mapped_column(String(255))
    treasury_account: Mapped[str | None] = mapped_column(String(30))  # с пробелами-разрядами, как р/с
    treasury_bik: Mapped[str | None] = mapped_column(String(9))
    treasury_correspondent_account: Mapped[str | None] = mapped_column(String(30))
    treasury_oktmo: Mapped[str | None] = mapped_column(String(11))
    treasury_kbk: Mapped[str | None] = mapped_column(String(20))  # КБК госпошлины по гражданским делам
    comment: Mapped[str | None] = mapped_column(Text)


class Expense(Base):
    """Расход кооператива в адрес контрагента (снег, дорога, обслуживание и т.д.).
    documents — подтверждающие документы (счета/акты от контрагента),
    их может быть НЕСКОЛЬКО на один расход: в жизни услуга иногда
    оформляется контрагентом сразу двумя УПД (например регистрация домена
    отдельным документом и аренда ПО веб-панели для его DNS — другим), а
    кооператив всё равно ведёт это одной строкой расхода. См.
    Document.expense_id — обратная сторона связи."""
    __tablename__ = "expense"

    id: Mapped[int] = mapped_column(primary_key=True)
    counterparty_id: Mapped[int] = mapped_column(ForeignKey("counterparty.id"), index=True)
    date: Mapped[dt.date] = mapped_column(Date)
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    category: Mapped[str | None] = mapped_column(String(100))
    description: Mapped[str | None] = mapped_column(Text)
    kind: Mapped[ExpenseKind] = mapped_column(Enum(ExpenseKind), default=ExpenseKind.CHARGE, server_default=ExpenseKind.CHARGE.value)
    # Срок оплаты из счёта (сейчас — ТНС из почты, app/tns_mail.py): пока
    # расход не оплачен, он под колокольчиком правления (app/attention.py).
    due_date: Mapped[dt.date | None] = mapped_column(Date)
    # Позиция сметы, по которой прошёл расход (см. «Смета и факт» на
    # странице «Финансы за год», app/year_report.py). Пока не задана —
    # позиция подбирается автоматически при показе; off_budget=True —
    # председатель явно отметил расход как «вне сметы», не подбирать.
    budget_item_id: Mapped[int | None] = mapped_column(ForeignKey("budget_item.id", ondelete="SET NULL"), index=True)
    off_budget: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("0"))
    # Трата вне сметы (или по позиции «не было в смете»), вынесенная на
    # последующее одобрение общим собранием следующего года: отмечается в
    # «Планировании сметы» следующего года, список — в годовом отчёте
    # председателя (app/budget_plan.py: retro_candidates).
    retro_approval: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("0"))
    # Платёж, заведённый ВМЕСТЕ с этим расходом при разнесении на странице
    # «Финансы за год» (по строке выписки или «оплачено не через банк»).
    # По нему «Отменить разнесение» удаляет всю пачку — все расходы с тем же
    # платежом (позиции одного заказа) и сам платёж, и строка выписки снова
    # свободна. У расходов, заведённых вручную, — пусто.
    booked_payment_id: Mapped[int | None] = mapped_column(
        ForeignKey("counterparty_payment.id", ondelete="SET NULL"), index=True,
    )
    # Кому из людей начислена/выплачена сумма (оплата труда председателю,
    # наличные исполнителю за покос и т.п.) — необязательно; контрагент при
    # этом остаётся (наличные — «Оплачено не через банк», начисление к
    # выплате — контрагент на имя человека).
    person_id: Mapped[int | None] = mapped_column(ForeignKey("person.id", ondelete="SET NULL"), index=True)

    counterparty: Mapped["Counterparty"] = relationship(back_populates="expenses")
    budget_item: Mapped["BudgetItem | None"] = relationship()
    booked_payment: Mapped["CounterpartyPayment | None"] = relationship(foreign_keys=[booked_payment_id])
    person: Mapped["Person | None"] = relationship(foreign_keys=[person_id])
    documents: Mapped[list["Document"]] = relationship(back_populates="expense", order_by="Document.id")
    allocations: Mapped[list["ExpenseAllocation"]] = relationship(
        back_populates="expense", cascade="all, delete-orphan"
    )


class CounterpartyPayment(Base):
    """
    Платёж кооператива контрагенту — зеркало Payment (там платят кооперативу,
    здесь платит кооператив). Реальное списание денег: см.
    accounting.pay_counterparty(), который на создании такого платежа уменьшает
    CounterpartyPayment.bank_account.balance на сумму платежа — если только
    adjusts_bank_balance не выключен явно (см. ниже).
    document_id — платёжный документ (платёжка/квитанция), в отличие от
    Expense.documents (те — счета/акты, подтверждающие сам факт задолженности).
    """
    __tablename__ = "counterparty_payment"

    id: Mapped[int] = mapped_column(primary_key=True)
    counterparty_id: Mapped[int] = mapped_column(ForeignKey("counterparty.id"), index=True)
    bank_account_id: Mapped[int | None] = mapped_column(ForeignKey("bank_account.id", ondelete="SET NULL"), index=True)
    date: Mapped[dt.date] = mapped_column(Date, index=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    document_id: Mapped[int | None] = mapped_column(ForeignKey("document.id", ondelete="SET NULL"), index=True)
    # Альтернатива document_id — вместо прикрепления скана платёжного
    # поручения можно сослаться на уже загруженную строку выписки банка
    # (BankStatementLine, direction == "debit") как на подтверждение факта
    # платежа. Одна строка выписки может быть привязана только к одному
    # платежу — проверяется на уровне роута (app/counterparties.py), не
    # здесь (как и у matched_payment_id на самой BankStatementLine — тот же
    # принцип для зачислений от членов).
    bank_statement_line_id: Mapped[int | None] = mapped_column(
        ForeignKey("bank_statement_line.id", ondelete="SET NULL"), index=True,
    )
    comment: Mapped[str | None] = mapped_column(Text)
    # По умолчанию True — обычный случай, платёж вносится сразу и реально
    # списывается со счёта (см. pay_counterparty). False — платёж вносится
    # задним числом только для сохранности истории (деньги были списаны с
    # реального счёта раньше, до появления этой записи в системе) —
    # bank_account.balance в этом случае трогать не нужно, он их уже не
    # содержит. Флаг запоминается на самом платеже (а не передаётся заново
    # при каждой операции), чтобы edit_counterparty_payment/
    # reverse_counterparty_payment знали, был ли эффект на баланс, который
    # нужно отменять/переносить.
    adjusts_bank_balance: Mapped[bool] = mapped_column(Boolean, default=True)

    # Отменяющая проводка (сторно): если платёж реально ушёл в банк, но
    # обнаружилась ошибка в реквизитах/организации и деньги вернулись —
    # исходный платёж НЕ трогается (виден в истории как есть), а рядом
    # создаётся новая запись с отрицательной суммой, ссылающаяся сюда через
    # reverses_payment_id. См. accounting.reverse_counterparty_payment().
    reverses_payment_id: Mapped[int | None] = mapped_column(
        ForeignKey("counterparty_payment.id", ondelete="SET NULL"), index=True
    )
    reverses: Mapped["CounterpartyPayment | None"] = relationship(
        remote_side="CounterpartyPayment.id", foreign_keys=[reverses_payment_id], back_populates="reversed_by"
    )
    reversed_by: Mapped[list["CounterpartyPayment"]] = relationship(
        foreign_keys=[reverses_payment_id], back_populates="reverses"
    )

    counterparty: Mapped["Counterparty"] = relationship(back_populates="payments")
    bank_account: Mapped["BankAccount | None"] = relationship()
    bank_statement_line: Mapped["BankStatementLine | None"] = relationship()
    allocations: Mapped[list["ExpenseAllocation"]] = relationship(
        back_populates="payment", cascade="all, delete-orphan"
    )
    # Платежи на счета человека, погашенные этим зачётом встречных
    # требований (Payment.offset_settlement_id, см. app/offsets.py).
    offset_payments: Mapped[list["Payment"]] = relationship(
        foreign_keys="Payment.offset_settlement_id", back_populates="offset_settlement")


class ExpenseAllocation(Base):
    """
    Разнесение платежа контрагенту по конкретному расходу — зеркало
    ChargeAllocation. Пересчитывается целиком заново (FIFO) функцией
    accounting.reallocate_counterparty_expenses() при каждом новом расходе
    или платеже по контрагенту — не редактируется вручную.
    """
    __tablename__ = "expense_allocation"
    __table_args__ = (Index("uq_expense_allocation_pair", "expense_id", "payment_id", unique=True),)

    id: Mapped[int] = mapped_column(primary_key=True)
    expense_id: Mapped[int] = mapped_column(ForeignKey("expense.id", ondelete="CASCADE"), index=True)
    payment_id: Mapped[int] = mapped_column(ForeignKey("counterparty_payment.id", ondelete="CASCADE"), index=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2))

    expense: Mapped["Expense"] = relationship(back_populates="allocations")
    payment: Mapped["CounterpartyPayment"] = relationship(back_populates="allocations")


class ReconciliationAct(Base):
    """
    Акт сверки с контрагентом — периодическая сверка «сколько должны по
    нашим данным» vs «сколько по данным контрагента». Чисто информационная
    запись: на сумму расходов/платежей не влияет, только фиксирует факт
    сверки и позволяет увидеть расхождение, если оно есть.
    """
    __tablename__ = "reconciliation_act"

    id: Mapped[int] = mapped_column(primary_key=True)
    counterparty_id: Mapped[int] = mapped_column(ForeignKey("counterparty.id"), index=True)
    period_start: Mapped[dt.date] = mapped_column(Date)
    period_end: Mapped[dt.date] = mapped_column(Date)
    our_balance: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))            # наш расчёт на дату акта
    counterparty_balance: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))   # по данным контрагента
    document_id: Mapped[int | None] = mapped_column(ForeignKey("document.id", ondelete="SET NULL"), index=True)
    comment: Mapped[str | None] = mapped_column(Text)

    counterparty: Mapped["Counterparty"] = relationship(back_populates="reconciliation_acts")


# ---------------------------------------------------------------------------
# Документы и управление
# ---------------------------------------------------------------------------

class DocumentType(str, enum.Enum):
    CHARTER = "charter"
    ORDER = "order"
    ACT = "act"
    LETTER = "letter"
    PROTOCOL = "protocol"
    INVOICE = "invoice"
    UTD = "utd"  # УПД (универсальный передаточный документ) / счёт-фактура — налоговый документ от контрагента, отдельно от обычного "счёта" (invoice)
    STATEMENT = "statement"
    CERTIFICATE = "certificate"
    ESTIMATE = "estimate"
    REPORT = "report"
    AGREEMENT = "agreement"  # соглашение — не то же самое, что договор (см. CONTRACT), напр. соглашение о расторжении договора
    CONTRACT = "contract"    # договор — с подрядчиком/поставщиком и т.п.
    OTHER = "other"


class Document(Base):
    """Документ кооператива: устав, приказ, акт, письмо, протокол, счёт,
    выписка, справка, смета, отчёт и т.п.

    is_internal разделяет документы на общедоступные (видны всем вошедшим
    членам кооператива — прежнее поведение) и внутренние (видны только
    правлению, is_board()) — см. app/cooperative.documents.
    """
    __tablename__ = "document"

    id: Mapped[int] = mapped_column(primary_key=True)
    doc_type: Mapped[DocumentType] = mapped_column(Enum(DocumentType), index=True)
    number: Mapped[str | None] = mapped_column(String(50))
    date: Mapped[dt.date] = mapped_column(Date, index=True)
    title: Mapped[str] = mapped_column(String(255))
    file_path: Mapped[str | None] = mapped_column(String(500))
    file_name: Mapped[str | None] = mapped_column(String(500))  # оригинальное имя файла при загрузке
    comment: Mapped[str | None] = mapped_column(Text)
    is_internal: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    # Виден и скачивается без входа на сайт (устав и т. п.) — на странице
    # кооператива для гостя; только у не-внутреннего документа.
    is_public: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    counterparty_id: Mapped[int | None] = mapped_column(ForeignKey("counterparty.id", ondelete="SET NULL"), index=True)
    # Расход, к которому приложен этот документ (счёт/акт/УПД) — см.
    # Expense.documents: один расход может ссылаться на несколько
    # документов (несколько УПД под одну строку расхода). SET NULL — при
    # удалении расхода сам документ (файл) не пропадает, просто отвязывается.
    expense_id: Mapped[int | None] = mapped_column(ForeignKey("expense.id", ondelete="SET NULL"), index=True)

    counterparty: Mapped["Counterparty | None"] = relationship(back_populates="documents")
    expense: Mapped["Expense | None"] = relationship(back_populates="documents")


class BoardTerm(Base):
    """Созыв правления (избирается раз в 3 года)."""
    __tablename__ = "board_term"

    id: Mapped[int] = mapped_column(primary_key=True)
    start_date: Mapped[dt.date] = mapped_column(Date)
    end_date: Mapped[dt.date | None] = mapped_column(Date)
    elected_by_meeting_id: Mapped[int | None] = mapped_column(ForeignKey("general_meeting.id", ondelete="SET NULL"), index=True)

    elected_by_meeting: Mapped["GeneralMeeting | None"] = relationship()
    members: Mapped[list["BoardMember"]] = relationship(back_populates="term")


class BoardMember(Base):
    """Член правления в рамках конкретного созыва; председатель отмечается флагом."""
    __tablename__ = "board_member"

    id: Mapped[int] = mapped_column(primary_key=True)
    term_id: Mapped[int] = mapped_column(ForeignKey("board_term.id", ondelete="CASCADE"), index=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("person.id"), index=True)
    is_chairman: Mapped[bool] = mapped_column(Boolean, default=False)
    role: Mapped[str | None] = mapped_column(String(100))  # напр. "секретарь", "казначей"

    term: Mapped["BoardTerm"] = relationship(back_populates="members")
    person: Mapped["Person"] = relationship()

    __table_args__ = (
        UniqueConstraint("term_id", "person_id", name="uq_board_member_term_person"),
    )


class RevisionCommission(Base):
    """
    Ревизионная комиссия — избирается общим собранием отдельно от правления
    (обычно тем же протоколом, что и созыв правления, но формально это
    самостоятельный избранный орган со своим сроком полномочий — не входит
    в BoardTerm). По уставу её члены, как правило, не должны одновременно
    быть в правлении — это не проверяется в БД как жёсткое ограничение
    (составы уставов у кооперативов отличаются), только мягким
    предупреждением в UI при добавлении.
    """
    __tablename__ = "revision_commission"

    id: Mapped[int] = mapped_column(primary_key=True)
    start_date: Mapped[dt.date] = mapped_column(Date)
    end_date: Mapped[dt.date | None] = mapped_column(Date)
    elected_by_meeting_id: Mapped[int | None] = mapped_column(ForeignKey("general_meeting.id", ondelete="SET NULL"), index=True)

    elected_by_meeting: Mapped["GeneralMeeting | None"] = relationship()
    members: Mapped[list["RevisionCommissionMember"]] = relationship(back_populates="commission")


class RevisionCommissionMember(Base):
    """Член ревизионной комиссии в рамках созыва комиссии; is_chair — председатель комиссии."""
    __tablename__ = "revision_commission_member"

    id: Mapped[int] = mapped_column(primary_key=True)
    commission_id: Mapped[int] = mapped_column(ForeignKey("revision_commission.id", ondelete="CASCADE"), index=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("person.id"), index=True)
    is_chair: Mapped[bool] = mapped_column(Boolean, default=False)  # председатель ревизионной комиссии

    commission: Mapped["RevisionCommission"] = relationship(back_populates="members")
    person: Mapped["Person"] = relationship()

    __table_args__ = (
        UniqueConstraint("commission_id", "person_id", name="uq_revision_commission_member_commission_person"),
    )


class ElectionPosition(str, enum.Enum):
    BOARD = "board"                              # член правления
    REVISION_COMMISSION = "revision_commission"  # член ревизионной комиссии
    CHAIRMAN = "chairman"                        # председатель кооператива


class ElectionCandidacy(Base):
    """
    Самовыдвижение члена кооператива в выборный орган — из личного
    кабинета (см. app/elections.py). Выдвигаться может только собственник
    гаража НА ТЕРРИТОРИИ кооператива (Garage.outside_territory=False — за
    территорией не члены, отдельный договор), не в архиве и без даты
    выхода из членства в прошлом. Право проверяется и при показе: если
    человек продал гараж, его заявка просто перестаёт выводиться, а не
    удаляется — вернёт гараж, вернётся и заявка.

    Это лишь список желающих для правления и общего собрания — сами
    выборы по-прежнему оформляются созывом правления / составом комиссии
    по протоколу собрания (BoardTerm, RevisionCommission). Одна запись на
    (человек, должность): отзыв — удаление записи.
    """
    __tablename__ = "election_candidacy"

    id: Mapped[int] = mapped_column(primary_key=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("person.id", ondelete="CASCADE"), index=True)
    position: Mapped[ElectionPosition] = mapped_column(Enum(ElectionPosition), index=True)
    statement: Mapped[str | None] = mapped_column(Text)  # о себе / программа — по желанию
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.now)

    person: Mapped["Person"] = relationship()

    __table_args__ = (
        UniqueConstraint("person_id", "position", name="uq_election_candidacy_person_position"),
    )


class GeneralMeeting(Base):
    """Общее собрание членов кооператива (не реже раза в месяц)."""
    __tablename__ = "general_meeting"

    id: Mapped[int] = mapped_column(primary_key=True)
    date: Mapped[dt.date] = mapped_column(Date, index=True)
    agenda: Mapped[str | None] = mapped_column(Text)
    is_annual_report_meeting: Mapped[bool] = mapped_column(Boolean, default=False)

    secretary_person_id: Mapped[int | None] = mapped_column(ForeignKey("person.id", ondelete="SET NULL"), index=True)
    chairman_person_id: Mapped[int | None] = mapped_column(ForeignKey("person.id", ondelete="SET NULL"), index=True)
    protocol_document_id: Mapped[int | None] = mapped_column(ForeignKey("document.id", ondelete="SET NULL"), index=True)

    secretary: Mapped["Person | None"] = relationship(foreign_keys=[secretary_person_id])
    chairman: Mapped["Person | None"] = relationship(foreign_keys=[chairman_person_id])
    annual_report: Mapped["AnnualReport | None"] = relationship(back_populates="meeting")


class AnnualReport(Base):
    """Годовой отчёт председателя: отчёт по расходам, смета и взносы на
    следующий год. Готовится черновиком (собрание можно не указывать),
    показывается всем членам, утверждается на годовом отчётном собрании
    (GeneralMeeting.is_annual_report_meeting); meeting_id уникален: одно
    такое собрание — один отчёт. При утверждении смета N+1 и расчёт
    взносов замораживаются в snapshot (см. app/annual_reports.py)."""
    __tablename__ = "annual_report"

    STATUS_DRAFT = "draft"        # видит только правление
    STATUS_BOARD = "board"        # виден всем членам (черновик — только правлению)
    STATUS_APPROVED = "approved"  # утверждён собранием, смета и ставки заморожены

    id: Mapped[int] = mapped_column(primary_key=True)
    year: Mapped[int] = mapped_column(Integer, index=True)
    meeting_id: Mapped[int | None] = mapped_column(ForeignKey("general_meeting.id"), unique=True, index=True)
    status: Mapped[str] = mapped_column(String(16), default="draft", server_default="draft")
    approved_on: Mapped[dt.date | None] = mapped_column(Date)
    # Смета N+1 и расчёт взносов на момент утверждения (JSON): дальнейшие
    # правки «Планирования сметы» утверждённый отчёт не меняют.
    snapshot: Mapped[str | None] = mapped_column(Text)
    spending_report_document_id: Mapped[int | None] = mapped_column(ForeignKey("document.id", ondelete="SET NULL"), index=True)
    accounting_report_document_id: Mapped[int | None] = mapped_column(ForeignKey("document.id", ondelete="SET NULL"), index=True)
    budget_approved: Mapped[bool] = mapped_column(Boolean, default=False)
    budget_total: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    comment: Mapped[str | None] = mapped_column(Text)
    # Остаток средств на 1 января года отчёта. Пусто — берётся остаток на
    # конец из отчёта за прошлый год (app/cooperative_money.py); вписывают
    # один раз, в первом отчёте на сайте.
    opening_balance: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    # Слово председателя: что сделано за год — и линия развития: что
    # предлагается правлению и собранию на следующий год (к проекту сметы).
    summary_text: Mapped[str | None] = mapped_column(Text)
    development_text: Mapped[str | None] = mapped_column(Text)

    meeting: Mapped["GeneralMeeting | None"] = relationship(back_populates="annual_report")
    spending_report_document: Mapped["Document | None"] = relationship(foreign_keys=[spending_report_document_id])
    accounting_report_document: Mapped["Document | None"] = relationship(foreign_keys=[accounting_report_document_id])
    fee_rates: Mapped[list["FeeRate"]] = relationship(back_populates="annual_report", cascade="all, delete-orphan", order_by="FeeRate.id")


class FeeRate(Base):
    """Утверждённая ставка взноса/налога на конкретный год (руб. за м² или фиксированная)."""
    __tablename__ = "fee_rate"

    id: Mapped[int] = mapped_column(primary_key=True)
    annual_report_id: Mapped[int] = mapped_column(ForeignKey("annual_report.id", ondelete="CASCADE"), index=True)
    fee_type_id: Mapped[int] = mapped_column(ForeignKey("fee_type.id"), index=True)
    rate_per_sqm: Mapped[Decimal | None] = mapped_column(Numeric(10, 2))
    fixed_amount: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))

    annual_report: Mapped["AnnualReport"] = relationship(back_populates="fee_rates")
    fee_type: Mapped["FeeType"] = relationship()


class ExpenseCategory(Base):
    """Статья расходов — справочник «Финансов за год» (app/year_report.py):
    по ней группируются траты (Expense.category хранит НАЗВАНИЕ статьи,
    свободным текстом — исторически), у неё постоянный цвет на диаграммах и
    слова для автоподбора статьи по назначению платежа/наименованию.
    position — и порядок в списках, и приоритет автоподбора (первая
    совпавшая статья сверху вниз)."""
    __tablename__ = "expense_category"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    color: Mapped[str | None] = mapped_column(String(7))  # #rrggbb
    # Слова для автоподбора через запятую или с новой строки: слово
    # совпадает с началом слова в тексте («провод» — «проводки»); в кавычках
    # — только целиком («"фот"» — не «фотореле»).
    keywords: Mapped[str | None] = mapped_column(Text)
    position: Mapped[int] = mapped_column(Integer, default=0)
    # Не входит в смету по своей природе (земельный налог — отдельный взнос,
    # транзитом в ФНС): в «Смете и факте» показывается отдельно.
    outside_budget: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("0"))
    # Узкая статья: если в смете ровно одна позиция этой статьи — расход
    # относится к ней, даже без общих слов (комиссия банка → «платёжные
    # поручения»).
    budget_match_by_category: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("0"))
    # Статья по умолчанию («Прочее») — куда попадает всё неопознанное;
    # удалить её нельзя.
    is_default: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("0"))


class BudgetYear(Base):
    """Смета года целиком. carryover — какую её часть покрывает остаток
    прошлого года: эта сумма взносами не собирается
    (app/budget_plan.py: carryover_applied)."""
    __tablename__ = "budget_year"

    year: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    carryover: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=Decimal("0"))


class BudgetSection(Base):
    """Раздел сметы года и его назначение: членский (текущая деятельность —
    содержание, оплата труда, отчётность) или целевой (конкретное
    мероприятие, утверждённое собранием, — замена проводки, опоры).
    Отдельная таблица, а не поле позиций: смета перезагружается из CSV
    целиком (позиции пересоздаются), а тип раздела должен сохраниться.
    Строки нет — тип подбирается по названию раздела (см.
    app/year_report.py: guess_section_target)."""
    __tablename__ = "budget_section"

    id: Mapped[int] = mapped_column(primary_key=True)
    year: Mapped[int] = mapped_column(Integer, index=True)
    name: Mapped[str] = mapped_column(String(255))
    is_target: Mapped[bool] = mapped_column(Boolean, default=False)
    # Обоснование раздела: зачем он и откуда сумма — идёт в годовой отчёт
    # председателя рядом с проектом сметы.
    note: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (UniqueConstraint("year", "name", name="uq_budget_section_year_name"),)


class BudgetItem(Base):
    """Строка сметы на год (доходов и расходов кооператива) — раздел
    («Содержание кооператива», «Замена общей проводки»…) и статья в нём.
    Загружается из CSV целиком на год (см. app/year_report.py:
    import_budget — повторная загрузка заменяет смету этого года), на
    странице «Финансы за год» сравнивается с фактическими расходами."""
    __tablename__ = "budget_item"

    id: Mapped[int] = mapped_column(primary_key=True)
    year: Mapped[int] = mapped_column(Integer, index=True)
    section: Mapped[str] = mapped_column(String(255))
    name: Mapped[str] = mapped_column(Text)
    quantity: Mapped[Decimal | None] = mapped_column(Numeric(14, 3))
    price: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    position: Mapped[int] = mapped_column(Integer, default=0)
    # Позиция «возмещение человеку»: кооперативу не хватило денег вернуть
    # потраченное человеком за свой счёт (или выплатить начисленное) —
    # возмещение закладывается в смету следующего года. Факт по такой
    # позиции — выплаты этому человеку за год (см. year_report._plan_fact).
    person_id: Mapped[int | None] = mapped_column(ForeignKey("person.id", ondelete="SET NULL"))

    person: Mapped["Person | None"] = relationship()


# ---------------------------------------------------------------------------
# Электронное голосование (очно-заочное / заочное)
# ---------------------------------------------------------------------------

class VoteType(str, enum.Enum):
    IN_PERSON_AND_ABSENTEE = "in_person_and_absentee"  # очно-заочное — дополняет очную часть собрания
    ABSENTEE = "absentee"                               # заочное — без очной части вообще
    IN_PERSON = "in_person"                             # полностью очное — решение принято на собрании,
    # электронных вопросов/бюллетеней нет вовсе, единственный источник
    # результатов — прикреплённый при создании протокол (см. voting.py
    # create(): для этого типа Vote создаётся сразу в статусе CLOSED).


class VoteStatus(str, enum.Enum):
    DRAFT = "draft"    # формируется повестка, приём бюллетеней ещё не идёт
    OPEN = "open"       # приём бюллетеней идёт
    CLOSED = "closed"   # завершено, результаты зафиксированы, бюллетени больше не принимаются


class VoteChoice(str, enum.Enum):
    FOR = "for"
    AGAINST = "against"
    ABSTAIN = "abstain"


# Кворум — жёсткое правило, не настраивается за голосование: голосование
# правомочно, только если приняло участие строго больше половины от общего
# веса голосов кооператива (см. voting.quorum_met). Если кворума нет, ни
# один вопрос повестки не считается принятым, независимо от результатов.
QUORUM_THRESHOLD = Decimal("0.5")


class Vote(Base):
    """
    Голосование по одному или нескольким вопросам повестки — заочное,
    очно-заочное (альтернатива/дополнение очному собранию, когда не
    удаётся очно собрать всех собственников) или полностью очное
    (VoteType.IN_PERSON — решение уже принято на собрании, электронных
    вопросов/бюллетеней нет, результаты только в приложенном протоколе).
    Голосуют члены кооператива (владельцы гаражей); вес голоса человека =
    сумма его долей владения по всем гаражам (см. voting.person_voting_weight)
    — так что «1 гараж — 1 голос», а при нескольких собственниках гаража их
    голос делится ровно по их долям, без специального кода под этот случай.
    """
    __tablename__ = "vote"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(255))
    description: Mapped[str | None] = mapped_column(Text)
    voting_type: Mapped[VoteType] = mapped_column(Enum(VoteType), default=VoteType.ABSENTEE)
    status: Mapped[VoteStatus] = mapped_column(Enum(VoteStatus), default=VoteStatus.DRAFT, index=True)

    meeting_id: Mapped[int | None] = mapped_column(ForeignKey("general_meeting.id", ondelete="SET NULL"), index=True)

    opens_at: Mapped[dt.datetime] = mapped_column(DateTime)
    closes_at: Mapped[dt.datetime] = mapped_column(DateTime)
    closed_at: Mapped[dt.datetime | None] = mapped_column(DateTime)  # фактическое закрытие (может быть раньше closes_at)

    created_by_person_id: Mapped[int | None] = mapped_column(ForeignKey("person.id", ondelete="SET NULL"), index=True)
    protocol_document_id: Mapped[int | None] = mapped_column(ForeignKey("document.id", ondelete="SET NULL"), index=True)

    # Контрольные хеши журнала бюллетеней (см. app/vote_ledger.py и
    # VoteBallotEvent). registry_hash — снимок реестра голосующих (кто и с
    # каким весом) на момент открытия; genesis_hash — повестка + параметры +
    # registry_hash, рассылается членам при открытии; final_hash — голова
    # цепочки + итоги, рассылается при закрытии. final_total_weight — общий
    # вес голосов кооператива на момент закрытия: итоги закрытого голосования
    # считаются от него, а не от текущих долей (иначе смена собственника
    # гаража после закрытия «сдвигала» бы уже зафиксированный результат).
    # Все NULL — голосование создано/закрыто до появления журнала.
    registry_hash: Mapped[str | None] = mapped_column(String(64))
    genesis_hash: Mapped[str | None] = mapped_column(String(64))
    final_hash: Mapped[str | None] = mapped_column(String(64))
    final_hash_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    final_total_weight: Mapped[Decimal | None] = mapped_column(Numeric(10, 5))
    # Режим «один член — один голос» (вес каждого собственника = 1 вместо
    # суммы долей) — копируется из Cooperative.one_member_one_vote при
    # открытии и дальше не меняется; входит в genesis-хеш (только когда
    # True — чтобы хеши старых голосований не поменялись).
    one_member_one_vote: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")

    meeting: Mapped["GeneralMeeting | None"] = relationship()
    created_by: Mapped["Person | None"] = relationship()
    protocol_document: Mapped["Document | None"] = relationship()
    questions: Mapped[list["VoteQuestion"]] = relationship(back_populates="vote", cascade="all, delete-orphan", order_by="VoteQuestion.order")


class VoteQuestion(Base):
    """Один вопрос повестки в рамках голосования — со своим порогом принятия."""
    __tablename__ = "vote_question"

    id: Mapped[int] = mapped_column(primary_key=True)
    vote_id: Mapped[int] = mapped_column(ForeignKey("vote.id", ondelete="CASCADE"), index=True)
    order: Mapped[int] = mapped_column(Integer, default=0)
    text: Mapped[str] = mapped_column(Text)
    # Доля голосов "за" от ОБЩЕГО веса голосов кооператива (не от числа
    # проголосовавших), необходимая для принятия решения по этому вопросу —
    # 0.5 = простое большинство, 0.6667 ≈ квалифицированное большинство 2/3
    # и т.п. Устав может требовать разный порог для разных вопросов
    # повестки — задаётся здесь, а не жёстко в коде. Даже при формально
    # достаточной доле "за" вопрос не считается принятым, если по
    # голосованию в целом нет кворума (см. voting.question_results).
    majority_threshold: Mapped[Decimal] = mapped_column(Numeric(5, 4), default=Decimal("0.5"))

    vote: Mapped["Vote"] = relationship(back_populates="questions")
    ballots: Mapped[list["VoteBallot"]] = relationship(back_populates="question", cascade="all, delete-orphan")


class VoteBallot(Base):
    """
    Голос одного человека по одному вопросу. weight — вес на момент подачи
    (сумма долей владения этого человека по всем его гаражам) — фиксируется
    заново при каждой подаче/переголосовании, пока голосование открыто.
    Переголосование, пока Vote.status == OPEN, разрешено — обновляет ту же
    запись (upsert по (question_id, person_id)), не создаёт дубль; вся
    история подач — в неизменяемом журнале VoteBallotEvent.

    comment — необязательное текстовое обоснование голоса, ПУБЛИЧНОЕ
    (видно всем, не только правлению, и независимо от статуса голосования
    — в отличие от агрегированных итогов, которые до закрытия видны только
    правлению, см. voting.question_results): человек вправе аргументировать
    свою позицию перед остальными.
    """
    __tablename__ = "vote_ballot"

    id: Mapped[int] = mapped_column(primary_key=True)
    question_id: Mapped[int] = mapped_column(ForeignKey("vote_question.id", ondelete="CASCADE"), index=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("person.id"), index=True)
    choice: Mapped[VoteChoice] = mapped_column(Enum(VoteChoice))
    weight: Mapped[Decimal] = mapped_column(Numeric(8, 5))
    comment: Mapped[str | None] = mapped_column(Text)
    cast_at: Mapped[dt.datetime] = mapped_column(DateTime)

    question: Mapped["VoteQuestion"] = relationship(back_populates="ballots")
    person: Mapped["Person"] = relationship()

    __table_args__ = (
        UniqueConstraint("question_id", "person_id", name="uq_vote_ballot_question_person"),
    )


class VoteBallotEvent(Base):
    """
    Неизменяемый журнал подач бюллетеня (hash-цепочка) — см. app/vote_ledger.py.
    VoteBallot хранит только ТЕКУЩЕЕ состояние (переголосование перезаписывает
    строку), а здесь — каждая подача отдельной строкой: кто подал (сам член —
    source='self', председатель за него с бумажного бюллетеня — 'manual',
    перенос уже поданных голосов при внедрении журнала — 'migrated'), что
    выбрал по каждому вопросу, с каким весом. hash = sha256(prev_hash +
    канонический JSON полей), prev_hash первой записи = Vote.genesis_hash.
    Любая правка/удаление/вставка задним числом рвёт цепочку или расходится с
    Vote.final_hash, который уже разослан членам кооператива.

    Таблица только на добавление: в SQLite UPDATE/DELETE запрещены триггерами
    (миграция b7e2c19d4f60). ВНИМАНИЕ: batch_alter_table этой таблицы в
    будущих миграциях пересоздаёт её и теряет триггеры — их надо создать
    заново.
    """
    __tablename__ = "vote_ballot_event"

    id: Mapped[int] = mapped_column(primary_key=True)
    vote_id: Mapped[int] = mapped_column(ForeignKey("vote.id"), index=True)
    seq: Mapped[int] = mapped_column(Integer)
    person_id: Mapped[int] = mapped_column(ForeignKey("person.id"), index=True)
    # Без FK: запись историческая и неизменяемая — ondelete=SET NULL при
    # удалении учётки был бы UPDATE, который запрещён триггером.
    entered_by_user_id: Mapped[int | None] = mapped_column(Integer)
    source: Mapped[str] = mapped_column(String(16))
    payload: Mapped[str] = mapped_column(Text)
    weight: Mapped[Decimal] = mapped_column(Numeric(8, 5))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime)
    prev_hash: Mapped[str] = mapped_column(String(64))
    hash: Mapped[str] = mapped_column(String(64))

    person: Mapped["Person"] = relationship()

    __table_args__ = (
        UniqueConstraint("vote_id", "seq", name="uq_vote_ballot_event_vote_seq"),
    )


class ProposalStatus(str, enum.Enum):
    PENDING = "pending"    # ждёт решения правления
    APPROVED = "approved"  # правление одобрило — создан Vote-черновик (см. resulting_vote)
    REJECTED = "rejected"  # правление отклонило


# Срок, в течение которого правление должно рассмотреть предложенное членом
# кооператива голосование — см. proposals.resolve_if_due: решение подводится,
# как только проголосовали все члены текущего созыва правления, либо, если
# кто-то не проголосовал, по истечении этого срока с момента подачи.
PROPOSAL_REVIEW_PERIOD = dt.timedelta(days=7)


class VoteProposal(Base):
    """
    Предложение голосования от члена кооператива — формальный канал вынести
    вопрос на общее голосование, не будучи лично в правлении. Прежде чем
    стать официальным Vote с повесткой, предложение должно быть одобрено
    правлением (см. VoteProposalBoardBallot и proposals.resolve_if_due) —
    большинством ГОЛОСОВ ЧЛЕНОВ ПРАВЛЕНИЯ (по головам, а не по долям
    владения, в отличие от самого Vote). При одобрении автоматически
    создаётся Vote в статусе DRAFT с тем же названием/описанием —
    председателю остаётся сформировать повестку (вопросы) и открыть его
    обычным порядком (см. voting.py).

    Пока статус PENDING, председатель может поправить title/description
    (см. proposals.edit) — например, уточнить формулировку до решения
    правления.
    """
    __tablename__ = "vote_proposal"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(255))
    description: Mapped[str | None] = mapped_column(Text)
    status: Mapped[ProposalStatus] = mapped_column(Enum(ProposalStatus), default=ProposalStatus.PENDING, index=True)

    proposed_by_person_id: Mapped[int] = mapped_column(ForeignKey("person.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.now)
    decided_at: Mapped[dt.datetime | None] = mapped_column(DateTime)

    resulting_vote_id: Mapped[int | None] = mapped_column(ForeignKey("vote.id", ondelete="SET NULL"), index=True)

    proposed_by: Mapped["Person"] = relationship(foreign_keys=[proposed_by_person_id])
    resulting_vote: Mapped["Vote | None"] = relationship()
    board_ballots: Mapped[list["VoteProposalBoardBallot"]] = relationship(
        back_populates="proposal", cascade="all, delete-orphan",
    )


class VoteProposalBoardBallot(Base):
    """
    Голос одного члена правления «за/против/воздержался» вынесения
    предложения на общее голосование кооператива — все три варианта
    VoteChoice, как и в обычном голосовании (voting.py); «воздержался» не
    засчитывается ни в «за», ни в «против» при подведении итога (см.
    proposals.proposal_tally/resolve_if_due). Переголосование, пока
    предложение PENDING, разрешено — upsert по (proposal_id, person_id).

    comment — необязательное текстовое обоснование, ПУБЛИЧНОЕ (видно всем,
    не только правлению, независимо от статуса предложения) — как и у
    VoteBallot.comment.
    """
    __tablename__ = "vote_proposal_board_ballot"

    id: Mapped[int] = mapped_column(primary_key=True)
    proposal_id: Mapped[int] = mapped_column(ForeignKey("vote_proposal.id", ondelete="CASCADE"), index=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("person.id", ondelete="CASCADE"), index=True)
    choice: Mapped[VoteChoice] = mapped_column(Enum(VoteChoice))
    comment: Mapped[str | None] = mapped_column(Text)
    voted_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.now)

    proposal: Mapped["VoteProposal"] = relationship(back_populates="board_ballots")
    person: Mapped["Person"] = relationship()

    __table_args__ = (
        UniqueConstraint("proposal_id", "person_id", name="uq_vote_proposal_ballot_proposal_person"),
    )


# ---------------------------------------------------------------------------
# Заявления членов кооператива правлению
# ---------------------------------------------------------------------------

class ApplicationKind(str, enum.Enum):
    OWNERSHIP_CHANGE = "ownership_change"  # о смене собственника гаража
    CERTIFICATE = "certificate"            # о выдаче справки о владении гаражом
    CLAIM = "claim"                        # официальная претензия
    OTHER = "other"                        # иное заявление


class ApplicationStatus(str, enum.Enum):
    SUBMITTED = "submitted"  # подано, ждёт решения правления
    ANSWERED = "answered"    # правление дало ответ
    REJECTED = "rejected"    # правление отклонило


class Application(Base):
    """
    Заявление члена кооператива в правление — документ на бланке (см.
    app/applications.py). Подшивается и к заявителю (person_id), и к
    гаражу, по которому подано (garage_id) — видно на карточках обоих.

    body_html — текст из редактора на бланке, уже санитизированный
    (applications.sanitize_html) — шрифт/размер/выравнивание сохраняются
    inline-стилями. applicant_* — реквизиты заявителя НА МОМЕНТ ПОДАЧИ
    (ФИО, адрес, паспорт, телефон, номер гаража): заявление — документ,
    его шапка не должна меняться задним числом, когда человек потом
    поправит профиль или гараж перейдёт к другому собственнику.

    number — «<год>-<порядковый номер в году>», см. ApplicationCounter.
    Ответ правления (response_html) — тоже из редактора; при отклонении
    необязателен (причина).
    """
    __tablename__ = "application"

    id: Mapped[int] = mapped_column(primary_key=True)
    number: Mapped[str] = mapped_column(String(30), unique=True)
    kind: Mapped[ApplicationKind] = mapped_column(Enum(ApplicationKind), index=True)
    title: Mapped[str] = mapped_column(String(255))
    body_html: Mapped[str] = mapped_column(Text)
    status: Mapped[ApplicationStatus] = mapped_column(
        Enum(ApplicationStatus), default=ApplicationStatus.SUBMITTED, index=True
    )

    person_id: Mapped[int] = mapped_column(ForeignKey("person.id", ondelete="CASCADE"), index=True)
    garage_id: Mapped[int | None] = mapped_column(ForeignKey("garage.id", ondelete="SET NULL"), index=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.now, index=True)

    applicant_name: Mapped[str] = mapped_column(String(255))
    applicant_address: Mapped[str | None] = mapped_column(Text)
    applicant_passport: Mapped[str | None] = mapped_column(String(255))
    applicant_phone: Mapped[str | None] = mapped_column(String(255))
    garage_number: Mapped[str | None] = mapped_column(String(20))

    response_html: Mapped[str | None] = mapped_column(Text)
    decided_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    decided_by_person_id: Mapped[int | None] = mapped_column(ForeignKey("person.id", ondelete="SET NULL"))

    # Только для OWNERSHIP_CHANGE: сведения о новом собственнике, как их
    # указал заявитель — JSON-словарь (ключи — applications.NEW_OWNER_FIELDS),
    # печатаются на бланке таблицей. По ним правление проводит смену
    # собственника (applications.transfer) — тогда заполняются
    # new_owner_person_id (кто стал собственником — новая карточка или уже
    # существующий человек) и transferred_at.
    new_owner_data: Mapped[str | None] = mapped_column(Text)
    # Заявление подано на бумаге и заведено членом правления (applications.
    # register_paper): текста нет (body_html пустой), документ — скан
    # подписанного бланка (ApplicationAttachment.is_scan). NULL — написано
    # самим заявителем в редакторе на сайте.
    registered_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"))
    new_owner_person_id: Mapped[int | None] = mapped_column(ForeignKey("person.id", ondelete="SET NULL"))
    transferred_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    # Подано по шаблону «Бланков и шаблонов» (DocumentTemplate.for_members,
    # kind=OTHER): heading — заголовок документа из шаблона на момент
    # подачи («Жалоба», «Обращение»); NULL — по виду (KIND_HEADINGS).
    template_id: Mapped[int | None] = mapped_column(ForeignKey("document_template.id", ondelete="SET NULL"))
    heading: Mapped[str | None] = mapped_column(String(200))
    # Документ, оформленный по заявлению (documents.create?application_id=…,
    # documents.application_document_code): справка о владении гаражом
    # (CERTIFICATE) или договор о подключении к электросети (заявление по
    # шаблону с кодом power_application) — заявление при этом получает
    # ответ «готов». Удаление документа из журнала возвращает заявление на
    # рассмотрение.
    document_id: Mapped[int | None] = mapped_column(ForeignKey("issued_document.id", ondelete="SET NULL"))

    person: Mapped["Person"] = relationship(foreign_keys=[person_id])
    garage: Mapped["Garage | None"] = relationship()
    decided_by: Mapped["Person | None"] = relationship(foreign_keys=[decided_by_person_id])
    new_owner: Mapped["Person | None"] = relationship(foreign_keys=[new_owner_person_id])
    registered_by: Mapped["User | None"] = relationship(foreign_keys=[registered_by_user_id])
    document: Mapped["IssuedDocument | None"] = relationship()
    template: Mapped["DocumentTemplate | None"] = relationship()
    reads: Mapped[list["ApplicationRead"]] = relationship(
        back_populates="application", cascade="all, delete-orphan", order_by="ApplicationRead.read_at",
    )
    attachments: Mapped[list["ApplicationAttachment"]] = relationship(
        back_populates="application", cascade="all, delete-orphan", order_by="ApplicationAttachment.id",
    )

    @property
    def new_owner_dict(self) -> dict:
        return json.loads(self.new_owner_data) if self.new_owner_data else {}

    @property
    def is_paper(self) -> bool:
        return self.registered_by_user_id is not None

    @property
    def scans(self) -> list["ApplicationAttachment"]:
        return [a for a in self.attachments if a.is_scan]

    @property
    def extra_attachments(self) -> list["ApplicationAttachment"]:
        return [a for a in self.attachments if not a.is_scan]


class ApplicationAttachment(Base):
    """Приложенный к заявлению файл (скан договора, свидетельства и т.п.).
    При смене собственника по заявлению копируется в документы гаража
    (GarageDocumentPhoto) — отдельным файлом, чтобы удаление документа
    гаража не задело заявление."""
    __tablename__ = "application_attachment"

    id: Mapped[int] = mapped_column(primary_key=True)
    application_id: Mapped[int] = mapped_column(ForeignKey("application.id", ondelete="CASCADE"), index=True)
    original_filename: Mapped[str] = mapped_column(String(255))
    file_path: Mapped[str] = mapped_column(String(500))
    # Скан самого подписанного бланка бумажного заявления (не приложение к нему).
    is_scan: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("0"))

    application: Mapped["Application"] = relationship(back_populates="attachments")

    @property
    def is_image(self) -> bool:
        return os.path.splitext(self.original_filename)[1].lower() in {".jpg", ".jpeg", ".png", ".gif", ".webp"}

    @property
    def is_pdf(self) -> bool:
        return self.original_filename.lower().endswith(".pdf")


class ApplicationRead(Base):
    """Отметка «ознакомлен» члена правления с заявлением — ставится
    автоматически при первом открытии карточки заявления членом правления
    (applications.detail), заявитель и правление видят, кто уже прочитал."""
    __tablename__ = "application_read"

    id: Mapped[int] = mapped_column(primary_key=True)
    application_id: Mapped[int] = mapped_column(ForeignKey("application.id", ondelete="CASCADE"), index=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("person.id", ondelete="CASCADE"), index=True)
    read_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.now)

    application: Mapped["Application"] = relationship(back_populates="reads")
    person: Mapped["Person"] = relationship()

    __table_args__ = (
        UniqueConstraint("application_id", "person_id", name="uq_application_read_application_person"),
    )


class DocumentTemplate(Base):
    """
    Шаблон документа на бланке кооператива (app/documents.py): объявления,
    справки, уведомления, информационные листы. Текст (body_html) и шапка
    справа (addressee_html) — HTML из того же редактора, что у заявлений,
    с подстановками вида {{ИНН}}, {{ФИО}} (documents.VARIABLES) —
    подставляются при создании документа по шаблону.

    recipient — кому документ: "none" (объявление, информационный лист),
    "person" (человек из реестра), "garage" (собственник + гараж).
    """
    __tablename__ = "document_template"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    title: Mapped[str] = mapped_column(String(200), default="")
    addressee_html: Mapped[str] = mapped_column(Text, default="")
    body_html: Mapped[str] = mapped_column(Text, default="")
    recipient: Mapped[str] = mapped_column(String(10), default="none")
    show_number: Mapped[bool] = mapped_column(Boolean, default=True)
    show_signature: Mapped[bool] = mapped_column(Boolean, default=True)
    signer_role: Mapped[str] = mapped_column(String(100), default="Председатель")
    code: Mapped[str | None] = mapped_column(String(40), unique=True)
    chairman_only: Mapped[bool] = mapped_column(Boolean, default=False)
    # Общедоступный бланк: открывается/скачивается без входа
    # (documents.public_*) — только с открытыми сведениями кооператива.
    is_public: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # Член кооператива может подать по этому шаблону заявление (жалобу,
    # обращение) в правление из личного кабинета (applications.create):
    # текст — из шаблона с его данными, шапка и подпись — заявления.
    for_members: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    is_archived: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.now)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.now, onupdate=dt.datetime.now)


class IssuedDocument(Base):
    """
    Документ, составленный по шаблону (или копией другого документа) —
    журнал «Бланков и шаблонов». Хранится текст на момент составления
    (подстановки уже выполнены, текст поправлен на бланке), повторная
    печать — того же текста. Номер «<год>-<N>» (DocumentCounter) — только
    если у шаблона show_number.
    """
    __tablename__ = "issued_document"

    id: Mapped[int] = mapped_column(primary_key=True)
    template_id: Mapped[int | None] = mapped_column(ForeignKey("document_template.id", ondelete="SET NULL"), index=True)
    number: Mapped[str | None] = mapped_column(String(30), unique=True)
    title: Mapped[str] = mapped_column(String(200), default="")
    addressee_html: Mapped[str] = mapped_column(Text, default="")
    body_html: Mapped[str] = mapped_column(Text)
    issued_at: Mapped[dt.date] = mapped_column(Date, index=True)
    person_id: Mapped[int | None] = mapped_column(ForeignKey("person.id", ondelete="SET NULL"), index=True)
    garage_id: Mapped[int | None] = mapped_column(ForeignKey("garage.id", ondelete="SET NULL"), index=True)
    # Договор купли-продажи (recipient="sale"): person — продавец,
    # buyer_person — покупатель (если он есть в реестре); договор видят оба.
    buyer_person_id: Mapped[int | None] = mapped_column(ForeignKey("person.id", ondelete="SET NULL"), index=True)
    # Письмо контрагенту (recipient="contractor") — видно в его карточке.
    counterparty_id: Mapped[int | None] = mapped_column(ForeignKey("counterparty.id", ondelete="SET NULL"), index=True)
    show_signature: Mapped[bool] = mapped_column(Boolean, default=True)
    signer_role: Mapped[str] = mapped_column(String(100), default="Председатель")
    signer_person_id: Mapped[int | None] = mapped_column(ForeignKey("person.id", ondelete="SET NULL"))
    created_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.now)

    template: Mapped["DocumentTemplate | None"] = relationship()
    person: Mapped["Person | None"] = relationship(foreign_keys=[person_id])
    buyer: Mapped["Person | None"] = relationship(foreign_keys=[buyer_person_id])
    counterparty: Mapped["Counterparty | None"] = relationship()
    garage: Mapped["Garage | None"] = relationship()
    signer: Mapped["Person | None"] = relationship(foreign_keys=[signer_person_id])


class DocumentCounter(Base):
    """Последний номер документа из «Бланков и шаблонов» за год — номер не
    переиспользуется, даже если документ удалят."""
    __tablename__ = "document_counter"

    year: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    last_number: Mapped[int] = mapped_column(Integer, default=0)


class ApplicationCounter(Base):
    """Последний выданный номер заявления за год — как PostalLetterCounter:
    номер не переиспользуется, даже если заявление потом удалят."""
    __tablename__ = "application_counter"

    year: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    last_number: Mapped[int] = mapped_column(Integer, default=0)


# ---------------------------------------------------------------------------
# Люди
# ---------------------------------------------------------------------------

def garage_number_key(number: str | None) -> tuple:
    """Ключ сортировки номеров гаражей «по-человечески»: номер — строка
    («2», «10», «61а», «1н»), и как строки «10» шёл бы раньше «2». Сначала
    по числу в начале номера, при равном — по всей строке (61, 61а, 62);
    номер без цифр — в конец."""
    number = number or ""
    match = re.match(r"\d+", number)
    return (int(match.group()) if match else float("inf"), number.lower())


def garage_sort_key(garage) -> tuple:
    """garage_number_key для объекта Garage — sorted(garages, key=garage_sort_key)."""
    return garage_number_key(garage.number)


def short_name_of(full_name: str) -> str:
    """«Иванов И.И.» из полного ФИО — см. Person.short_name; отдельной
    функцией для ФИО, сохранённого строкой (Application.applicant_name)."""
    parts = full_name.strip().split()
    if not parts:
        return full_name
    surname = parts[0]
    initials = ".".join(p[0] for p in parts[1:3]) + "." if len(parts) > 1 else ""
    return f"{surname} {initials}" if initials else surname


class Person(Base):
    """
    Физлицо: может быть собственником гаража, лицом для связи, членом
    правления и т.д. — одна и та же сущность используется во всех ролях.
    """
    __tablename__ = "person"

    id: Mapped[int] = mapped_column(primary_key=True)
    full_name: Mapped[str] = mapped_column(String(255), index=True)
    registration_address: Mapped[str | None] = mapped_column(Text)  # адрес прописки
    residence_address: Mapped[str | None] = mapped_column(Text)     # адрес проживания
    email: Mapped[str | None] = mapped_column(String(120))
    telegram: Mapped[str | None] = mapped_column(String(120))
    vk: Mapped[str | None] = mapped_column(String(120))
    # Изображение подписи (PNG с прозрачным фоном, app/facsimile.py) —
    # загружает сам председатель; вставляется в документы только галочкой.
    signature_png: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)
    # Расположение подписи на линии — JSON {"dx","dy","h"} в мм
    # (app/facsimile.py: SIGN_LAYOUT), регулируется ползунками.
    signature_layout: Mapped[str | None] = mapped_column(String(200))
    max_messenger: Mapped[str | None] = mapped_column(String(120))  # мессенджер "MAX" (VK) — имя атрибута не "max", чтобы не затенять builtin

    # Привязка Telegram-аккаунта для уведомлений (см. app/telegram_bot.py) —
    # ОТДЕЛЬНО от свободного текстового поля telegram выше (тот — просто
    # контакт "вот мой телеграм", показывается на карточке; этот —
    # numeric chat_id, полученный от Telegram после того, как человек сам
    # открыл диалог с ботом и отправил /start с одноразовым токеном, см.
    # telegram_link_token). Реальная отправка боту нужен именно chat_id —
    # написать по одному @username Bot API не даёт.
    telegram_chat_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    # Одноразовый токен для привязки (см. cabinet.telegram_link_start) —
    # зашивается в диплинк https://t.me/<bot>?start=<token>; scripts/poll_messengers.py
    # находит по нему человека, когда бот получает /start с этим токеном,
    # заполняет telegram_chat_id и сбрасывает токен в NULL (одноразовый).
    telegram_link_token: Mapped[str | None] = mapped_column(String(64), unique=True, index=True)
    # То же для MAX (app/max_bot.py): user_id человека в MAX из апдейта
    # bot_started (диплинк https://max.ru/<бот>?start=<токен>, см.
    # cabinet.max_link_start) — по нему бот пишет в личный диалог; токен
    # одноразовый, сбрасывается при привязке. Не путать с max_messenger выше
    # (просто контакт для карточки).
    max_user_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    max_link_token: Mapped[str | None] = mapped_column(String(64), unique=True, index=True)

    # Перевод взносов по СБП лично этому человеку (старшему или председателю) —
    # app/pay_to.py. Заполняет он сам в профиле; пусто — принимает только наличные.
    sbp_phone: Mapped[str | None] = mapped_column(String(30))
    sbp_bank: Mapped[str | None] = mapped_column(String(100))

    @property
    def short_name(self) -> str:
        """Фамилия и инициалы: «Иванов И.И.» — для официальных документов
        (подписи на печатных формах, подписи собственников под номером
        гаража и т.п.), где полное ФИО избыточно."""
        return short_name_of(self.full_name)

    birth_date: Mapped[dt.date | None] = mapped_column(Date)

    # паспортные данные РФ
    passport_series: Mapped[str | None] = mapped_column(String(4))
    passport_number: Mapped[str | None] = mapped_column(String(6))
    passport_issue_date: Mapped[dt.date | None] = mapped_column(Date)

    comment: Mapped[str | None] = mapped_column(Text)

    # Архив — человек скрыт из общих списков (умер, продал гараж и выбыл
    # и т.п.), но данные остаются доступны по прямой ссылке (карточка,
    # печатная выписка) — см. persons.py: archive_person/unarchive_person.
    # Синхронизировано с выбытием из собственников гаражей — при архивации
    # для каждого гаража, где человек СОвладелец, он автоматически убирается
    # из собственников (см. garages._remove_owner_and_redistribute) с этой
    # же причиной, доли оставшихся пересчитываются, остаток его лицевых
    # счетов по этому гаражу распределяется между ними пропорционально
    # новым долям. Если он был ЕДИНСТВЕННЫМ собственником — ничего не
    # трогается (ни GarageOwnership, ни лицевые счета) — гараж и счета
    # остаются как есть до появления нового собственника, автоматика
    # намеренно не решает, что делать в этом случае за председателя.
    is_archived: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    archived_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    archived_reason: Mapped[str | None] = mapped_column(Text)  # «умер», «продал гараж» и т.п.
    archived_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"))

    # членство в кооперативе (не у каждого Person обязательно есть — может быть просто контактным лицом)
    membership_start_date: Mapped[dt.date | None] = mapped_column(Date)
    membership_end_date: Mapped[dt.date | None] = mapped_column(Date)

    # управление: любой член кооператива может входить в правление и/или быть председателем.
    # is_accountant отдельно от созывов правления: бухгалтера общее собрание не избирает —
    # его назначает председатель (см. governance.py: set_accountant/unset_accountant), причём
    # бухгалтер не обязан быть членом правления вообще (может быть на аутсорсе).
    is_board_member: Mapped[bool] = mapped_column(Boolean, default=False)
    is_chairman: Mapped[bool] = mapped_column(Boolean, default=False)  # должен быть true максимум у одного Person
    is_accountant: Mapped[bool] = mapped_column(Boolean, default=False)

    # Судебный участок по последнему известному месту жительства — для
    # взыскания задолженности через суд (app/legal_docs.py). Правление
    # проставляет вручную, когда узнало официально; пока пусто — при
    # формировании иска/госпошлины используется участок по месту
    # нахождения кооператива (Cooperative.default_court_section_id).
    court_section_id: Mapped[int | None] = mapped_column(
        ForeignKey("court_section.id", ondelete="SET NULL"), index=True
    )
    court_section: Mapped["CourtSection | None"] = relationship()

    phones: Mapped[list["Phone"]] = relationship(back_populates="person", cascade="all, delete-orphan")
    revisions: Mapped[list["PersonDataRevision"]] = relationship(back_populates="person", cascade="all, delete-orphan")
    archived_by: Mapped["User | None"] = relationship(foreign_keys=[archived_by_user_id])

    __table_args__ = (
        Index("uq_single_chairman", "is_chairman", unique=True, sqlite_where=text("is_chairman = 1")),
    )


class Phone(Base):
    __tablename__ = "phone"

    id: Mapped[int] = mapped_column(primary_key=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("person.id", ondelete="CASCADE"), index=True)
    number: Mapped[str] = mapped_column(String(30))
    label: Mapped[str | None] = mapped_column(String(50))  # "мобильный", "рабочий"...

    person: Mapped["Person"] = relationship(back_populates="phones")

    @validates("number")
    def _format_number(self, key, value):
        return format_phone(value)


# ---------------------------------------------------------------------------
# Пользователи и роли (доступ к сайту)
# ---------------------------------------------------------------------------

class NotificationChannel(str, enum.Enum):
    EMAIL = "email"
    TELEGRAM = "telegram"
    WEBPUSH = "webpush"
    MAX = "max"


class RoleEnum(str, enum.Enum):
    CHAIRMAN = "chairman"     # председатель — полный доступ
    BOARD = "board"           # член правления — расширенный доступ
    ACCOUNTANT = "accountant"  # бухгалтер — доступ наравне с правлением (нужен для сверки/ведения счетов)
    MEMBER = "member"         # рядовой член кооператива — свой ЛС/профиль


class User(Base):
    """Учётная запись для входа на сайт. Привязана к Person (не каждый Person — пользователь)."""
    __tablename__ = "user"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(80), unique=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[RoleEnum] = mapped_column(Enum(RoleEnum), default=RoleEnum.MEMBER)
    person_id: Mapped[int | None] = mapped_column(ForeignKey("person.id", ondelete="SET NULL"), unique=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    # Администратор сайта: технические разделы (permissions.ADMIN_SECTIONS),
    # мастер настройки и опасные массовые операции — только у него, не у
    # председателя. Не роль (role выводится из должности в карточке человека,
    # permissions.sync_user_role), а отметка на учётной записи: админом может
    # быть кто угодно, в т.ч. служебная запись без карточки. Админов может
    # быть несколько; последнего снимают только командой на сервере
    # (scripts/set_admin.py).
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0", nullable=False)
    # Версия ключа шифрования файлов обмена оффлайн-страницы с сервером
    # (app/offline_transfer.py: transfer_key). Сам ключ не хранится — он
    # вычисляется из ключа шифрования секретов сайта, id и этой версии;
    # +1 — новый ключ (сброс пароля, отключение доступа: потеряли телефон).
    offline_transfer_key_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    # Технические разделы, которые админ сам убрал из своего меню (передал их
    # другому админу) — доступ остаётся, пропадают только пункты меню
    # (permissions.shows). Коды через запятую.
    hidden_sections: Mapped[str | None] = mapped_column(String(200))
    # Последний выбранный охват списков гаражей и людей (app/supervisors.py:
    # "mine" — гаражи, за которые человек старший, "seniors" — только
    # старшие, "all"). Пусто — «мои», если есть закреплённые гаражи.
    garages_scope: Mapped[str | None] = mapped_column(String(10))
    persons_scope: Mapped[str | None] = mapped_column(String(10))
    # Принудительная смена пароля при следующем входе — выставляется при
    # массовом создании учётных записей (setup_wizard.accounts_create),
    # где пароль генерируется автоматически и человек его не выбирал.
    # Снимается в auth.force_change_password при успешной смене.
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=False)
    # Неверные пароли подряд, пока пароль временный (must_change_password):
    # он из 4 цифр, поэтому после TEMP_PASSWORD_MAX_FAILURES (auth.py) вход
    # закрыт, пока правление не сбросит пароль. Удачный вход обнуляет.
    failed_login_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # Когда человеку при входе впервые показаны условия обработки
    # персональных данных (неактивная галочка на форме входа, см.
    # auth._complete_login и страницу main.pd_processing). Не согласие:
    # обработка ведётся на основании устава, согласие для неё не нужно.
    pd_notice_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    # Момент последнего опроса чата правления (см. app/board_chat.py) —
    # общий на все сообщения, не по каждому отдельно: этого достаточно для
    # бейджа непрочитанных (app/__init__.py: _inject_user). Обновляется
    # при каждом успешном GET /board-chat/messages, отдельного роута
    # "отметить прочитанным" не нужно.
    board_chat_read_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    # То же самое, но для чата ревизионной комиссии (app/revision_chat.py).
    revision_chat_read_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    # И для общего чата членов (app/member_chat.py).
    member_chat_read_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    # «К выплате людям» (Финансы за год, колокольчик) отмечено прочитанным:
    # отпечаток списка долгов на тот момент (year_report.owed_signature).
    # Пока долги те же — блок свёрнут, в колокольчике не считается; новый
    # долг или частичная выплата меняют отпечаток — снова «непрочитано».
    owed_seen_signature: Mapped[str | None] = mapped_column(String(64))

    # Кэш "непрочитано" в почте правления — ТОЛЬКО для POP3 (см.
    # MailboxPop3MessageState ниже и app/mailbox.py). У IMAP свои настоящие
    # флаги на сервере, общие на всех — там используется общий
    # MailboxSettings.unread_count, не это поле. POP3 таких флагов не
    # хранит вовсе, поэтому "прочитано" эмулируется персонально для
    # каждого члена правления, и счётчик тоже персональный. Обновляется
    # scripts/poll_mailbox.py и опортунистически в mailbox.inbox().
    pop3_mailbox_unread_count: Mapped[int] = mapped_column(Integer, default=0)

    # Присутствие в чате правления — для списка участников с онлайн/офлайн
    # статусом (app/board_chat.py: participants). last_seen_at обновляется
    # heartbeat'ом виджета (см. base.html: initChatWidget) пока у человека
    # открыта хоть одна страница сайта с виджетом, не только пока сам чат
    # открыт — "онлайн" считается по свежести этой отметки (см.
    # board_chat.ONLINE_THRESHOLD), отдельного поля is_online не нужно.
    # board_chat_open — открыта ли у ЭТОГО человека прямо сейчас панель
    # чата (не свёрнута ли в пузырь) — обновляется тем же heartbeat'ом при
    # открытии/закрытии панели. Устаревает вместе с last_seen_at: если
    # человек ушёл с сайта не закрыв панель явно (закрыл вкладку), запись
    # просто перестаёт быть "онлайн" и там, и там — сам board_chat_open
    # при этом не сбрасывается, но не показывается как актуальный статус.
    board_chat_last_seen_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    board_chat_open: Mapped[bool] = mapped_column(Boolean, default=False)

    # Подписка на уведомления о событиях сайта (см. app/notifications.py) —
    # способы доставки, можно несколько сразу (галочки в профиле, см.
    # app/cabinet.py: notification_settings); ни одного — уведомления не
    # приходят. Email проверяется против Person.email, telegram — против
    # Person.telegram_chat_id (привязка через бота, см. app/telegram_bot.py),
    # webpush — против наличия хотя бы одной WebPushSubscription (см.
    # app/webpush.py; подписок может быть несколько — разные браузеры и
    # устройства, рассылается во все). Канал, отмеченный, но не готовый к
    # отправке, просто пропускается (см. notifications.channel_is_ready).
    notify_via_email: Mapped[bool] = mapped_column(Boolean, default=True)
    notify_via_telegram: Mapped[bool] = mapped_column(Boolean, default=False)
    # MAX — против Person.max_user_id (привязка через бота MAX).
    notify_via_max: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # None — ещё не выбирал: галочка «Разрешить уведомления» на форме входа
    # (отмечена по умолчанию) включит push; False — сам отключил в профиле,
    # вход этот выбор не отменяет (см. auth._complete_login).
    notify_via_webpush: Mapped[bool | None] = mapped_column(Boolean, default=None)
    notify_charge: Mapped[bool] = mapped_column(Boolean, default=True)
    notify_payment: Mapped[bool] = mapped_column(Boolean, default=True)
    notify_news: Mapped[bool] = mapped_column(Boolean, default=True)
    notify_forum: Mapped[bool] = mapped_column(Boolean, default=True)
    notify_vote: Mapped[bool] = mapped_column(Boolean, default=True)
    notify_meeting: Mapped[bool] = mapped_column(Boolean, default=True)
    # Решение правления/председателя по собственной заявке — правке
    # данных профиля (PersonDataRevision) или предложению голосования.
    notify_my_requests: Mapped[bool] = mapped_column(Boolean, default=True)
    notify_documents: Mapped[bool] = mapped_column(Boolean, default=True)
    # Только для is_board() — см. scripts/board_chat_digest.py.
    notify_board_chat: Mapped[bool] = mapped_column(Boolean, default=True)
    # Общий чат (app/member_chat.py) — по желанию: чат всех членов, по
    # умолчанию достаточно числа на кнопке. member_chat_notified_at — когда
    # сообщили о непрочитанном; снова — только после того, как человек зашёл
    # в чат (notifications.run_member_chat_digest).
    notify_member_chat: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    member_chat_notified_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    # Кому уходят уведомления правления (группы событий журнала аудита,
    # сбои, новая почта) — не личная настройка, а состав групп
    # уведомлений: см. NotificationGroup ниже.
    # id последнего сообщения чата правления, о непрочтении которого уже
    # отправлено уведомление — без этой отметки board_chat_digest.py слал
    # бы повторное письмо на каждый свой запуск, пока сообщение остаётся
    # непрочитанным.
    board_chat_notified_message_id: Mapped[int | None] = mapped_column(Integer)

    person: Mapped["Person | None"] = relationship(foreign_keys=[person_id])


class News(Base):
    """Новостная лента на главной странице сайта (см. app/main.py: index()).
    Ведётся правлением через /news — председатель и члены правления могут
    добавлять, редактировать и удалять записи; рядовым членам и анонимным
    посетителям доступно только чтение (см. news.py)."""
    __tablename__ = "news"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(255))
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow)
    updated_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True, onupdate=dt.datetime.utcnow)
    author_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"), index=True)

    author: Mapped["User | None"] = relationship()
    attachments: Mapped[list["NewsAttachment"]] = relationship(
        back_populates="news", cascade="all, delete-orphan", order_by="NewsAttachment.id"
    )


class NewsAttachment(Base):
    """Фото или файл, прикреплённый к новости. Хранится под случайным именем
    в UPLOAD_FOLDER (см. app/uploads.py:save_upload), исходное имя — для
    отображения/скачивания.

    is_inline=False (по умолчанию) — классическое вложение через блок
    «Добавить фото или файлы» в форме, показывается отдельной галереей под
    текстом (см. news/view.html).
    is_inline=True — картинка, вставленная в САМ текст через кнопку
    «Вставить картинку» (AJAX-загрузка на лету, POST /news/attachments/upload,
    см. news.py), в галерею отдельно не выводится — она уже видна в теле
    статьи через ![](url) в markdown.

    news_id nullable — при создании через AJAX-загрузку картинка попадает в
    БД РАНЬШЕ, чем сохранена сама статья (её ещё может не существовать —
    пользователь только начал писать текст): news_id=None, «осиротевшее»
    вложение. При сохранении статьи (create/edit) news.py:
    _sync_inline_attachments() разбирает markdown в body, «забирает» в
    статью все is_inline-вложения, на которые там есть ссылка (и только
    свои — author_id == текущий пользователь), и удаляет ранее забранные
    inline-вложения, ссылку на которые из текста убрали. Вложения, так и
    не попавшие ни в одну статью (черновик закрыли не сохранив), чистит
    scripts/cleanup_orphan_attachments.py по cron — см. .sh-обёртку."""
    __tablename__ = "news_attachment"

    id: Mapped[int] = mapped_column(primary_key=True)
    news_id: Mapped[int | None] = mapped_column(ForeignKey("news.id", ondelete="CASCADE"), index=True)
    original_filename: Mapped[str] = mapped_column(String(255))
    stored_filename: Mapped[str] = mapped_column(String(255))
    content_type: Mapped[str | None] = mapped_column(String(100))
    is_inline: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    author_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"), index=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow, index=True)

    news: Mapped["News | None"] = relationship(back_populates="attachments")
    author: Mapped["User | None"] = relationship()

    @property
    def is_image(self) -> bool:
        ext = self.original_filename.rsplit(".", 1)[-1].lower() if "." in self.original_filename else ""
        return ext in {"jpg", "jpeg", "png", "gif", "webp"}


class BulletinCategory(str, enum.Enum):
    BUY = "buy"          # куплю
    SELL = "sell"        # продам
    RENT = "rent"        # сдам (предлагаю в аренду)
    LEASE = "lease"      # аренда (ищу что-то в аренду — пара к "сдам")
    SEEKING = "seeking"  # ищу (общее — не покупка/не аренда: человека, информацию и т.п.)
    SERVICES = "services"  # услуги


class BulletinPost(Base):
    """Доска объявлений на главной странице — общедоступная, как
    новостная лента (видна и анонимным посетителям сайта), но в отличие
    от новостей размещать объявления может любой ВОШЕДШИЙ пользователь,
    не только правление (см. app/bulletin.py). Автор может удалить своё
    объявление сам; правление — любое (модерация постфактум, без
    предварительного одобрения — по прямой просьбе).

    Контакт для связи — то, что автор сам решил указать В САМОМ
    объявлении (не подставляется автоматически из его карточки Person —
    иначе телефон/telegram члена утекли бы в открытый интернет без его
    явного решения на каждый конкретный случай).

    is_members_only — автор может пометить объявление видимым только
    вошедшим пользователям (напр. что-то внутрикооперативное, не для
    посторонних из интернета); по умолчанию объявление общедоступно, как
    и вся остальная доска."""
    __tablename__ = "bulletin_post"

    id: Mapped[int] = mapped_column(primary_key=True)
    category: Mapped[BulletinCategory] = mapped_column(Enum(BulletinCategory), index=True)
    title: Mapped[str] = mapped_column(String(255))
    description: Mapped[str] = mapped_column(Text)
    price: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    contact: Mapped[str] = mapped_column(String(255))
    is_members_only: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    author_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"), index=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow, index=True)

    author: Mapped["User | None"] = relationship()
    attachments: Mapped[list["BulletinAttachment"]] = relationship(
        back_populates="post", cascade="all, delete-orphan", order_by="BulletinAttachment.id"
    )


class BulletinAttachment(Base):
    """Картинка, вставленная в текст объявления (![](url) в markdown
    BulletinPost.description) — в отличие от NewsAttachment/WikiAttachment
    здесь нет отдельного «прикреплённого файла», не встроенного в текст:
    для объявления достаточно фото в самом тексте, is_inline всегда True.

    post_id nullable — картинка загружается по AJAX (см. bulletin.py:
    upload_inline_attachment) ДО сохранения самого объявления;
    _sync_inline_attachments в app/bulletin.py «забирает» осиротевшую
    свою же картинку при сохранении, cleanup_orphan_attachments.py по
    cron подчищает так и не сохранённые.

    Видимость файла при отдаче (см. bulletin.py: attachment()) наследуется
    от объявления: BulletinPost.is_members_only — та же логика, что и у
    самого объявления, иначе файл объявления «только для членов» был бы
    доступен по прямой ссылке в обход ограничения."""
    __tablename__ = "bulletin_attachment"

    id: Mapped[int] = mapped_column(primary_key=True)
    post_id: Mapped[int | None] = mapped_column(ForeignKey("bulletin_post.id", ondelete="CASCADE"), index=True)
    original_filename: Mapped[str] = mapped_column(String(255))
    stored_filename: Mapped[str] = mapped_column(String(255))
    content_type: Mapped[str | None] = mapped_column(String(100))
    is_inline: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    author_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"), index=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow, index=True)

    post: Mapped["BulletinPost | None"] = relationship(back_populates="attachments")
    author: Mapped["User | None"] = relationship()


class ForumTopic(Base):
    """Тема форума (`/forum/`) — свободное обсуждение любых вопросов
    членами кооператива, не привязанное к конкретному гаражу/собранию/
    другой сущности (по прямой просьбе). В отличие от доски объявлений
    (BulletinPost) форум НЕ общедоступен — виден только вошедшим (см.
    app/forum.py, все роуты под @login_required). Завести тему может
    любой вошедший; удалить свою тему может автор, любую — правление
    (модерация постфактум, без предварительного одобрения — тот же
    принцип, что и у доски объявлений).

    last_activity_at — время последнего сообщения в теме (обновляется при
    каждом ответе, см. forum.py: reply()) — список тем сортируется по
    нему, а не по created_at, чтобы недавно ожившие темы всплывали
    наверх, как в большинстве форумов.

    is_closed — правление закрыло тему для новых ответов (не удаляя её)."""
    __tablename__ = "forum_topic"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(255))
    author_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"), index=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow, index=True)
    last_activity_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow, index=True)
    is_closed: Mapped[bool] = mapped_column(Boolean, default=False)

    author: Mapped["User | None"] = relationship()
    posts: Mapped[list["ForumPost"]] = relationship(
        back_populates="topic", cascade="all, delete-orphan", order_by="ForumPost.created_at"
    )


class ForumPost(Base):
    """Сообщение внутри темы форума — и открывающее (создаётся вместе с
    темой, см. forum.py: create()), и последующие ответы: одна и та же
    модель на оба случая, чтобы не дублировать рендер markdown/вложений
    для «тела темы» отдельно от «ответов». Первое сообщение темы (по
    created_at) удаляется только вместе с темой целиком (см. forum.py:
    delete_topic) — иначе тема осталась бы без открывающего текста;
    остальные — по отдельности (см. delete_post).

    Правка текста — только своего сообщения (см. forum.py: edit_post) —
    в отличие от доски объявлений, здесь правление НЕ может редактировать
    чужой текст, только удалить (по прямой просьбе)."""
    __tablename__ = "forum_post"

    id: Mapped[int] = mapped_column(primary_key=True)
    topic_id: Mapped[int] = mapped_column(ForeignKey("forum_topic.id", ondelete="CASCADE"), index=True)
    body: Mapped[str] = mapped_column(Text)
    author_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"), index=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow, index=True)
    updated_at: Mapped[dt.datetime | None] = mapped_column(DateTime, onupdate=dt.datetime.utcnow)

    topic: Mapped["ForumTopic"] = relationship(back_populates="posts")
    author: Mapped["User | None"] = relationship()
    attachments: Mapped[list["ForumAttachment"]] = relationship(
        back_populates="post", cascade="all, delete-orphan", order_by="ForumAttachment.id"
    )


class ForumAttachment(Base):
    """Картинка, вставленная в текст сообщения форума (![](url) в markdown
    ForumPost.body) — 1-в-1 BulletinAttachment: is_inline всегда True, для
    форума тоже нет отдельного блока «прикреплённые файлы» — фото в
    тексте сообщения достаточно.

    post_id nullable — картинка загружается по AJAX (см. forum.py:
    upload_inline_attachment) ДО сохранения самого сообщения;
    _sync_inline_attachments в app/forum.py «забирает» осиротевшую свою
    же картинку при сохранении, cleanup_orphan_attachments.py по cron
    подчищает так и не сохранённые.

    Видимость при отдаче (см. forum.py: attachment()) — форум целиком
    только для вошедших, отдельной проверки видимости конкретного
    сообщения не нужно (в отличие от BulletinAttachment.is_members_only)."""
    __tablename__ = "forum_attachment"

    id: Mapped[int] = mapped_column(primary_key=True)
    post_id: Mapped[int | None] = mapped_column(ForeignKey("forum_post.id", ondelete="CASCADE"), index=True)
    original_filename: Mapped[str] = mapped_column(String(255))
    stored_filename: Mapped[str] = mapped_column(String(255))
    content_type: Mapped[str | None] = mapped_column(String(100))
    is_inline: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    author_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"), index=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow, index=True)

    post: Mapped["ForumPost | None"] = relationship(back_populates="attachments")
    author: Mapped["User | None"] = relationship()


class WikiPage(Base):
    """Вики кооператива: справочные заметки для правления и/или всех членов
    (параметры видеонаблюдения, структура сети, телефоны контрагентов и
    аварийных служб и т.п.) — в отличие от News (лента событий/объявлений),
    это не хронологический поток, а набор страниц-справок, которые
    правятся по мере необходимости.

    is_internal — тот же принцип, что у Document (см. выше): видимость
    настраивается ПО СТРАНИЦЕ, не глобально для всей вики — часть заметок
    (например, телефоны аварийных служб) уместно показывать всем членам,
    часть (пароли от видеонаблюдения) — только правлению. Редактируют в
    любом случае только правление (см. app/wiki.py), is_internal влияет
    только на то, кто может ЧИТАТЬ.

    parent_id — дерево разделов/подразделов (self-referencing FK, глубина
    не ограничена: подраздел может сам содержать подразделы). Раздел — это
    обычная WikiPage, просто с детьми: у него тоже может быть свой текст
    (не пустая папка-заглушка), и он так же создаётся/правится/удаляется,
    как любая страница (см. app/wiki.py: единая форма для всех уровней).
    ondelete="RESTRICT" — сознательно НЕ каскад: удаление раздела с
    непустыми подразделами запрещено на уровне БД (и явной проверкой в
    app/wiki.py:delete() с понятным сообщением до похода в БД) — иначе
    случайное удаление раздела верхнего уровня беззвучно снесло бы всё
    дерево под ним. Порядок сортировки — по алфавиту (WikiPage.title) на
    каждом уровне, без отдельного поля сортировки (не требовалось —
    можно добавить позже, не меняя структуру дерева).

    Раньше вместо дерева была плоская произвольная категория (свободный
    текст) — заменена деревом при переходе на иерархическую навигацию (см.
    миграцию add_wiki_page_tree: старые значения category стали корневыми
    разделами, существующие страницы этой категории — их детьми).

    slug — человекопонятный URL (/wiki/<slug> вместо /wiki/<id>), см.
    app/wiki.py:_slugify. Генерируется ОДИН РАЗ при создании страницы из
    заголовка (транслитерация, см. app/translit.py) и больше НЕ меняется
    при последующих правках заголовка — иначе уже сохранённые где-то
    (закладки, другие страницы вики, распечатки) ссылки переставали бы
    работать при каждом переименовании."""
    __tablename__ = "wiki_page"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(255))
    slug: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("wiki_page.id", ondelete="RESTRICT"), index=True)
    body: Mapped[str] = mapped_column(Text)  # markdown-исходник, тот же формат, что у News.body (см. news_format.py)
    is_internal: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow)
    updated_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True, onupdate=dt.datetime.utcnow)
    author_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"), index=True)
    updated_by_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"), index=True)
    # Удаление из интерфейса — мягкое: страница с вложениями и историей
    # остаётся в базе и восстанавливается из «Удалённых страниц» (app/wiki.py).
    # Все выборки страниц для показа фильтруют deleted_at IS NULL.
    deleted_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    deleted_by_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"), index=True)

    author: Mapped["User | None"] = relationship(foreign_keys=[author_id])
    updated_by: Mapped["User | None"] = relationship(foreign_keys=[updated_by_id])
    deleted_by: Mapped["User | None"] = relationship(foreign_keys=[deleted_by_id])
    parent: Mapped["WikiPage | None"] = relationship(remote_side=[id], back_populates="children")
    children: Mapped[list["WikiPage"]] = relationship(back_populates="parent", order_by="WikiPage.title")
    attachments: Mapped[list["WikiAttachment"]] = relationship(
        back_populates="page", cascade="all, delete-orphan", order_by="WikiAttachment.id"
    )
    revisions: Mapped[list["WikiPageRevision"]] = relationship(
        back_populates="page", cascade="all, delete-orphan", order_by="WikiPageRevision.id.desc()"
    )

    @property
    def live_children(self) -> list["WikiPage"]:
        return [c for c in self.children if c.deleted_at is None]


class WikiPageRevision(Base):
    """Прежняя версия страницы вики. Перед каждой правкой (и восстановлением
    старой версии) текущие заголовок, текст и видимость копируются сюда —
    так случайно стёртый текст можно вернуть со страницы «История».
    edited_at/edited_by — кто и когда написал ЭТУ версию (прежние
    updated_at/updated_by страницы), created_at — когда её заменили.
    Вложения не версионируются: inline-картинки, убранные из текста, не
    удаляются (app/wiki.py: _sync_inline_attachments), поэтому старая версия
    показывается со своими картинками."""
    __tablename__ = "wiki_page_revision"

    id: Mapped[int] = mapped_column(primary_key=True)
    page_id: Mapped[int] = mapped_column(ForeignKey("wiki_page.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(255))
    body: Mapped[str] = mapped_column(Text)
    is_internal: Mapped[bool] = mapped_column(Boolean, default=False)
    edited_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    edited_by_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"), index=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow)
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"), index=True)

    page: Mapped["WikiPage"] = relationship(back_populates="revisions")
    edited_by: Mapped["User | None"] = relationship(foreign_keys=[edited_by_id])
    created_by: Mapped["User | None"] = relationship(foreign_keys=[created_by_id])


class WikiAttachment(Base):
    """Файл, привязанный к странице вики — картинка, вставленная в текст
    (![](url) в markdown тела WikiPage.body), ИЛИ обычное скачиваемое
    вложение (например конфигурация устройства), не встроенное в текст.
    is_inline различает эти два случая — тот же приём, что у NewsAttachment.

    is_inline=True — картинка, вставленная в САМ текст через кнопку
    «Вставить картинку» (AJAX-загрузка на лету, POST /wiki/attachments/upload,
    см. wiki.py), в отдельном списке файлов внизу страницы не показывается —
    она уже видна в теле статьи через ![](url) в markdown.
    is_inline=False (по умолчанию) — классическое вложение через блок
    «Добавить файлы» в форме, показывается отдельным списком под текстом
    (см. wiki/view.html) — картинки среди них тоже открываются лайтбоксом,
    но в тексте страницы не встроены.

    page_id nullable — тот же приём, что у NewsAttachment: inline-картинка
    загружается на лету (AJAX) РАНЬШЕ, чем сохранена сама страница. При
    сохранении (create/edit) wiki.py: _sync_inline_attachments() разбирает
    markdown, «забирает» is_inline-вложения, на которые есть ссылка в новом
    body (и только свои — author_id), и удаляет ранее забранные inline,
    ссылку на которые убрали из текста (файлы is_inline=False эта функция
    не трогает — ими управляют чекбоксы remove_attachment, отдельная
    логика, см. news.py: _sync_inline_attachments — тот же приём).
    «Осиротевшие» (черновик так и не сохранён) чистит
    scripts/cleanup_orphan_attachments.py по cron, как и для News.

    Видимость файла при отдаче (см. wiki.py: attachment()) наследуется от
    страницы: WikiPage.is_internal — та же логика, что и у самой страницы,
    иначе файл во внутренней странице был бы доступен по прямой ссылке в
    обход ограничения."""
    __tablename__ = "wiki_attachment"

    id: Mapped[int] = mapped_column(primary_key=True)
    page_id: Mapped[int | None] = mapped_column(ForeignKey("wiki_page.id", ondelete="CASCADE"), index=True)
    original_filename: Mapped[str] = mapped_column(String(255))
    stored_filename: Mapped[str] = mapped_column(String(255))
    content_type: Mapped[str | None] = mapped_column(String(100))
    is_inline: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    author_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"), index=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow, index=True)

    page: Mapped["WikiPage | None"] = relationship(back_populates="attachments")
    author: Mapped["User | None"] = relationship()

    @property
    def is_image(self) -> bool:
        ext = self.original_filename.rsplit(".", 1)[-1].lower() if "." in self.original_filename else ""
        return ext in {"jpg", "jpeg", "png", "gif", "webp"}


def _delete_attachment_file(mapper, connection, target):
    """after_delete для NewsAttachment/WikiAttachment — убирает файл с диска
    вместе с удалением строки в БД. Один общий обработчик на оба вложения:
    покрывает удаление через чекбокс в форме, каскадное удаление при
    удалении новости/страницы вики и удаление «осиротевших» вложений по
    cron (scripts/cleanup_orphan_attachments.py) — раньше файлы на диске
    оставались висеть при любом из этих путей, теперь один хук для всех."""
    from flask import current_app
    import os
    try:
        folder = current_app.config["UPLOAD_FOLDER"]
    except RuntimeError:
        return  # нет активного контекста приложения — в норме такого не бывает
    try:
        os.remove(os.path.join(folder, target.stored_filename))
    except OSError:
        pass  # файла уже нет на диске — не страшно


class NewsGalleryImage(Base):
    """Галерея «подручных» картинок для новостей (app/news_gallery.py) —
    субботник, подорожание электроэнергии, собрание и т.п., чтобы не искать
    картинку каждый раз заново. В новость картинка не ссылкой, а КОПИЕЙ
    файла: «Из галереи» в форме новости создаёт обычное inline-вложение
    NewsAttachment (как «Вставить картинку»), поэтому новость, Telegram и
    MAX работают с ней как с любой другой, а удаление картинки из галереи
    не ломает старые новости. use_count/last_used_at — чтобы частые были
    первыми в окне выбора."""
    __tablename__ = "news_gallery_image"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(120))
    original_filename: Mapped[str] = mapped_column(String(255))
    stored_filename: Mapped[str] = mapped_column(String(255))
    content_type: Mapped[str | None] = mapped_column(String(100))
    use_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    last_used_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow)
    author_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"))


event.listen(NewsAttachment, "after_delete", _delete_attachment_file)
event.listen(NewsGalleryImage, "after_delete", _delete_attachment_file)
event.listen(WikiAttachment, "after_delete", _delete_attachment_file)
event.listen(BulletinAttachment, "after_delete", _delete_attachment_file)
event.listen(ForumAttachment, "after_delete", _delete_attachment_file)


# ---------------------------------------------------------------------------
# Гаражи
# ---------------------------------------------------------------------------

class Garage(Base):
    __tablename__ = "garage"

    id: Mapped[int] = mapped_column(primary_key=True)
    number: Mapped[str] = mapped_column(String(20), unique=True)
    area_sqm: Mapped[Decimal] = mapped_column(Numeric(8, 2))
    coefficient: Mapped[Decimal] = mapped_column(Numeric(4, 2), default=1)  # повышающий/понижающий коэффициент для начислений (напр. 2 — двойной гараж, 0.5 — маленький)
    land_privatized: Mapped[bool] = mapped_column(Boolean, default=False)
    # Гараж за территорией кооператива — не член кооператива, отдельный
    # договор: электроэнергия по тарифу для членов плюс потери в линии до
    # кооператива (ElectricitySettings.outside_line_loss_percent, см.
    # accounting.garage_electricity_rate), а какие взносы ему начислять —
    # решают правила начисления (accounting.fee_exclusion_reason).
    outside_territory: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # Гараж другого кооператива, попавший в реестр и на схему: проверка
    # старших о нём не напоминает (supervisors.coverage). Взносы — по правилам начисления.
    not_ours: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # Заброшенный гараж: взносы и земельный налог, если правила начисления не
    # говорят иного, не начисляются (accounting.fee_exclusion_reason), в сводки, оплату по гаражам, бланки
    # ведомостей и проверку старших не попадает. Прежние начисления и оплаты
    # остаются как были — отметку можно снять.
    abandoned: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # Отключён от электросети (счётчик остаётся — подключат снова): взносы по
    # умолчанию не начисляются, кроме земельного налога (accounting.fee_exclusion_reason),
    # показания не принимаются. В реестре, сводках и ведомостях гараж есть.
    power_off: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    cadastral_number: Mapped[str | None] = mapped_column(String(50))       # кадастровый номер гаража
    land_cadastral_number: Mapped[str | None] = mapped_column(String(50))  # кадастровый номер участка (если приватизирован)
    privatized_land_area: Mapped[Decimal | None] = mapped_column(Numeric(8, 2))  # площадь приватизированного участка, м²
    land_privatization_date: Mapped[dt.date | None] = mapped_column(Date)  # дата приватизации участка
    comment: Mapped[str | None] = mapped_column(Text)
    # К какому узлу дерева контрольных счётчиков подключена ветвь этого гаража
    # (см. ControlMeter) — NULL означает подключение напрямую к вводу, минуя
    # отслеживаемый контрольный счётчик; это поведение по умолчанию для всех
    # существующих гаражей.
    control_meter_id: Mapped[int | None] = mapped_column(ForeignKey("control_meter.id", ondelete="RESTRICT"), index=True)

    ownerships: Mapped[list["GarageOwnership"]] = relationship(back_populates="garage", cascade="all, delete-orphan")
    contacts: Mapped[list["GarageContact"]] = relationship(back_populates="garage", cascade="all, delete-orphan")
    photos: Mapped[list["GaragePhoto"]] = relationship(back_populates="garage", cascade="all, delete-orphan")
    document_photos: Mapped[list["GarageDocumentPhoto"]] = relationship(back_populates="garage", cascade="all, delete-orphan", order_by="GarageDocumentPhoto.created_at")
    meters: Mapped[list["ElectricityMeter"]] = relationship(back_populates="garage", cascade="all, delete-orphan")
    account: Mapped["PersonalAccount | None"] = relationship(back_populates="garage", uselist=False)
    charges: Mapped[list["Charge"]] = relationship(back_populates="garage", cascade="all, delete-orphan")
    payments: Mapped[list["Payment"]] = relationship(back_populates="garage", cascade="all, delete-orphan")
    control_meter: Mapped["ControlMeter | None"] = relationship(
        foreign_keys=[control_meter_id], back_populates="garages"
    )
    # Исключения из правил начисления для этого гаража (страница «Правила начисления»).
    fee_exceptions: Mapped[list["GarageFeeExclusion"]] = relationship(cascade="all, delete-orphan")
    # Контрольные узлы, физически запитанные через щиток ЭТОГО гаража, а не
    # через дерево ControlMeter (см. ControlMeter.parent_garage_id) — напр.
    # общее освещение, подключённое не к вводу и не к другому узлу, а прямо
    # к абонентскому счётчику конкретного гаража.
    supplied_control_meters: Mapped[list["ControlMeter"]] = relationship(
        foreign_keys="ControlMeter.parent_garage_id", back_populates="parent_garage"
    )


class GarageFeeExclusion(Base):
    """Исключение гаража из правила начисления взноса (app/charge_rules.py):
    charge=False — не начислять, True — начислять всегда."""
    __tablename__ = "garage_fee_exclusion"

    garage_id: Mapped[int] = mapped_column(ForeignKey("garage.id", ondelete="CASCADE"), primary_key=True)
    fee_type_id: Mapped[int] = mapped_column(ForeignKey("fee_type.id", ondelete="CASCADE"), primary_key=True)
    charge: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    reason: Mapped[str | None] = mapped_column(String(200))


class GarageMapShape(Base):
    """
    Фигура на схеме территории (страница «Схема», app/garage_map.py):
    контур бокса, проезд, здание или граница участка — многоугольник в
    координатах схемы (GarageMapSettings.width × height, y вниз).

    У бокса (kind="garage") первое ребро — points[0]→points[1] — сторона
    ворот: на схеме она отмечена, а в режиме правки её можно перенести на
    другое ребро. garage_id может быть пустым — контур нарисован, а гараж в
    реестр ещё не заведён (или стоит чужой, не наш) — тогда на схеме
    показывается label. Удаление гаража не удаляет контур, только отвязывает.
    """
    __tablename__ = "garage_map_shape"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(20), default="garage")  # garage / road / building / area / cable / utility
    garage_id: Mapped[int | None] = mapped_column(
        ForeignKey("garage.id", ondelete="SET NULL"), unique=True, index=True,
    )
    label: Mapped[str | None] = mapped_column(String(100))
    points: Mapped[str] = mapped_column(Text)  # JSON [[x, y], ...]
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    # Линия электропитания (kind="cable") — незамкнутая ломаная вдоль ряда;
    # phases — проложенные фазы: "A", "B", "C" или их сочетание ("ABC" — все три);
    # строчная буква — фаза через фотореле (фонари: включается только в темноте).
    phases: Mapped[str | None] = mapped_column(String(3))

    garage: Mapped["Garage | None"] = relationship()

    def point_list(self) -> list[list[float]]:
        try:
            return json.loads(self.points or "[]")
        except ValueError:
            return []


class GarageMapSettings(Base):
    """Общие параметры схемы (одна строка, id=1): размер полотна и подложка."""
    __tablename__ = "garage_map_settings"

    id: Mapped[int] = mapped_column(primary_key=True)
    width: Mapped[int] = mapped_column(Integer, default=1000)
    height: Mapped[int] = mapped_column(Integer, default=1000)
    # Подложка — снимок местности в UPLOAD_FOLDER, растягивается на всё полотно.
    background_file: Mapped[str | None] = mapped_column(String(500))
    background_opacity: Mapped[int] = mapped_column(Integer, default=50)  # 0–100 %


class GarageMapObject(Base):
    """
    Точечный объект на схеме территории: электрощит, фонарь, счётчик,
    рубильник или просто отметка — значок в точке (x, y) в координатах схемы,
    с названием, описанием «за что отвечает» и фотографиями.

    Привязка к учёту электричества — для щита/счётчика/рубильника:
    master=True — это главный (вводной) счётчик кооператива (показания —
    MasterMeterReading, страница «Электричество»); control_meter_id —
    контрольный счётчик ряда/узла (ControlMeter). Взаимоисключающие:
    при master=True control_meter_id игнорируется.

    Сетевые поля (IP с маской «192.168.2.151/24», MAC, имя в сети, модель,
    подключение uplink) — у Wi-Fi и у любого сетевого устройства (например,
    счётчик Sonoff POWCT, подключённый к хотспоту); у Wi-Fi ещё назначение net_role (router — роутер,
    hotspot — раздача Wi-Fi, bridge — Wi-Fi мост, repeater — репитер),
    uplink — устройство, к которому подключено (по этим связям схема рисует
    топологию сети), wiki_page — страница вики об устройстве, files —
    бэкапы настроек (загруженные руками и снятые сайтом с OpenWrt по ssh,
    app/net_backup.py).
    """
    __tablename__ = "garage_map_object"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(20), default="mark")  # panel / lamp / meter / switch (рубильник) / wifi / netswitch (коммутатор) / dvr / camera / mark
    x: Mapped[float] = mapped_column(Float, default=0)
    y: Mapped[float] = mapped_column(Float, default=0)
    title: Mapped[str | None] = mapped_column(String(200))
    description: Mapped[str | None] = mapped_column(Text)
    master: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    control_meter_id: Mapped[int | None] = mapped_column(
        ForeignKey("control_meter.id", ondelete="SET NULL"), index=True,
    )

    # Мощность фонаря, Вт — сумма по схеме заменяет ручной состав
    # освещения (ElectricitySettings.outdoor_lighting), см. accounting.outdoor_lighting.
    power_w: Mapped[int | None] = mapped_column(Integer)
    # Фаза вводного щита, от которой запитан фонарь ("A"/"B"/"C") — по ней
    # мониторинг фаз узнаёт мощность фонарей на фазе (electricity_monitor.phase_lights_w).
    phase: Mapped[str | None] = mapped_column(String(1))
    model: Mapped[str | None] = mapped_column(String(200))
    hostname: Mapped[str | None] = mapped_column(String(100))
    ip_address: Mapped[str | None] = mapped_column(String(50))
    mac: Mapped[str | None] = mapped_column(String(17))
    net_role: Mapped[str | None] = mapped_column(String(20))
    uplink_id: Mapped[int | None] = mapped_column(
        ForeignKey("garage_map_object.id", ondelete="SET NULL"), index=True,
    )
    wiki_page_id: Mapped[int | None] = mapped_column(ForeignKey("wiki_page.id", ondelete="SET NULL"), index=True)
    # Счётчик-монитор фазы Sonoff POWCT (страница мониторинга фаз) — карточка показывает его текущую мощность.
    power_device_id: Mapped[int | None] = mapped_column(
        ForeignKey("power_phase_device.id", ondelete="SET NULL"), index=True,
    )

    # Видеонаблюдение: регистратор (kind="dvr") и камера (kind="camera") из раздела «Видеонаблюдение».
    dvr_recorder_id: Mapped[int | None] = mapped_column(ForeignKey("dvr_recorder.id", ondelete="SET NULL"), index=True)
    dvr_camera_id: Mapped[int | None] = mapped_column(ForeignKey("dvr_camera.id", ondelete="SET NULL"), index=True)

    control_meter: Mapped["ControlMeter | None"] = relationship()
    power_device: Mapped["PowerPhaseDevice | None"] = relationship()
    # Доступ к самому устройству (DVRIP Xiongmai, порт 34567) для настройки с сайта; пароль — зашифрован.
    device_username: Mapped[str | None] = mapped_column(String(100))
    device_password_encrypted: Mapped[str | None] = mapped_column(Text)
    device_port: Mapped[int | None] = mapped_column(Integer)

    # Копии настроек OpenWrt (app/net_backup.py): net_backup — ключ сайта стоит
    # на устройстве, копия снимается раз в сутки; firmware — «OpenWrt 24.10.5»
    # на момент подключения; backup_forward — IP устройств, к которым ключ на
    # этом устройстве пускает дальше (permitopen, через запятую).
    net_backup: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    firmware: Mapped[str | None] = mapped_column(String(100))
    backup_forward: Mapped[str | None] = mapped_column(String(500))
    backup_checked_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    backup_ok_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    backup_error: Mapped[str | None] = mapped_column(Text)

    dvr_recorder: Mapped["DvrRecorder | None"] = relationship()
    dvr_camera: Mapped["DvrCamera | None"] = relationship()
    uplink: Mapped["GarageMapObject | None"] = relationship(remote_side=[id], back_populates="downlinks")
    downlinks: Mapped[list["GarageMapObject"]] = relationship(back_populates="uplink", order_by="GarageMapObject.id")
    wiki_page: Mapped["WikiPage | None"] = relationship()
    photos: Mapped[list["GarageMapObjectPhoto"]] = relationship(
        back_populates="object", cascade="all, delete-orphan", order_by="GarageMapObjectPhoto.id",
    )
    files: Mapped[list["GarageMapObjectFile"]] = relationship(
        back_populates="object", cascade="all, delete-orphan", order_by="GarageMapObjectFile.id",
    )


class GarageMapObjectPhoto(Base):
    """Фото объекта схемы (щита, фонаря…), файл — в UPLOAD_FOLDER."""
    __tablename__ = "garage_map_object_photo"

    id: Mapped[int] = mapped_column(primary_key=True)
    object_id: Mapped[int] = mapped_column(ForeignKey("garage_map_object.id", ondelete="CASCADE"), index=True)
    file_path: Mapped[str] = mapped_column(String(500))
    caption: Mapped[str | None] = mapped_column(String(255))

    object: Mapped["GarageMapObject"] = relationship(back_populates="photos")


class GarageMapObjectFile(Base):
    """Файл к объекту схемы — бэкап настроек роутера/точки доступа и т.п.
    Хранится в UPLOAD_FOLDER под случайным именем, отдаётся с исходным."""
    __tablename__ = "garage_map_object_file"

    id: Mapped[int] = mapped_column(primary_key=True)
    object_id: Mapped[int] = mapped_column(ForeignKey("garage_map_object.id", ondelete="CASCADE"), index=True)
    file_path: Mapped[str] = mapped_column(String(500))
    original_name: Mapped[str] = mapped_column(String(255))
    uploaded_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.now)
    # Снята сайтом (app/net_backup.py), а не загружена руками; content_hash —
    # отпечаток содержимого файлов архива (не самого архива), changes — что
    # поменялось с прошлой копии.
    auto: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    content_hash: Mapped[str | None] = mapped_column(String(64))
    changes: Mapped[str | None] = mapped_column(Text)

    object: Mapped["GarageMapObject"] = relationship(back_populates="files")


class GaragePhoto(Base):
    __tablename__ = "garage_photo"

    id: Mapped[int] = mapped_column(primary_key=True)
    garage_id: Mapped[int] = mapped_column(ForeignKey("garage.id", ondelete="CASCADE"), index=True)
    file_path: Mapped[str] = mapped_column(String(500))
    caption: Mapped[str | None] = mapped_column(String(255))

    garage: Mapped["Garage"] = relationship(back_populates="photos")


class GarageDocumentType(str, enum.Enum):
    TECHNICAL_PLAN = "technical_plan"
    USRN_EXTRACT = "usrn_extract"
    LAND_SURVEY = "land_survey"
    OTHER = "other"


class GarageDocumentPhoto(Base):
    """Фото/скан документа по гаражу (технический план, выписка из ЕГРН,
    межевание и т.п.) — в отличие от GaragePhoto (фото самого гаража как
    объекта), здесь именно документы, поэтому кроме картинок разрешён и
    PDF/DOC/XLS (см. garages.py: save_upload с DEFAULT_ALLOWED_EXT, не
    ALLOWED_PHOTO_EXT как у фото гаража).

    Загружать может собственник гаража или правление (is_owner_or_board,
    как у GarageContact) — такие документы обычно есть на руках именно у
    собственника (получены им в Росреестре), не у правления."""
    __tablename__ = "garage_document_photo"

    id: Mapped[int] = mapped_column(primary_key=True)
    garage_id: Mapped[int] = mapped_column(ForeignKey("garage.id", ondelete="CASCADE"), index=True)
    doc_type: Mapped[GarageDocumentType] = mapped_column(Enum(GarageDocumentType), default=GarageDocumentType.OTHER, index=True)
    original_filename: Mapped[str] = mapped_column(String(255))
    file_path: Mapped[str] = mapped_column(String(500))
    comment: Mapped[str | None] = mapped_column(String(255))
    author_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"), index=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow, index=True)

    garage: Mapped["Garage"] = relationship(back_populates="document_photos")
    author: Mapped["User | None"] = relationship()

    @property
    def is_image(self) -> bool:
        ext = self.original_filename.rsplit(".", 1)[-1].lower() if "." in self.original_filename else ""
        return ext in {"jpg", "jpeg", "png", "gif", "webp"}

    @property
    def is_pdf(self) -> bool:
        return self.original_filename.lower().endswith(".pdf")


class GarageOwnership(Base):
    """Доля владения гаражом (сумма долей по гаражу должна = 1)."""
    __tablename__ = "garage_ownership"

    id: Mapped[int] = mapped_column(primary_key=True)
    garage_id: Mapped[int] = mapped_column(ForeignKey("garage.id", ondelete="CASCADE"), index=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("person.id"), index=True)
    share: Mapped[Decimal] = mapped_column(Numeric(6, 5))  # напр. 0.5 = 50%

    garage: Mapped["Garage"] = relationship(back_populates="ownerships")
    person: Mapped["Person"] = relationship()

    __table_args__ = (
        UniqueConstraint("garage_id", "person_id", name="uq_ownership_garage_person"),
        CheckConstraint("share > 0 AND share <= 1", name="ck_share_range"),
    )


class GarageOwnershipEventType(str, enum.Enum):
    ADDED = "added"
    SHARE_CHANGED = "share_changed"
    REMOVED = "removed"


class GarageOwnershipEvent(Base):
    """
    Журнал изменений состава собственников гаража — добавление, изменение
    доли, выбытие (продал, умер, унаследовал и т.п.). Append-only, ничего
    не редактируется и не удаляется после записи.

    Это НЕ источник истины о текущих собственниках — для этого по-прежнему
    служит GarageOwnership, её семантика не меняется (там только
    актуальные владельцы, как и было раньше; весь остальной код —
    MemberAccount, доли начислений, страница гаража и т.д. — продолжает
    работать через неё без изменений). Здесь — только история: что
    произошло, когда, с какой долей и по какой причине (свободный
    комментарий), для печати и справки правлению. См.
    app/templates/garages/ownership_history.html.
    """
    __tablename__ = "garage_ownership_event"

    id: Mapped[int] = mapped_column(primary_key=True)
    garage_id: Mapped[int] = mapped_column(ForeignKey("garage.id", ondelete="CASCADE"), index=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("person.id", ondelete="CASCADE"), index=True)
    event_type: Mapped[GarageOwnershipEventType] = mapped_column(Enum(GarageOwnershipEventType))
    share: Mapped[Decimal | None] = mapped_column(Numeric(6, 5))  # доля ПОСЛЕ события; пусто для REMOVED
    comment: Mapped[str | None] = mapped_column(Text)  # причина: «продал», «умер», «унаследовал» и т.п.
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow, index=True)
    created_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"))

    garage: Mapped["Garage"] = relationship()
    person: Mapped["Person"] = relationship()
    created_by: Mapped["User | None"] = relationship()


class GarageContact(Base):
    """Лицо для связи по гаражу (может не быть собственником)."""
    __tablename__ = "garage_contact"

    id: Mapped[int] = mapped_column(primary_key=True)
    garage_id: Mapped[int] = mapped_column(ForeignKey("garage.id", ondelete="CASCADE"), index=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("person.id"), index=True)
    relation: Mapped[str | None] = mapped_column(String(100))  # "супруга", "доверенное лицо"...
    # Арендатор — арендует этот гараж: для связи по гаражу, но не
    # собственник; это и есть его отношение к гаражу (relation — только
    # уточнение), в сводке реестра людей считается отдельно.
    is_tenant: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")

    garage: Mapped["Garage"] = relationship(back_populates="contacts")
    person: Mapped["Person"] = relationship()


class GarageSupervisor(Base):
    """Старший по гаражам (ряду): за какие гаражи человек отвечает. Его
    списки гаражей и людей по умолчанию показывают только их (app/supervisors.py).
    Назначают председатель и админ."""
    __tablename__ = "garage_supervisor"
    __table_args__ = (UniqueConstraint("person_id", "garage_id", name="uq_garage_supervisor"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("person.id", ondelete="CASCADE"), index=True)
    garage_id: Mapped[int] = mapped_column(ForeignKey("garage.id", ondelete="CASCADE"), index=True)

    person: Mapped["Person"] = relationship()
    garage: Mapped["Garage"] = relationship()


# ---------------------------------------------------------------------------
# Электричество: счётчики/пломбы (история смен) и журнал показаний
# ---------------------------------------------------------------------------

class ElectricityMeter(Base):
    """
    Запись об установке/переустановке счётчика или переопломбировке на гараже.
    История ведётся по гаражу; актуальным считается последняя по дате (либо
    по id, если даты совпадают) запись для данного garage_id.
    """
    __tablename__ = "electricity_meter"

    id: Mapped[int] = mapped_column(primary_key=True)
    garage_id: Mapped[int] = mapped_column(ForeignKey("garage.id", ondelete="CASCADE"), index=True)
    meter_number: Mapped[str] = mapped_column(String(50))
    installed_date: Mapped[dt.date | None] = mapped_column(Date, index=True)
    sealed_date: Mapped[dt.date | None] = mapped_column(Date)
    initial_reading: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    meter_seal_number: Mapped[str | None] = mapped_column(String(50))       # пломба на счётчике
    breaker_seal_number: Mapped[str | None] = mapped_column(String(50))    # пломба на вводном автомате
    # Номер на старом счётчике написан от руки: распознавание по фото его
    # не ищет (рукописные цифры OCR читает неверно и узнаёт не тот счётчик),
    # и такие снимки не идут в обучающий набор номеров (app/meter_photos.py).
    serial_handwritten: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0", nullable=False)
    comment: Mapped[str | None] = mapped_column(Text)

    garage: Mapped["Garage"] = relationship(back_populates="meters")
    readings: Mapped[list["ElectricityReading"]] = relationship(back_populates="meter")


class ElectricityReading(Base):
    """Журнал учёта электроэнергии: показания конкретного счётчика на дату снятия."""
    __tablename__ = "electricity_reading"

    id: Mapped[int] = mapped_column(primary_key=True)
    meter_id: Mapped[int] = mapped_column(ForeignKey("electricity_meter.id", ondelete="CASCADE"), index=True)
    reading: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    reading_date: Mapped[dt.date] = mapped_column(Date, index=True)
    amount: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))  # автоматически: (показание - предыдущее) * тариф на дату
    tariff: Mapped[Decimal | None] = mapped_column(Numeric(10, 4))  # тариф ₽/кВт·ч, применённый при расчёте amount
    # Сколько кВт·ч из дельты этого показания вычтено как потребление
    # контрольных узлов, запитанных через щиток этого гаража (см.
    # ControlMeter.parent_garage_id, control_meters.garage_supplied_nodes_delta)
    # — сохраняется как есть на момент начисления, не пересчитывается позже.
    control_meter_deduction: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    # Сколько кВт·ч собственного потребления счётчика прибавлено к дельте
    # (гаражи за территорией, ElectricitySettings.meter_self_consumption_w)
    # — тоже фиксируется на момент начисления.
    meter_self_consumption: Mapped[Decimal | None] = mapped_column(Numeric(12, 3))
    comment: Mapped[str | None] = mapped_column(Text)

    meter: Mapped["ElectricityMeter"] = relationship(back_populates="readings")
    charge: Mapped["Charge | None"] = relationship(back_populates="reading", uselist=False)
    photo: Mapped["MeterPhoto | None"] = relationship(back_populates="reading", uselist=False)


class MeterPhoto(Base):
    """Фото счётчика, по которому внесены показания (app/meter_photos.py).

    Две роли: подтверждение показаний (фото видно в журнале показаний
    гаража) и обучающий набор — подтверждённые человеком цифры к снимку
    (scripts/export_meter_photos.py), чтобы позже дообучить распознавание
    на своих счётчиках. Поэтому хранится и то, что предложило
    распознавание (suggested_*), и сырые надписи OCR (ocr_tokens, JSON).

    Фото контрольного счётчика (только правление) — control_meter_id и
    control_reading_id вместо garage/meter/reading.

    reading_id и control_reading_id IS NULL — фото загружено, показания ещё не подтверждены;
    такие старше суток удаляются при следующей загрузке того же человека."""
    __tablename__ = "meter_photo"

    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.now, index=True)
    uploaded_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"), index=True)
    file_path: Mapped[str] = mapped_column(String(500))
    # Гараж/счётчик, к которому фото отнесено (узнан по номеру или выбран).
    garage_id: Mapped[int | None] = mapped_column(ForeignKey("garage.id", ondelete="SET NULL"), index=True)
    meter_id: Mapped[int | None] = mapped_column(ForeignKey("electricity_meter.id", ondelete="SET NULL"), index=True)
    reading_id: Mapped[int | None] = mapped_column(
        ForeignKey("electricity_reading.id", ondelete="SET NULL"), unique=True, index=True,
    )
    ocr_tokens: Mapped[str | None] = mapped_column(Text)
    ocr_error: Mapped[str | None] = mapped_column(Text)
    # Фото контрольного счётчика (вместо гаража): узел и его показание.
    control_meter_id: Mapped[int | None] = mapped_column(ForeignKey("control_meter.id", ondelete="SET NULL"), index=True)
    control_reading_id: Mapped[int | None] = mapped_column(
        ForeignKey("control_meter_reading.id", ondelete="SET NULL"), unique=True, index=True,
    )
    # Что нашло распознавание: номер счётчика (цифры с фото) и показания.
    suggested_meter_number: Mapped[str | None] = mapped_column(String(50))
    suggested_reading: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    # Дата съёмки из EXIF — подсказка даты снятия показаний правлению.
    taken_date: Mapped[dt.date | None] = mapped_column(Date)

    garage: Mapped["Garage | None"] = relationship()
    meter: Mapped["ElectricityMeter | None"] = relationship()
    reading: Mapped["ElectricityReading | None"] = relationship(back_populates="photo")
    control_meter: Mapped["ControlMeter | None"] = relationship()
    control_reading: Mapped["ControlMeterReading | None"] = relationship(back_populates="photo")


class ElectricityTariffKind(str, enum.Enum):
    """Раздельные тарифы: поставщик выставляет кооперативу свою ставку
    (SUPPLIER — по ней считается MasterMeterReading, «входящая» сумма
    долга перед поставщиком), кооператив выставляет счёт членам по своей,
    не обязательно совпадающей (MEMBER — по ней считается ElectricityReading/
    Charge, «исходящая» сумма начисления на лицевой счёт). Раньше это был
    один и тот же тариф на обе стороны — разделено по прямой просьбе."""
    SUPPLIER = "supplier"
    MEMBER = "member"


class ElectricityTariff(Base):
    """История тарифов на электроэнергию (руб/кВт·ч), отдельно для каждого
    kind (см. ElectricityTariffKind) — свой независимый список
    effective_date у поставщика и у кооператива. Действующим считается
    тариф этого kind с последней effective_date, не позже даты, на которую
    он ищется (см. accounting.current_tariff)."""
    __tablename__ = "electricity_tariff"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[ElectricityTariffKind] = mapped_column(Enum(ElectricityTariffKind), default=ElectricityTariffKind.MEMBER, index=True)
    rate: Mapped[Decimal] = mapped_column(Numeric(10, 4))
    effective_date: Mapped[dt.date] = mapped_column(Date, index=True)
    comment: Mapped[str | None] = mapped_column(Text)


class MasterMeterReading(Base):
    """
    Показания общего (вводного) счётчика кооператива — то, что реально
    приходит от энергосбытовой компании, для сверки с суммой начислений
    по гаражам. Ведётся помесячно правлением, с возможностью приложить
    документ (счёт/акт) от энергосбыта.

    Тариф — ссылка на actual запись в electricity_tariff (не копия числа),
    выбирается автоматически по месяцу оплаты. Сумма нигде не хранится —
    считается на лету как (текущие показания − предыдущие + потери) ×
    ставка тарифа.

    line_loss — потери в линии за этот месяц (кВт·ч), из счёта энергосбыта:
    сумма к оплате считается не по чистой дельте показаний, а по
    «начисленному объёму» = дельта + потери (энергосбыт добавляет потери
    на линии до счётчика кооператива к оплате отдельно от того, что
    физически показал счётчик). NULL — потери не указаны, считается как 0.
    """
    __tablename__ = "master_meter_reading"

    id: Mapped[int] = mapped_column(primary_key=True)
    year: Mapped[int] = mapped_column(Integer, index=True)
    month: Mapped[int] = mapped_column(Integer)  # 1-12
    reading_date: Mapped[dt.date] = mapped_column(Date, index=True)  # вычисляется из year/month (первое число месяца)
    reading: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    line_loss: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    amount: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))  # автоматически: (показание - предыдущее + потери) * тариф
    tariff_id: Mapped[int] = mapped_column(ForeignKey("electricity_tariff.id"), index=True)
    comment: Mapped[str | None] = mapped_column(Text)
    expense_id: Mapped[int | None] = mapped_column(
        ForeignKey("expense.id", ondelete="SET NULL"), unique=True, index=True
    )  # автоматически созданный расход перед поставщиком на сумму этого показания

    expense: Mapped["Expense | None"] = relationship()
    document_id: Mapped[int | None] = mapped_column(ForeignKey("document.id", ondelete="SET NULL"), index=True)

    tariff: Mapped["ElectricityTariff"] = relationship()
    document: Mapped["Document | None"] = relationship()


class ElectricitySettings(Base):
    """Настройки раздела «Электроэнергия» (одна запись) — прежде всего контрагент-поставщик."""
    __tablename__ = "electricity_settings"

    id: Mapped[int] = mapped_column(primary_key=True)
    supplier_id: Mapped[int | None] = mapped_column(ForeignKey("counterparty.id", ondelete="SET NULL"))
    # Потери в линии до кооператива, % — энергосбыт включает их в счёт
    # кооперативу, поэтому гаражам за территорией (Garage.outside_territory)
    # электроэнергия продаётся по тарифу для членов, увеличенному на этот %.
    outside_line_loss_percent: Mapped[Decimal] = mapped_column(Numeric(5, 2), default=Decimal("2.33"), server_default="2.33")
    # Собственное потребление прибора учёта, Вт: сам счётчик его не
    # учитывает, а кооператив за него платит. Гаражам за территорией
    # прибавляется к объёму по показаниям — Вт × часы с прошлых показаний
    # (accounting.meter_self_consumption_kwh); 0 — не начислять.
    meter_self_consumption_w: Mapped[Decimal] = mapped_column(Numeric(5, 2), default=Decimal("2"), server_default="2")
    # Наружное освещение (фонари на территории): состав светильников
    # «кол-во×Вт», через запятую — «3×50, 5×8» (accounting.parse_lighting).
    # Только для оценки в «Финансах за год» (сколько из счёта энергосбыта
    # уходит на освещение): мощность × тёмные часы (accounting.night_hours).
    outdoor_lighting: Mapped[str | None] = mapped_column(String(200))
    # Широта кооператива, ° — для длины ночи (фотореле: от заката до
    # восхода). По умолчанию — Ярославль.
    latitude: Mapped[Decimal] = mapped_column(Numeric(8, 5), default=Decimal("57.6"), server_default="57.6")

    supplier: Mapped["Counterparty | None"] = relationship()


class ControlMeter(Base):
    """
    Внутренний контрольный счётчик кооператива — узел дерева сверки
    (self-referencing FK, по образцу WikiPage.parent_id). НЕ формирует
    начислений — только показания для сверки: дельта показаний узла должна
    примерно совпадать с суммой дельт его непосредственных потребителей
    (дочерних узлов и/или подключённых гаражей), расхождение — это потери
    в проводке этого конкретного сегмента (см. app/control_meters.py).

    parent_id IS NULL — узел верхнего уровня, физически подключён к вводу.
    Это НЕ объединяется с MasterMeterReading (app/power.py) в БД — сверка
    "ввод vs верхние узлы + гаражи без узла" считается отдельно, на чтение
    (см. control_meters.root_level_reconciliation).

    parent_garage_id — альтернатива parent_id (взаимоисключающие, см.
    ck_control_meter_single_parent): узел физически запитан не от вводного
    ввода и не от другого узла, а через щиток конкретного гаража (напр.
    общее освещение, подключённое к абонентскому счётчику одного из
    гаражей) — см. control_meters.garage_supplied_nodes_delta /
    reconcile_garage_supply, garages.add_electricity_reading.

    ondelete="RESTRICT" — как у wiki_page.parent_id: защита от случайного
    каскадного сноса поддерева на уровне БД; приложение уже не даёт удалить
    узел с детьми/гаражами явной проверкой в control_meters.delete().
    """
    __tablename__ = "control_meter"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(255))
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("control_meter.id", ondelete="RESTRICT"), index=True)
    parent_garage_id: Mapped[int | None] = mapped_column(ForeignKey("garage.id", ondelete="RESTRICT"), index=True)
    # Заводской номер счётчика — по нему фото со снимка узнаётся как этот
    # узел (app/meter_photos.py), так же как гараж по ElectricityMeter.meter_number.
    meter_number: Mapped[str | None] = mapped_column(String(50))
    comment: Mapped[str | None] = mapped_column(Text)

    parent: Mapped["ControlMeter | None"] = relationship(remote_side=[id], back_populates="children")
    children: Mapped[list["ControlMeter"]] = relationship(back_populates="parent", order_by="ControlMeter.name")
    parent_garage: Mapped["Garage | None"] = relationship(
        foreign_keys=[parent_garage_id], back_populates="supplied_control_meters"
    )
    readings: Mapped[list["ControlMeterReading"]] = relationship(
        back_populates="control_meter", cascade="all, delete-orphan", order_by="ControlMeterReading.reading_date"
    )
    garages: Mapped[list["Garage"]] = relationship(
        foreign_keys="Garage.control_meter_id", back_populates="control_meter"
    )

    __table_args__ = (
        CheckConstraint(
            "NOT (parent_id IS NOT NULL AND parent_garage_id IS NOT NULL)",
            name="ck_control_meter_single_parent",
        ),
    )


class ControlMeterReading(Base):
    """
    История показаний контрольного счётчика — только сырое показание кВт·ч,
    БЕЗ денег (в отличие от ElectricityReading/MasterMeterReading: контрольные
    счётчики не формируют Charge/Expense, только сверку). Дельта к предыдущей
    по времени записи считается на лету, тем же приёмом, что
    power._readings_with_amounts, но без умножения на тариф.
    """
    __tablename__ = "control_meter_reading"

    id: Mapped[int] = mapped_column(primary_key=True)
    control_meter_id: Mapped[int] = mapped_column(ForeignKey("control_meter.id", ondelete="CASCADE"), index=True)
    reading: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    reading_date: Mapped[dt.date] = mapped_column(Date, index=True)
    comment: Mapped[str | None] = mapped_column(Text)

    control_meter: Mapped["ControlMeter"] = relationship(back_populates="readings")
    photo: Mapped["MeterPhoto | None"] = relationship(back_populates="control_reading", uselist=False)


class CsvImportProfile(Base):
    """
    Настраиваемый формат CSV-файла для импорта в мастере первого запуска
    (см. app/setup_wizard.py) — по одной записи на тип импорта ("people",
    "garages"). columns — JSON-список ключей колонок в том порядке, в
    котором председатель выгружает их в свой CSV; сохраняется, чтобы не
    настраивать формат заново при повторном/дополнительном импорте.
    """
    __tablename__ = "csv_import_profile"

    id: Mapped[int] = mapped_column(primary_key=True)
    import_type: Mapped[str] = mapped_column(String(50), unique=True)
    columns: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow, onupdate=dt.datetime.utcnow)


class KeyRate(Base):
    """
    История ключевой ставки ЦБ РФ (% годовых) — используется для автоматического
    расчёта пени по просроченным взносам членов (см. accounting.penalty):
    сумма долга × ставка × (1/300 первые 30 дней просрочки, 1/150 — с 31-го) ×
    дни просрочки. Действующей на дату считается запись с последней
    effective_date, не позже этой даты — по аналогии с ElectricityTariff.
    Заполняется автоматически по расписанию с cbr.ru (см. penalty.fetch_key_rates),
    либо вручную (is_manual=True), если сайт ЦБ недоступен.
    """
    __tablename__ = "key_rate"

    id: Mapped[int] = mapped_column(primary_key=True)
    rate_percent: Mapped[Decimal] = mapped_column(Numeric(5, 2))
    effective_date: Mapped[dt.date] = mapped_column(Date, unique=True, index=True)
    is_manual: Mapped[bool] = mapped_column(Boolean, default=False)


class PenaltyAmnesty(Base):
    """
    Амнистия пени за год: с крайнего срока оплаты взносов этого года по
    уставу (Cooperative.dues_due_day/month — начало амнистии отдельно не
    хранится, см. accounting.dues_due_date) по end_date включительно пеня
    не начисляется ни по каким долгам, в том числе прошлых лет (мораторий
    по времени, не по году начисления). После end_date пеня начинает
    считаться заново: первые 30 дней — 1/300, дальше 1/150, как будто срок
    оплаты перенесли на end_date. Уже начисленная за эти дни пеня
    списывается компенсирующим платежом (Payment.amnesty_for_charge_id) —
    см. penalty.reconcile_amnesty_write_offs().
    """
    __tablename__ = "penalty_amnesty"

    id: Mapped[int] = mapped_column(primary_key=True)
    year: Mapped[int] = mapped_column(Integer, unique=True, index=True)
    end_date: Mapped[dt.date] = mapped_column(Date)
    comment: Mapped[str | None] = mapped_column(Text)


class LandTaxYear(Base):
    """
    Кадастровая стоимость земли кооператива (за вычетом приватизированных
    участков) на конкретный год — присылается налоговой ежегодно и меняется.
    Используется для автоматического расчёта земельного налога на гараж,
    см. accounting.compute_land_tax().
    """
    __tablename__ = "land_tax_year"

    id: Mapped[int] = mapped_column(primary_key=True)
    year: Mapped[int] = mapped_column(Integer, unique=True)
    cadastral_value: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    comment: Mapped[str | None] = mapped_column(Text)


# ---------------------------------------------------------------------------
# Бухгалтерия: лицевые счета, начисления, платежи
# ---------------------------------------------------------------------------

# "Основные" виды взноса — по коду FeeType (см. ниже). Используется в двух
# не связанных напрямую местах, но по одной и той же причине (по прямой
# просьбе правления):
# 1. legal_docs.debt_categories() — какие виды долга по умолчанию попадают
#    в уведомление о задолженности/иск (за электричество, за
#    "telecom_disputes" и любые другие виды кооператив не судится и не
#    рассылает претензии по умолчанию — там отключение/иной механизм).
# 2. Чек-бокс «Актуальные» у таблиц лицевых счетов (persons/detail.html,
#    garages/detail.html, finance/member_accounts.html, см.
#    data-zero-noncore/initActiveAccountsToggle в base.html) — счета ЭТИХ
#    видов показываются всегда, даже с нулевым балансом (они есть у каждого
#    члена кооператива по определению); счета остальных видов (пеня,
#    "telecom_disputes", любые будущие) с нулевым балансом считаются шумом
#    и по умолчанию скрыты — именно так, а не по is_penalty, чтобы
#    правило было одно и то же и для пени, и для прочих редких видов.
CORE_FEE_TYPE_CODES = {"membership", "target", "land_tax"}


class FeeType(Base):
    """Справочник видов начислений: земельный налог, членский взнос, целевой взнос, электричество..."""
    __tablename__ = "fee_type"

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(50), unique=True)   # "land_tax", "membership", "target", "electricity"
    name: Mapped[str] = mapped_column(String(150))
    comment: Mapped[str | None] = mapped_column(Text)

    # Если задан type_code — при добавлении собственника гаражу автоматически
    # заводится персональный лицевой счёт на этот вид взноса (см. accounting.py).
    # Электричество сюда не относится — у него отдельный, гаражный лицевой счёт.
    type_code: Mapped[str | None] = mapped_column(String(5))
    is_penalty: Mapped[bool] = mapped_column(Boolean, default=False)  # пеня по этому виду взноса
    # Цвет на диаграммах «Финансов за год» (#rrggbb); пусто — запасной.
    color: Mapped[str | None] = mapped_column(String(7))
    # Каким группам гаражей взнос НЕ начисляется — коды через запятую
    # (accounting.GARAGE_GROUPS). NULL — правило по умолчанию
    # (accounting.no_charge_groups), пустая строка — начисляется всем.
    no_charge_groups: Mapped[str | None] = mapped_column(String(100))

    # per_garage=False — счёт этого вида взноса один на ЧЕЛОВЕКА, а не на пару
    # (гараж, собственник), как обычно (см. MemberAccount.garage_id, теперь
    # nullable именно из-за этого случая): для расходов, которые не связаны с
    # конкретным гаражом — например, платное SMS для восстановления пароля
    # или взысканная с должника госпошлина (см. FeeType "telecom_disputes",
    # создаётся в migrations). Заводится не в garages._ensure_member_accounts
    # (та проходит по владению ГАРАЖОМ), а отдельно — см.
    # accounting.ensure_personal_member_account.
    per_garage: Mapped[bool] = mapped_column(Boolean, default=True)


class PersonalAccount(Base):
    """
    Лицевой счёт на электричество, привязан к гаражу (не к человеку — ровно один
    счёт на гараж, без разбивки между собственниками). Для остальных видов
    начислений (земельный налог, членские взносы и т.п.) используются
    MemberAccount — они привязаны к конкретному члену кооператива, т.к. сумма
    зависит от его доли владения.
    """
    __tablename__ = "personal_account"

    id: Mapped[int] = mapped_column(primary_key=True)
    garage_id: Mapped[int] = mapped_column(ForeignKey("garage.id"), unique=True)  # уже индексирован как unique
    account_number: Mapped[str] = mapped_column(String(30), unique=True)
    opened_date: Mapped[dt.date] = mapped_column(Date, default=dt.date.today)

    garage: Mapped["Garage"] = relationship(back_populates="account")


class Charge(Base):
    """
    Начисление за год — либо на гараж (garage_id, напр. электричество),
    либо на лицевой счёт члена кооператива (account_id → MemberAccount,
    напр. земельный налог, членский взнос). Ровно одно из двух должно
    быть заполнено (см. ck_charge_target).
    """
    __tablename__ = "charge"

    id: Mapped[int] = mapped_column(primary_key=True)
    garage_id: Mapped[int | None] = mapped_column(ForeignKey("garage.id", ondelete="CASCADE"), index=True)
    account_id: Mapped[int | None] = mapped_column(ForeignKey("member_account.id", ondelete="CASCADE"), index=True)
    fee_type_id: Mapped[int | None] = mapped_column(ForeignKey("fee_type.id"), index=True)  # для гаражных начислений; у счёта члена вид взноса уже задан на самом счёте
    year: Mapped[int] = mapped_column(Integer, index=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    annual_report_id: Mapped[int | None] = mapped_column(ForeignKey("annual_report.id", ondelete="SET NULL"), index=True)
    reading_id: Mapped[int | None] = mapped_column(
        ForeignKey("electricity_reading.id", ondelete="SET NULL"), index=True
    )  # связь с показанием счётчика, из которого начисление рассчитано автоматически
    comment: Mapped[str | None] = mapped_column(Text)
    # День, когда начисление заведено через сайт (вручную на счёт или
    # массовым начислением). Если позже срока оплаты года (dues_due_date),
    # пеня идёт только со следующего дня после него (accounting.charge_due_date):
    # за дни, когда начисления ещё не было, просрочки нет. None — дата
    # неизвестна (старые данные, импорт истории, перенос долга от прежнего
    # собственника): пеня от срока оплаты года, как раньше.
    created_on: Mapped[dt.date | None] = mapped_column(Date)

    # Только для обычных (не пенных) начислений члена кооператива, по которым
    # уже считалась пеня — дата, по которую (включительно) пеня уже начислена
    # и проведена отдельными Charge на счёт пени. Следующий пересчёт продолжит
    # с этой даты, а не с нуля. См. accounting.penalty.accrue_penalties().
    penalty_calculated_through: Mapped[dt.date | None] = mapped_column(Date)
    # Обратная связь: если этот Charge — сама пеня, здесь id начисления, за
    # просрочку которого она посчитана (для отображения происхождения).
    penalty_for_charge_id: Mapped[int | None] = mapped_column(
        ForeignKey("charge.id", ondelete="SET NULL"), index=True
    )
    # Человек, упомянутый по ФИО в comment (напр. «Долг, унаследованный от
    # прежнего собственника (Иванов И.И.)» — см. accounting.
    # transfer_member_account_balance/redistribute_member_account_balance).
    # Только для того, чтобы в шаблоне превратить это ФИО в ссылку на
    # карточку человека (правлению) — не влияет на расчёты.
    related_person_id: Mapped[int | None] = mapped_column(ForeignKey("person.id", ondelete="SET NULL"), index=True)

    garage: Mapped["Garage | None"] = relationship(back_populates="charges")
    account: Mapped["MemberAccount | None"] = relationship(back_populates="charges")
    fee_type: Mapped["FeeType | None"] = relationship()
    reading: Mapped["ElectricityReading | None"] = relationship(back_populates="charge")
    related_person: Mapped["Person | None"] = relationship(foreign_keys=[related_person_id])
    allocations: Mapped[list["ChargeAllocation"]] = relationship(
        back_populates="charge", cascade="all, delete-orphan"
    )

    __table_args__ = (
        CheckConstraint(
            "(garage_id IS NOT NULL) + (account_id IS NOT NULL) = 1",
            name="ck_charge_target",
        ),
    )

    @property
    def display_order(self) -> tuple:
        """Порядок в списках начислений: по году, внутри года — по дню
        показания или заведения (без даты — старые и перенесённые из тетрадей,
        они раньше заведённых на сайте), затем по порядку внесения."""
        day = self.reading.reading_date if self.reading is not None else self.created_on
        return (self.year, day or dt.date.min, self.id)


class Payment(Base):
    """
    Платёж — либо на гараж (garage_id, напр. оплата электричества),
    либо на лицевой счёт члена кооператива (account_id → MemberAccount).
    Ровно одно из двух должно быть заполнено (см. ck_payment_target).
    """
    __tablename__ = "payment"

    id: Mapped[int] = mapped_column(primary_key=True)
    garage_id: Mapped[int | None] = mapped_column(ForeignKey("garage.id", ondelete="CASCADE"), index=True)
    account_id: Mapped[int | None] = mapped_column(ForeignKey("member_account.id", ondelete="CASCADE"), index=True)
    date: Mapped[dt.date] = mapped_column(Date, index=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    payer_person_id: Mapped[int | None] = mapped_column(ForeignKey("person.id", ondelete="SET NULL"), index=True)
    comment: Mapped[str | None] = mapped_column(Text)
    # См. Charge.related_person_id — тот же приём, для тех же
    # автосгенерированных комментариев про унаследованный долг/переплату,
    # только со стороны Payment.
    related_person_id: Mapped[int | None] = mapped_column(ForeignKey("person.id", ondelete="SET NULL"), index=True)
    # Заполняется только для платежа, созданного зачётом между лицевыми
    # счетами (см. finance.transfer_member_account_funds) — id того самого
    # Charge, что зачёт завёл ПАРНО на счёте-источнике. Без этой связи
    # удаление такого платежа (finance.delete_member_payment) стирало бы
    # только его половину, оставляя начисление на счёте-источнике висеть
    # без соответствующего платежа на другой стороне — деньги "терялись"
    # бы для владельца счёта-источника. См. finance.cancel_transfer,
    # которая по этой ссылке удаляет обе половины зачёта разом.
    offset_charge_id: Mapped[int | None] = mapped_column(ForeignKey("charge.id", ondelete="SET NULL"), index=True)
    # Только для списания пени по амнистии (см. PenaltyAmnesty) — id
    # обычного начисления, пеня по которому за дни амнистии списана этим
    # платежом. По этой связи penalty.reconcile_amnesty_write_offs() знает,
    # сколько уже списано, и не задваивает при повторном сохранении амнистии.
    amnesty_for_charge_id: Mapped[int | None] = mapped_column(ForeignKey("charge.id", ondelete="SET NULL"), index=True)
    # Только для подарка освобождением от уплаты взносов (см. app/gifts.py) —
    # расход-подарок «Поощрения» у контрагента на имя человека. Денег нет:
    # платёж гасит взнос, расход идёт в смету; удаляются только вместе
    # (gifts.cancel_dues_gift).
    gift_expense_id: Mapped[int | None] = mapped_column(ForeignKey("expense.id", ondelete="SET NULL"), index=True)
    # Только для зачёта встречных требований (см. app/offsets.py): кооператив
    # должен человеку (оплата труда, возмещение), человек — кооперативу
    # (взносы, электричество, налог, пеня). Денег нет: этот платёж гасит его
    # долг, а парная оплата «зачётом» (CounterpartyPayment без банка) —
    # долг кооператива перед ним. Отменяются только вместе (offsets.cancel_offset).
    offset_settlement_id: Mapped[int | None] = mapped_column(
        ForeignKey("counterparty_payment.id", ondelete="SET NULL"), index=True)

    garage: Mapped["Garage | None"] = relationship(back_populates="payments")
    account: Mapped["MemberAccount | None"] = relationship(back_populates="payments")
    payer: Mapped["Person | None"] = relationship(foreign_keys=[payer_person_id])
    related_person: Mapped["Person | None"] = relationship(foreign_keys=[related_person_id])
    offset_charge: Mapped["Charge | None"] = relationship(foreign_keys=[offset_charge_id])
    amnesty_for_charge: Mapped["Charge | None"] = relationship(foreign_keys=[amnesty_for_charge_id])
    gift_expense: Mapped["Expense | None"] = relationship(foreign_keys=[gift_expense_id])
    offset_settlement: Mapped["CounterpartyPayment | None"] = relationship(
        foreign_keys=[offset_settlement_id], back_populates="offset_payments")
    allocations: Mapped[list["ChargeAllocation"]] = relationship(
        back_populates="payment", cascade="all, delete-orphan"
    )

    __table_args__ = (
        CheckConstraint(
            "(garage_id IS NOT NULL) + (account_id IS NOT NULL) = 1",
            name="ck_payment_target",
        ),
    )


class ChargeAllocation(Base):
    """
    Разнесение платежа по конкретному начислению — какая часть какого Payment
    закрывает какой Charge. Пересчитывается целиком заново (FIFO: старые
    начисления закрываются старыми платежами) функцией accounting.reallocate_garage_charges()
    при каждом новом начислении/платеже по гаражу — не редактируется вручную.
    """
    __tablename__ = "charge_allocation"
    __table_args__ = (Index("uq_charge_allocation_pair", "charge_id", "payment_id", unique=True),)

    id: Mapped[int] = mapped_column(primary_key=True)
    charge_id: Mapped[int] = mapped_column(ForeignKey("charge.id", ondelete="CASCADE"), index=True)
    payment_id: Mapped[int] = mapped_column(ForeignKey("payment.id", ondelete="CASCADE"), index=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2))

    charge: Mapped["Charge"] = relationship(back_populates="allocations")
    payment: Mapped["Payment"] = relationship(back_populates="allocations")


class AccountNumberSettings(Base):
    """
    Настройки формата номеров лицевых счетов (одна запись в таблице).
    Позволяет расширить/сузить номер и сменить префиксы без изменения кода —
    см. accounting.py, где эти настройки используются при генерации номеров.
    При изменении настроек правление может пересчитать уже существующие
    номера под новый формат (см. finance.regenerate_account_numbers).
    """
    __tablename__ = "account_number_settings"

    id: Mapped[int] = mapped_column(primary_key=True)
    garage_digits: Mapped[int] = mapped_column(Integer, default=3)   # ширина номера гаража, напр. 3 -> "095"
    owner_digits: Mapped[int] = mapped_column(Integer, default=1)    # ширина порядкового номера собственника
    # Код типа для счёта на электричество — тот же смысл, что и
    # FeeType.type_code у видов взноса (см. её докстринг), просто здесь не
    # привязан к FeeType: у электричества (PersonalAccount) своего FeeType
    # нет, поэтому свой отдельный код типа хранится тут же, в настройках
    # формата (было electricity_prefix — переименовано для единообразия
    # терминологии с FeeType.type_code, по прямой просьбе). По умолчанию
    # "9" (было "0"), а не 1/2/3 как у обычных видов — по прямой просьбе,
    # чтобы счета на электричество шли ПОСЛЕДНИМИ в списках, отсортированных
    # по номеру, а не первыми. Зарезервирован за электричеством — FeeType.
    # type_code не может совпадать с этим значением (см.
    # finance.create_fee_type/account_format_update_fee_types).
    type_code: Mapped[str] = mapped_column(String(10), default="9")
    penalty_prefix: Mapped[str] = mapped_column(String(10), default="П")


class MemberAccount(Base):
    """
    Лицевой счёт члена кооператива на конкретный вид взноса/налога по
    конкретному гаражу (сумма зависит от доли владения этим гаражом).
    У одного человека может быть несколько таких счетов — по числу гаражей
    и видов взносов. Номер счёта формируется в accounting.py.

    is_archived — счёт больше не актуален (прежний собственник выбыл, а
    гараж затем обзавёлся новым — см. garages._archive_owner_accounts):
    счёт остаётся привязанным к прежнему person_id для истории начислений
    и платежей, но по нему больше ничего не начисляется, а его номер
    (account_number) переходит новому, свежесозданному счёту нового
    собственника — отсюда частичный уникальный индекс ниже вместо
    обычного UNIQUE на account_number: одинаковый номер у активного и
    архивного счёта — норма, у двух АКТИВНЫХ — нет.
    """
    __tablename__ = "member_account"

    id: Mapped[int] = mapped_column(primary_key=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("person.id"), index=True)
    # nullable — счёт вида взноса с FeeType.per_garage=False (см. её докстринг)
    # не привязан ни к какому гаражу, один на человека сразу за все его
    # гаражи; уникальность (person_id, garage_id=NULL, fee_type_id) для таких
    # счетов НЕ обеспечена индексом ниже (NULL в SQL не равен самому себе —
    # несколько строк с одинаковым NULL уникальный индекс не остановит),
    # проверяется на уровне приложения перед созданием, см.
    # accounting.ensure_personal_member_account.
    garage_id: Mapped[int | None] = mapped_column(ForeignKey("garage.id", ondelete="CASCADE"), index=True)
    fee_type_id: Mapped[int] = mapped_column(ForeignKey("fee_type.id"), index=True)
    account_number: Mapped[str] = mapped_column(String(20))
    opened_date: Mapped[dt.date] = mapped_column(Date, default=dt.date.today)
    is_archived: Mapped[bool] = mapped_column(Boolean, default=False)

    person: Mapped["Person"] = relationship()
    garage: Mapped["Garage | None"] = relationship()
    fee_type: Mapped["FeeType"] = relationship()
    charges: Mapped[list["Charge"]] = relationship(back_populates="account", cascade="all, delete-orphan")
    payments: Mapped[list["Payment"]] = relationship(back_populates="account", cascade="all, delete-orphan")

    __table_args__ = (
        # Обычный UniqueConstraint здесь не годится: после архивации счёта
        # (см. is_archived выше) у того же человека по тому же гаражу и
        # виду взноса может позже появиться НОВЫЙ активный счёт (например,
        # он вновь стал собственником спустя годы) — старый архивный не
        # должен этому мешать. Поэтому обе уникальности — и по человеку/
        # гаражу/виду взноса, и по номеру счёта — только среди активных.
        Index(
            "uq_member_account_active", "person_id", "garage_id", "fee_type_id", unique=True,
            sqlite_where=text("NOT is_archived"), postgresql_where=text("NOT is_archived"),
        ),
        Index(
            "uq_member_account_number_active", "account_number", unique=True,
            sqlite_where=text("NOT is_archived"), postgresql_where=text("NOT is_archived"),
        ),
    )


class PersonDataRevisionStatus(str, enum.Enum):
    PENDING = "pending"   # предложение ожидает рассмотрения
    APPROVED = "approved" # председатель одобрил
    REJECTED = "rejected" # председатель отклонил
    # Человек отправил более поздний запрос, пока этот ждал рассмотрения
    # (новый запрос и так включает всё из этого — форма профиля подставляет
    # ожидающие данные). Одобрить устаревший нельзя: иначе, одобрив оба не по
    # порядку, можно затереть свежие данные старыми.
    SUPERSEDED = "superseded"
    REVERTED = "reverted"  # председатель отменил одобрение, карточка возвращена


class PersonDataRevision(Base):
    """
    Предложенные изменения персональных данных членом кооператива.
    Член через ЛК предлагает изменения — создаётся ревизия со статусом pending.
    Председатель одобряет (status=approved) или отклоняет (status=rejected).
    Актуальные данные всегда соответствуют последней одобренной ревизии
    (либо начальным данным, если одобренных нет).
    """
    __tablename__ = "person_data_revision"

    id: Mapped[int] = mapped_column(primary_key=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("person.id"), index=True)
    submitted_by_user_id: Mapped[int] = mapped_column(ForeignKey("user.id"), index=True)
    status: Mapped[PersonDataRevisionStatus] = mapped_column(Enum(PersonDataRevisionStatus), default=PersonDataRevisionStatus.PENDING)
    fields_snapshot: Mapped[str] = mapped_column(Text)  # JSON: полные значения изменяемых полей на момент отправки
    # JSON: те же поля со значениями ДО отправки — снимок текущей карточки Person
    # на момент создания ревизии. Нужен, чтобы «Было/Стало» в истории (см.
    # persons._revision_diff_rows) не «съезжало»: после одобрения карточка
    # Person уже содержит те же данные, что и fields_snapshot, поэтому сравнивать
    # с ЖИВЫМИ данными person для уже рассмотренных ревизий нельзя — nullable,
    # т.к. у ревизий, созданных до этого поля, снимка «было» нет (см. fallback
    # на текущие данные person в _revision_diff_rows).
    previous_snapshot: Mapped[str | None] = mapped_column(Text, nullable=True)
    submitted_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow)
    reviewed_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    reviewer_user_id: Mapped[int | None] = mapped_column(ForeignKey("user.id"), index=True)
    # JSON: карточка непосредственно перед одобрением (в отличие от
    # previous_snapshot — на момент отправки) — что вернуть при отмене
    # одобрения (person_revisions.revert). У одобренных до появления поля — NULL.
    applied_over_snapshot: Mapped[str | None] = mapped_column(Text, nullable=True)
    reverted_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    reverted_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("user.id"), nullable=True)

    person: Mapped["Person"] = relationship(back_populates="revisions")
    submitter: Mapped["User"] = relationship(foreign_keys=[submitted_by_user_id])
    reviewer: Mapped["User | None"] = relationship(foreign_keys=[reviewer_user_id])
    reverted_by: Mapped["User | None"] = relationship(foreign_keys=[reverted_by_user_id])


class PD4Document(Base):
    """История сформированных платёжек ПД-4 с QR-кодом (для отчётности/аудита).
    Ровно одно из account_id/personal_account_id должно быть заполнено —
    платёжка либо по взносу/налогу члена (MemberAccount), либо по
    электричеству гаража (PersonalAccount)."""
    __tablename__ = "pd4_document"

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int | None] = mapped_column(ForeignKey("member_account.id", ondelete="CASCADE"), index=True)
    personal_account_id: Mapped[int | None] = mapped_column(
        ForeignKey("personal_account.id", ondelete="CASCADE"), index=True
    )
    bank_account_id: Mapped[int | None] = mapped_column(ForeignKey("bank_account.id", ondelete="SET NULL"), index=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    qr_payload: Mapped[str | None] = mapped_column(Text)
    generated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow)

    account: Mapped["MemberAccount | None"] = relationship()
    personal_account: Mapped["PersonalAccount | None"] = relationship()
    bank_account: Mapped["BankAccount | None"] = relationship()

    __table_args__ = (
        CheckConstraint(
            "(account_id IS NOT NULL) + (personal_account_id IS NOT NULL) = 1",
            name="ck_pd4_document_target",
        ),
    )


# ---------------------------------------------------------------------------
# Журнал аудита
# ---------------------------------------------------------------------------

class AuditLog(Base):
    """
    Журнал действий с деньгами/доступом кооператива: кто, когда и что сделал
    (начисления, платежи, изменения ролей, вход в систему и т.п.). Не
    редактируется руками — только через audit.record() (см. app/audit.py).
    actor_username/actor_role — снимок на момент действия, а не FK-джойн:
    учётка могла с тех пор смениться/быть отвязана, а запись в журнале
    должна остаться читаемой как есть (юридически значимая история).
    """
    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow, index=True)
    actor_user_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"), index=True)
    actor_username: Mapped[str | None] = mapped_column(String(80))
    actor_role: Mapped[str | None] = mapped_column(String(20))
    action: Mapped[str] = mapped_column(String(50), index=True)  # напр. "payment.create", "role.change", "auth.login_failed"
    entity_type: Mapped[str | None] = mapped_column(String(50), index=True)
    entity_id: Mapped[int | None] = mapped_column(Integer, index=True)
    summary: Mapped[str] = mapped_column(Text)  # человекочитаемое описание, уже готовое к показу в журнале

    actor: Mapped["User | None"] = relationship()


# ---------------------------------------------------------------------------
# Мониторинг электроэнергии по фазам (eWeLink POWCT)
# ---------------------------------------------------------------------------
#
# Отдельная подсистема от MasterMeterReading/ElectricityMeter выше:
# те — ручной помесячный ввод показаний для биллинга, эта — автоматический
# снимок текущей мощности/напряжения/тока по 3 фазам вводного щита с
# устройств Sonoff POWCT через облако eWeLink, для страницы мониторинга на
# сайте. Показания сюда не участвуют в начислениях/расчётах с поставщиком.

class EWeLinkAccount(Base):
    """
    Данные подключения к облаку eWeLink — одна запись (singleton, как
    ElectricitySettings выше). Хранится в БД, редактируется председателем
    через страницу мониторинга (см. app/electricity_monitor.py), а не в
    .env — чтобы можно было сменить без деплоя.

    Авторизация — официальный OAuth2 Open API eWeLink (authorization code
    flow, приложение зарегистрировано и одобрено на dev.ewelink.cc). До
    этого использовался неофициальный вход по email/паролю (как в сторонних
    клиентах Home Assistant SonoffLAN, ewelink-api) — модерация заявки на
    dev.ewelink.cc могла занять до нескольких дней, и на этапе постановки
    задачи это было сознательно отклонено; после одобрения заявки модуль
    переписан на официальный флоу (см. app/ewelink/client.py). app_id/
    app_secret теперь — client id/secret приложения на dev.ewelink.cc, а не
    учётные данные пользователя: пароль от аккаунта eWeLink в это
    приложение вообще не попадает, председатель логинится напрямую на
    странице авторизации eWeLink в браузере.

    app_secret хранится зашифрованным (Fernet, см. app.bank_api.crypto —
    модуль назван по банку исторически, но шифрование в нём общего
    назначения, ключ из SECRET_KEY/BANK_API_ENCRYPTION_KEY; переиспользуем,
    а не заводим копию).

    family_id — выбранный «дом» (family) в терминах eWeLink Open API,
    обязателен для GET /v2/device/thing (без него не получить список
    устройств) — заполняется отдельным шагом после первой авторизации, см.
    electricity_monitor.py:save_family.

    access_token/refresh_token — тоже шифруются; access_token живёт
    ограниченное время (у eWeLink — обычно порядка 30 дней, ТОЧНО НЕ
    ПОДТВЕРЖДЕНО живым тестом), refresh-логика должна persist-ить новый
    refresh_token сразу после успешного client.refresh(), даже если
    последующий запрос статуса устройства упадёт — тот же принцип, что и
    для Sberbank (см. BankApiCredential выше).
    """
    __tablename__ = "ewelink_account"

    id: Mapped[int] = mapped_column(primary_key=True)
    app_id: Mapped[str | None] = mapped_column(String(255))
    app_secret_encrypted: Mapped[str | None] = mapped_column(Text)
    family_id: Mapped[str | None] = mapped_column(String(64))
    region: Mapped[str | None] = mapped_column(String(4))  # eu/us/as/cn — уточняется при авторизации

    access_token_encrypted: Mapped[str | None] = mapped_column(Text)
    refresh_token_encrypted: Mapped[str | None] = mapped_column(Text)
    token_obtained_at: Mapped[dt.datetime | None] = mapped_column(DateTime)

    last_poll_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    last_error: Mapped[str | None] = mapped_column(Text)  # текст последней ошибки опроса, для показа в UI


class PowerPhaseDevice(Base):
    """Одно устройство Sonoff POWCT, привязанное к фазе вводного щита."""
    __tablename__ = "power_phase_device"

    id: Mapped[int] = mapped_column(primary_key=True)
    label: Mapped[str] = mapped_column(String(100))  # "Фаза A" / "Фаза B" / "Фаза C"
    ewelink_device_id: Mapped[str] = mapped_column(String(32), unique=True)  # deviceid в eWeLink
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)  # временно исключить из опроса, не удаляя историю
    # Порог «есть потребление» для индикатора на карточке фазы (см.
    # electricity_monitor.load_threshold), задаёт председатель; пусто — индикатора нет.
    # load_threshold_offset_w — поправка к бывшему авто-порогу по статистике, не используется.
    load_threshold_w: Mapped[Decimal | None] = mapped_column(Numeric(10, 2))
    load_threshold_offset_w: Mapped[Decimal | None] = mapped_column(Numeric(10, 2))
    lights_w: Mapped[Decimal | None] = mapped_column(Numeric(10, 2))  # фонари на фазе, Вт — их включение не считается потреблением

    readings: Mapped[list["PowerPhaseReading"]] = relationship(back_populates="device")


class PowerPhaseReading(Base):
    """
    Один снимок показаний с устройства. Пишется поллером раз в минуту (см.
    scripts/poll_ewelink.py) — не начисление и не биллинг, только текущее
    состояние для мониторинга.

    Все поля — уже разобранные/масштабированные значения из params ответа
    eWeLink (см. app.ewelink.client.parse_phase_snapshot), не сырой JSON —
    имена и масштаб полей подтверждены живым тестом на оборудовании
    заказчика (см. docs/features/garages.md), поэтому больше не нужно хранить raw_params
    целиком про запас на случай, если разбор окажется неверным.
    """
    __tablename__ = "power_phase_reading"

    id: Mapped[int] = mapped_column(primary_key=True)
    device_id: Mapped[int] = mapped_column(ForeignKey("power_phase_device.id", ondelete="CASCADE"))  # индекс — составной (device_id, ts) ниже
    ts: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow, index=True)
    power_w: Mapped[Decimal | None] = mapped_column(Numeric(10, 2))
    voltage_v: Mapped[Decimal | None] = mapped_column(Numeric(6, 2))
    current_a: Mapped[Decimal | None] = mapped_column(Numeric(8, 3))
    day_kwh: Mapped[Decimal | None] = mapped_column(Numeric(10, 2))
    month_kwh: Mapped[Decimal | None] = mapped_column(Numeric(10, 2))
    is_online: Mapped[bool] = mapped_column(Boolean, default=True)
    sled_online: Mapped[bool | None] = mapped_column(Boolean)  # статусный светодиод устройства (params.sledOnline)
    switch_on: Mapped[bool | None] = mapped_column(Boolean)  # состояние реле (params.switches[0].switch)

    device: Mapped["PowerPhaseDevice"] = relationship(back_populates="readings")

    __table_args__ = (
        Index("ix_power_phase_reading_device_ts", "device_id", "ts"),
    )


class DvrRecorder(Base):
    """
    Видеорегистратор (DVR/NVR) — физическое устройство с несколькими
    камерами, выставленное наружу по RTSP на нестандартном порту (см.
    app/surveillance.py). Раздел «Видеонаблюдение» пока показывает только
    периодически обновляемые превью-кадры (см. DvrCamera), не живое видео.
    """
    __tablename__ = "dvr_recorder"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    host: Mapped[str] = mapped_column(String(255))
    port: Mapped[int] = mapped_column(Integer, default=554)
    username: Mapped[str | None] = mapped_column(String(100))
    # Шифруется тем же приёмом, что и секреты API банка/токены eWeLink —
    # см. app/bank_api/crypto.py (общий на все три случая, несмотря на имя
    # модуля/пакета).
    password_encrypted: Mapped[str | None] = mapped_column(Text)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    comment: Mapped[str | None] = mapped_column(Text)

    cameras: Mapped[list["DvrCamera"]] = relationship(
        back_populates="recorder", cascade="all, delete-orphan", order_by="DvrCamera.sort_order",
    )


class DvrCamera(Base):
    """
    Одна камера на регистраторе. channel/stream — номер канала и номер
    потока в RTSP-пути регистратора (`channel={channel}_stream={stream}.sdp`,
    см. app/surveillance.py:rtsp_url) — у большинства DVR/NVR 0 — основной
    поток высокого разрешения, 1+ — дополнительные (более низкого
    разрешения, экономичнее для превью, но выбор потока — на усмотрение
    председателя при настройке, не задаётся жёстко).
    """
    __tablename__ = "dvr_camera"

    id: Mapped[int] = mapped_column(primary_key=True)
    recorder_id: Mapped[int] = mapped_column(ForeignKey("dvr_recorder.id", ondelete="CASCADE"), index=True)
    label: Mapped[str] = mapped_column(String(100))
    channel: Mapped[int] = mapped_column(Integer)
    stream: Mapped[int] = mapped_column(Integer, default=0)
    # Поток живого видео на сайте (app/dvr_live.py); stream выше — для кадров.
    live_stream: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    # Заполняются cron-скриптом (scripts/dvr_snapshot.py) на каждой попытке
    # снять кадр — last_error НЕ очищает последний удачный снимок с диска
    # (см. surveillance.snapshot_path) — при временной ошибке камера
    # продолжает показывать последний удачный кадр с пометкой, что он мог
    # устареть, а не пропадает с экрана вовсе.
    last_snapshot_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    last_error: Mapped[str | None] = mapped_column(Text)

    recorder: Mapped["DvrRecorder"] = relationship(back_populates="cameras")


class DvrVideoRequest(Base):
    """
    Запрос видео из архива регистратора (app/dvr_video_requests.py): одна
    камера за интервал. Выгружает cron (scripts/dvr_video.py) по очереди,
    почасовыми частями с докачкой; готовые .mp4 — на сайте или папкой на
    Яндекс Диске (delivery), ссылка
    живёт VIDEO_TTL, потом файл удаляется. Плата — за каждый начатый час
    записанного видео на личный счёт запросившего (вид взноса
    telecom_disputes), только после готового видео; правлению бесплатно.
    begin/end — местное время регистратора (как в его архиве).
    """
    __tablename__ = "dvr_video_request"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"), index=True)
    person_id: Mapped[int | None] = mapped_column(ForeignKey("person.id", ondelete="SET NULL"), index=True)
    camera_id: Mapped[int | None] = mapped_column(ForeignKey("dvr_camera.id", ondelete="SET NULL"), index=True)
    camera_label: Mapped[str] = mapped_column(String(100))  # камеру могут переименовать или удалить
    begin: Mapped[dt.datetime] = mapped_column(DateTime)
    end: Mapped[dt.datetime] = mapped_column(DateTime)
    delivery: Mapped[str] = mapped_column(String(10), default="site")  # site | disk
    is_free: Mapped[bool] = mapped_column(Boolean, default=False)  # запрос правления
    status: Mapped[str] = mapped_column(String(10), default="queued", index=True)  # queued|running|ready|failed|expired
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow)
    started_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    finished_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    expires_at: Mapped[dt.datetime | None] = mapped_column(DateTime)  # UTC: ссылка до, потом файл удаляется
    file_name: Mapped[str | None] = mapped_column(String(100))  # в INSTANCE_DIR/dvr_video (delivery=site)
    disk_path: Mapped[str | None] = mapped_column(String(255))
    public_url: Mapped[str | None] = mapped_column(String(255))
    file_size: Mapped[int | None] = mapped_column(Integer)
    recorded_seconds: Mapped[int | None] = mapped_column(Integer)
    segments: Mapped[str | None] = mapped_column(Text)  # JSON [[начало, конец], …] записанных кусков
    amount: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    charge_id: Mapped[int | None] = mapped_column(ForeignKey("charge.id", ondelete="SET NULL"))
    error: Mapped[str | None] = mapped_column(Text)
    # Почасовые части (докачка при обрыве связи): JSON [{"b", "e", "state":
    # todo|done|empty, "file", "size", "rec", "seg"}], см. dvr_video_requests.
    parts: Mapped[str | None] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")  # неудач подряд
    retry_at: Mapped[dt.datetime | None] = mapped_column(DateTime)  # UTC: повтор не раньше

    user: Mapped["User | None"] = relationship()
    person: Mapped["Person | None"] = relationship()
    camera: Mapped["DvrCamera | None"] = relationship()
    charge: Mapped["Charge | None"] = relationship()


# ---------------------------------------------------------------------------
# Почта правления
# ---------------------------------------------------------------------------
#
# Один общий почтовый ящик правления (напр. pravlenie@...), не личная почта
# отдельных членов — председатель один раз вводит параметры подключения,
# правление читает/пишет письма через этот ящик. Письма нигде не кэшируются
# в БД (см. app/mail_client.py) — только сами параметры подключения.

class MailProtocol(str, enum.Enum):
    IMAP = "imap"
    POP3 = "pop3"


class MailEncryption(str, enum.Enum):
    SSL = "ssl"            # неявный TLS с начала соединения (обычно порты 993/995/465)
    STARTTLS = "starttls"  # соединение открытое, потом апгрейд (обычно порты 143/110/587)
    NONE = "none"           # без шифрования — для локальных/тестовых серверов


class MailboxSettings(Base):
    """Единственная запись — параметры подключения к общему ящику правления.
    Пароль общий для входящих (IMAP/POP3) и исходящих (SMTP) — обычный
    случай одного почтового аккаунта. Шифруется тем же Fernet, что и
    DvrRecorder.password_encrypted/EWeLinkAccount.app_secret_encrypted (см.
    app/bank_api/crypto.py — модуль общего назначения, несмотря на путь)."""
    __tablename__ = "mailbox_settings"

    id: Mapped[int] = mapped_column(primary_key=True)

    incoming_protocol: Mapped[MailProtocol] = mapped_column(Enum(MailProtocol), default=MailProtocol.IMAP)
    incoming_host: Mapped[str | None] = mapped_column(String(255))
    incoming_port: Mapped[int] = mapped_column(Integer, default=993)
    incoming_encryption: Mapped[MailEncryption] = mapped_column(Enum(MailEncryption), default=MailEncryption.SSL)

    smtp_host: Mapped[str | None] = mapped_column(String(255))
    smtp_port: Mapped[int] = mapped_column(Integer, default=587)
    smtp_encryption: Mapped[MailEncryption] = mapped_column(Enum(MailEncryption), default=MailEncryption.STARTTLS)

    username: Mapped[str | None] = mapped_column(String(255))
    password_encrypted: Mapped[str | None] = mapped_column(Text)
    from_name: Mapped[str | None] = mapped_column(String(255))

    # Папка "Отправленные" (IMAP) — SMTP сам не сохраняет копию письма
    # никуда, поэтому после отправки мы сами дописываем её сюда через IMAP
    # APPEND (см. mail_client.send_message: _save_to_sent_folder). Имя
    # папки у разных провайдеров разное ("Sent", "Отправленные", "[Gmail]/
    # Sent Mail") — председатель указывает его сам, автоопределение не
    # делаем (соответствует общему принципу — без привязки к провайдеру).
    # NULL/пусто — копии в "Отправленные" не сохраняются. У POP3 нет
    # папок вовсе — поле игнорируется для этого протокола.
    sent_folder: Mapped[str | None] = mapped_column(String(255), default="Sent")

    # Папка "Корзина" (IMAP) — если указана, удаление письма из любой другой
    # папки перемещает его сюда (COPY+expunge, см. mail_client.ImapMailClient.
    # move_message), а не удаляет безвозвратно; удаление письма УЖЕ из
    # Корзины — как и раньше, безвозвратное. NULL/пусто (умолчание, в
    # отличие от sent_folder) — старое поведение без опции восстановления,
    # чтобы не менять его молча для уже настроенных ящиков.
    trash_folder: Mapped[str | None] = mapped_column(String(255), default=None)

    # "Черновики"/"Спам" (IMAP) — только просмотр, приложение само в них
    # ничего не пишет и не перемещает (в отличие от sent_folder/trash_folder
    # выше) — письма туда попадают либо от другого почтового клиента,
    # которым тоже пользуется правление, либо от сервера (спам-фильтр).
    # NULL/пусто — вкладка в списке писем не показывается, как и у trash_folder.
    drafts_folder: Mapped[str | None] = mapped_column(String(255), default=None)
    spam_folder: Mapped[str | None] = mapped_column(String(255), default=None)

    # Кэш числа непрочитанных во "Входящих" — для бейджа в шапке сайта
    # (см. app/__init__.py: _inject_user, base.html). НЕ считается на
    # каждый заход на сайт — IMAP-соединение может занять до
    # mail_client.CONNECT_TIMEOUT секунд или зависнуть при недоступном
    # сервере, а бейдж рендерится на КАЖДОЙ странице для каждого члена
    # правления. Обновляется cron-скриптом scripts/poll_mailbox.py и
    # опортунистически при заходе в /mailbox/ (см. mailbox.inbox()) — то же
    # соединение там и так уже открыто. Только IMAP (см. supports_flags) —
    # у POP3 нет флага "прочитано" протокольно, там всегда 0.
    unread_count: Mapped[int] = mapped_column(Integer, default=0)

    # JSON-список идентификаторов писем «Входящих» (IMAP UID / POP3 UIDL),
    # которые уже были в ящике на прошлом cron-опросе — уведомление
    # правлению о новом письме уходит только по тем, которых тут ещё нет
    # (см. mailbox._new_message_ids). NULL — опроса ещё не было: вся
    # история на этот момент считается известной, без шквала уведомлений.
    known_message_ids: Mapped[str | None] = mapped_column(Text)

    last_error: Mapped[str | None] = mapped_column(Text)
    last_checked_at: Mapped[dt.datetime | None] = mapped_column(DateTime)


class MailImportRule(Base):
    """Правка админом правила разбора писем со счетами (app/mail_rules.py):
    по одной записи на вид письма (source: ozon_invoice, ozon_closing, tns).
    Записи нет — действует встроенное правило. Пустое поле — тоже
    встроенное значение (для counterparty_inn у ТНС — любой ИНН из счёта)."""
    __tablename__ = "mail_import_rule"

    source: Mapped[str] = mapped_column(String(32), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("1"))
    sender_domain: Mapped[str | None] = mapped_column(String(255))
    subject_contains: Mapped[str | None] = mapped_column(String(255))
    counterparty_inn: Mapped[str | None] = mapped_column(String(12))


class MailboxPop3MessageState(Base):
    """Эмуляция «прочитано»/«важное» для POP3 — сам протокол не хранит
    флаги на сервере вовсе (в отличие от IMAP \\Seen/\\Flagged, см.
    mail_client.IncomingMailClient.supports_flags), поэтому статус письма
    здесь ПЕРСОНАЛЬНЫЙ для каждого члена правления, а не общий, как у
    IMAP — один и тот же член правления открыл письмо, у другого оно всё
    ещё непрочитано.

    message_uidl — устойчивый идентификатор письма (POP3 UIDL, RFC 1939,
    не меняется, пока письмо не удалено с сервера) — НЕ совпадает с
    MessageSummary.uid для POP3, тот лишь номер письма в ТЕКУЩЕЙ сессии и
    может измениться, если другое письмо удалили (см.
    mail_client.Pop3MailClient.get_uidl_map). Сервер может не
    поддерживать UIDL вовсе (необязательное расширение) — тогда эмуляция
    недоступна, см. Pop3MailClient.supports_message_state.

    Отсутствие строки для (user_id, message_uidl) = непрочитано, неважное
    — то же значение по умолчанию, что и у настоящих IMAP-флагов на новом
    письме, поэтому строку не нужно создавать заранее для каждого письма."""
    __tablename__ = "mailbox_pop3_message_state"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"), index=True)
    message_uidl: Mapped[str] = mapped_column(String(255))
    seen: Mapped[bool] = mapped_column(Boolean, default=False)
    flagged: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow, onupdate=dt.datetime.utcnow)

    __table_args__ = (
        UniqueConstraint("user_id", "message_uidl", name="uq_mailbox_pop3_state_user_message"),
    )


class TelegramSettings(Base):
    """Единственная запись — параметры бота Telegram для уведомлений
    (см. app/telegram_bot.py, app/notifications.py). Токен создаётся у
    @BotFather, шифруется тем же Fernet, что и остальные секреты API
    (app/bank_api/crypto.py). last_update_id — курсор long polling
    (scripts/poll_messengers.py: getUpdates(offset=last_update_id+1)), чтобы
    повторный запуск не обрабатывал уже виденные апдейты дважды."""
    __tablename__ = "telegram_settings"

    id: Mapped[int] = mapped_column(primary_key=True)
    bot_token_encrypted: Mapped[str | None] = mapped_column(Text)
    # Имя бота без "@" — нужно для диплинка привязки https://t.me/<bot>?start=...
    # (см. cabinet.telegram_link_start); Bot API его не отдаёт без
    # отдельного вызова getMe, проще один раз внести руками в настройках.
    bot_username: Mapped[str | None] = mapped_column(String(64))
    last_update_id: Mapped[int | None] = mapped_column(BigInteger)
    last_error: Mapped[str | None] = mapped_column(Text)
    last_polled_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    # Куда дублировать новости сайта (app/news.py: create) — ID группы
    # (-100…, бот подсказывает его по команде /chatid) или @имя публичного
    # канала/группы. Пусто — не дублировать. Бот должен быть участником
    # группы (в канале — администратором с правом публикации).
    news_chat_id: Mapped[str | None] = mapped_column(String(64))
    # Закрытая группа правления — мост с чатом правления на сайте
    # (app/board_chat.py). ID группы (-100…, /chatid). Пусто — моста нет.
    # Бот должен быть администратором группы, иначе (privacy mode) не видит
    # обычные сообщения.
    board_chat_id: Mapped[str | None] = mapped_column(String(64))
    # Обход блокировки api.telegram.org с сервера в РФ (см. docs/deployment.md,
    # «Telegram из РФ»): свой ретранслятор Bot API на зарубежном VPS вместо
    # https://api.telegram.org и/или прокси (socks5h://…, http://…) — только
    # для запросов к Telegram, банк/СМС и прочие API идут напрямую. Прокси
    # хранится зашифрованным — в адресе бывает пароль.
    api_base_url: Mapped[str | None] = mapped_column(String(255))
    proxy_url_encrypted: Mapped[str | None] = mapped_column(Text)


class MessengerOutboxStatus(str, enum.Enum):
    PENDING = "pending"
    SENT = "sent"
    # Запрос ушёл, но ответа нет (таймаут чтения, обрыв) — Telegram мог его
    # принять. Автоматически не повторяем, чтобы не задвоить пост в группе:
    # решает правление на /telegram/ («Отправить повторно»/«Отметить отправленным»).
    UNCERTAIN = "uncertain"
    FAILED = "failed"
    CANCELLED = "cancelled"


class MaxSettings(Base):
    """Единственная запись — бот мессенджера MAX для дублирования новостей
    в канал/группу (app/max_bot.py, настройки — app/max_settings.py).
    Бота создаёт подтверждённая организация на business.max.ru, токен
    шифруется тем же Fernet, что и остальные секреты API. last_marker —
    курсор GET /updates (scripts/poll_messengers.py). known_chats — JSON-список
    чатов/каналов, куда добавили бота (из апдейтов bot_added): готового
    способа узнать ID канала API MAX не даёт, страница настроек показывает
    их для выбора."""
    __tablename__ = "max_settings"

    id: Mapped[int] = mapped_column(primary_key=True)
    bot_token_encrypted: Mapped[str | None] = mapped_column(Text)
    # Имя бота — только для показа, берётся из GET /me при проверке связи.
    bot_username: Mapped[str | None] = mapped_column(String(64))
    # Куда дублировать новости — ID канала/группы. Пусто — не дублировать.
    # Бот должен быть администратором канала/группы.
    news_chat_id: Mapped[str | None] = mapped_column(String(64))
    # Закрытая группа правления — мост с чатом правления (app/board_chat.py).
    board_chat_id: Mapped[str | None] = mapped_column(String(64))
    last_marker: Mapped[int | None] = mapped_column(BigInteger)
    known_chats: Mapped[str | None] = mapped_column(Text)
    last_error: Mapped[str | None] = mapped_column(Text)
    last_polled_at: Mapped[dt.datetime | None] = mapped_column(DateTime)


class DiskExchangeSettings(Base):
    """Единственная запись — обмен режима белых списков с сайтом через
    Яндекс Диск (app/disk_exchange.py). Токен OAuth приложения с правом
    только «папка приложения» (аккаунт один на все кооперативы, у каждого
    своя папка и свой токен), шифруется тем же Fernet, что и остальные секреты; телефоны
    правления получают его со слепком. last_* — итог последнего опроса
    (scripts/field_exchange.py) для страницы настроек."""
    __tablename__ = "disk_exchange_settings"

    id: Mapped[int] = mapped_column(primary_key=True)
    token_encrypted: Mapped[str | None] = mapped_column(Text)
    # Подключение кнопкой «Подключить Диск» (OAuth с возвратом на сайт):
    # ключ продления и срок токена — cron продлевает его заранее. Токен,
    # вставленный вручную, срока не знает (expires_at пусто).
    refresh_encrypted: Mapped[str | None] = mapped_column(Text)
    expires_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    # Продлить не удалось — подключить заново (колокольчик админа).
    renew_error: Mapped[str | None] = mapped_column(Text)
    last_polled_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    last_error: Mapped[str | None] = mapped_column(Text)
    last_file_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    files_received: Mapped[int] = mapped_column(Integer, default=0, server_default="0")


class MessengerOutbox(Base):
    """Очередь исходящих сообщений в мессенджеры (app/messenger_outbox.py) —
    разбирается cron-скриптом scripts/poll_messengers.py раз в минуту, с
    повторами при недоступности сервиса/прокси. channel — куда: "telegram"
    или "max". kind="message" — текст text в chat_id (для MAX — user_id)
    (уведомления), kind="news" — новость news_id в группу из настроек:
    несколько шагов (текст, альбомы, документы), steps_done — сколько уже
    отправлено, повтор продолжает с места сбоя, не дублируя отправленное.
    url — ссылка «Читать на сайте», считается при постановке (в cron нет
    запроса, url_for(_external) там не построить)."""
    __tablename__ = "messenger_outbox"

    id: Mapped[int] = mapped_column(primary_key=True)
    channel: Mapped[str] = mapped_column(String(16), default="telegram", server_default="telegram")
    kind: Mapped[str] = mapped_column(String(16))
    chat_id: Mapped[str | None] = mapped_column(String(64))
    text: Mapped[str | None] = mapped_column(Text)
    news_id: Mapped[int | None] = mapped_column(ForeignKey("news.id", ondelete="SET NULL"), index=True)
    url: Mapped[str | None] = mapped_column(String(512))
    album_first: Mapped[bool] = mapped_column(Boolean, default=False)
    # Без звука у участников группы (Bot API: disable_notification).
    silent: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # Отложенная отправка: не раньше этого момента (UTC); первая попытка —
    # next_attempt_at = scheduled_at, отсчёт MAX_AGE — тоже от него.
    scheduled_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    steps_done: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[MessengerOutboxStatus] = mapped_column(
        Enum(MessengerOutboxStatus, values_callable=lambda e: [m.value for m in e], native_enum=False, length=16),
        default=MessengerOutboxStatus.PENDING, index=True,
    )
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow, index=True)
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow)
    sent_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    # Мост чата правления (app/board_chat.py): к какому сообщению чата
    # относится запись (копия в группу, удаление, закреп), и id копии в
    # мессенджере после отправки — по нему потом удаляют/закрепляют.
    board_message_id: Mapped[int | None] = mapped_column(
        ForeignKey("board_chat_message.id", ondelete="SET NULL"), index=True)
    external_id: Mapped[str | None] = mapped_column(String(64))

    news: Mapped["News | None"] = relationship()
    board_message: Mapped["BoardChatMessage | None"] = relationship()


class WebPushSettings(Base):
    """Единственная запись — ключи VAPID (см. RFC 8292) для push-уведомлений
    браузера (app/webpush.py, app/notifications.py). В отличие от
    TelegramSettings/MailboxSettings, эти ключи не заводятся у внешнего
    провайдера — генерируются самим приложением при первом обращении
    (см. webpush.get_or_create_settings), никакой ручной настройки не
    требуется. public_key отдаётся клиентскому JS как есть (не секрет,
    часть протокола — им браузер проверяет, что подписка создана именно
    для этого сервера); private_key_encrypted шифруется тем же Fernet,
    что и остальные секреты API."""
    __tablename__ = "webpush_settings"

    id: Mapped[int] = mapped_column(primary_key=True)
    public_key: Mapped[str | None] = mapped_column(Text)
    private_key_encrypted: Mapped[str | None] = mapped_column(Text)
    # "mailto:..." — требование VAPID (RFC 8292), контакт для push-сервисов
    # (Google/Mozilla и т.п.), если те захотят связаться по поводу
    # злоупотребления отправкой. Реквизиты кооператива подходят как есть.
    subject: Mapped[str | None] = mapped_column(String(255))


class WebPushSubscription(Base):
    """Одна подписка браузера на push — у одного User может быть несколько
    (разные устройства/браузеры), в отличие от email/Telegram, где канал
    один на человека. endpoint уникален — это и есть адрес конкретной
    подписки у push-сервиса браузера (FCM/Mozilla push и т.п.)."""
    __tablename__ = "webpush_subscription"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"), index=True)
    endpoint: Mapped[str] = mapped_column(Text, unique=True)
    p256dh: Mapped[str] = mapped_column(String(255))
    auth: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow)

    user: Mapped["User"] = relationship()


# ---------------------------------------------------------------------------
# Вход через Яндекс ID и VK ID (app/external_login.py)
# ---------------------------------------------------------------------------

class ExternalLoginSettings(Base):
    """Единственная запись — приложения Яндекс ID (oauth.yandex.ru) и VK ID
    (id.vk.com), через которые можно войти на сайт. Провайдер включён, когда
    заполнены его реквизиты. VK ID для сайта работает по OAuth 2.1 с PKCE —
    секрет приложения при обмене кода не нужен, хватает ID приложения."""
    __tablename__ = "external_login_settings"

    id: Mapped[int] = mapped_column(primary_key=True)
    yandex_client_id: Mapped[str | None] = mapped_column(String(64))
    yandex_client_secret_encrypted: Mapped[str | None] = mapped_column(Text)
    vk_client_id: Mapped[str | None] = mapped_column(String(32))


class ExternalIdentity(Base):
    """Привязка учётной записи к аккаунту у провайдера: provider — "yandex"
    или "vk", subject — постоянный ID пользователя у провайдера. Заводится
    при первом входе (по подтверждённому провайдером телефону, совпавшему с
    Person.phones) или вручную из профиля. У одной учётной записи — не больше
    одной привязки к каждому провайдеру."""
    __tablename__ = "external_identity"
    __table_args__ = (
        UniqueConstraint("provider", "subject", name="uq_external_identity_subject"),
        UniqueConstraint("user_id", "provider", name="uq_external_identity_user_provider"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"), index=True)
    provider: Mapped[str] = mapped_column(String(16))
    subject: Mapped[str] = mapped_column(String(64))
    # Как аккаунт называется у провайдера (логин Яндекса, имя в VK) — только
    # для показа в профиле.
    display_name: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow)
    last_login_at: Mapped[dt.datetime | None] = mapped_column(DateTime)

    user: Mapped["User"] = relationship()


# ---------------------------------------------------------------------------
# СМС (подтверждение регистрации по телефону, восстановление пароля)
# ---------------------------------------------------------------------------

class SmsSettings(Base):
    """Единственная запись — НЕ сами реквизиты СМС-провайдера (они переехали
    на карточку контрагента — см. CounterpartyApiCredential, тот же принцип
    настройки, что у Beget/будущих провайдеров), а ссылка, какой контрагент
    сейчас обслуживает отправку SMS-кодов входа/восстановления пароля
    (app/auth.py), плюс состояние последней тестовой отправки. Председатель
    выбирает контрагента на /sms/ из тех, у кого api_provider — один из
    app.sms.SMS_CAPABLE_PROVIDERS; сами email/api_key редактируются на
    карточке этого контрагента. ondelete="SET NULL" — удаление контрагента
    просто возвращает /sms/ к состоянию «провайдер не выбран», без падения."""
    __tablename__ = "sms_settings"

    id: Mapped[int] = mapped_column(primary_key=True)
    counterparty_id: Mapped[int | None] = mapped_column(ForeignKey("counterparty.id", ondelete="SET NULL"))

    last_test_result: Mapped[str | None] = mapped_column(Text)  # текст последней ошибки/успеха тестовой отправки
    last_test_at: Mapped[dt.datetime | None] = mapped_column(DateTime)

    counterparty: Mapped["Counterparty | None"] = relationship()


class VerificationCodePurpose(str, enum.Enum):
    PHONE_REGISTER = "phone_register"  # подтверждение номера при самостоятельной регистрации (см. auth.py)
    PASSWORD_RESET = "password_reset"  # восстановление пароля по email или телефону


class VerificationCode(Base):
    """Одноразовый код — общая механика и для подтверждения телефона при
    самостоятельной регистрации, и для восстановления пароля (по email
    ИЛИ телефону, канал определяется видом target — см. app/verification.py).
    Код хранится хэшем (werkzeug.security, тот же приём, что и пароль
    пользователя) — сырой код нигде в БД не остаётся, только в отправленном
    СМС/письме."""
    __tablename__ = "verification_code"

    id: Mapped[int] = mapped_column(primary_key=True)
    purpose: Mapped[VerificationCodePurpose] = mapped_column(Enum(VerificationCodePurpose), index=True)
    target: Mapped[str] = mapped_column(String(255), index=True)  # норм. телефон (только цифры) или email в нижнем регистре
    code_hash: Mapped[str] = mapped_column(String(255))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime)
    consumed_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow)
    # Непрозрачная полезная нагрузка, привязанная к коду — сейчас
    # используется только PHONE_REGISTER (хэш пароля, который человек ввёл
    # ДО подтверждения кода): так пароль ни разу не проходит через браузер
    # повторно между шагом "запросили код" и "подтвердили код" (а мог бы —
    # если бы гонять его туда-обратно скрытым полем формы), только его хэш
    # хранится здесь до момента подтверждения. См. app/verification.py.
    payload: Mapped[str | None] = mapped_column(Text)


class SmsLogStatus(str, enum.Enum):
    SENT = "sent"      # провайдер принял отправку (success=true в ответе API)
    FAILED = "failed"  # сетевая ошибка или провайдер отклонил (см. SmsLog.error)


class SmsLog(Base):
    """Журнал КАЖДОЙ попытки отправки SMS через провайдера (см. app/sms/
    __init__.py: _LoggingSmsClient — оборачивает любой SmsClient, не
    только SMS Aero) — регистрация по телефону, восстановление пароля,
    тестовая отправка со страницы настроек. Единственный способ
    диагностировать «SMS не приходят» (провайдер отклонил, кончился
    баланс, неверный номер и т.п.), поскольку сам провайдер не даёт
    отдельного личного кабинета для чтения отсюда.

    Пишется НЕЗАВИСИМО от исхода транзакции вызывающего кода — если бы
    запись лежала в общей сессии запроса, откат при ошибке отправки (см.
    auth.py: register_phone_confirm/forgot_password) стирал бы её вместе
    с остальным, и в логе не осталось бы как раз самых интересных случаев
    (неудачных отправок)."""
    __tablename__ = "sms_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    sent_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow, index=True)
    phone: Mapped[str] = mapped_column(String(20))  # нормализованные цифры, без кода страны (см. auth._normalize_phone_digits)
    text: Mapped[str] = mapped_column(Text)
    status: Mapped[SmsLogStatus] = mapped_column(Enum(SmsLogStatus), index=True)
    error: Mapped[str | None] = mapped_column(Text)  # текст ошибки провайдера/сети — только при status=failed

    # Поля ниже нужны только для восстановления пароля по SMS (единственное
    # место, откуда сейчас передаются purpose/person_id, см. auth.forgot_password)
    # — платная услуга, стоимость которой взыскивается с получателя (см.
    # FeeType "telecom_disputes"). Для остальных отправок (регистрация,
    # тестовая отправка) остаются NULL — они бесплатны для получателя, эти
    # SMS не нужно ни с кем сверять по стоимости.
    purpose: Mapped[str | None] = mapped_column(String(30), index=True)  # напр. "password_reset"
    person_id: Mapped[int | None] = mapped_column(ForeignKey("person.id", ondelete="SET NULL"), index=True)
    # id сообщения у провайдера (data.id в ответе SmsAeroClient.send()) — по
    # нему потом запрашивается реальная стоимость (см.
    # scripts/reconcile_sms_charges.py), т.к. в самом ответе на отправку
    # стоимость не приходит.
    provider_message_id: Mapped[str | None] = mapped_column(String(50))
    # Начисление за эту SMS создаётся отдельно (см. reconcile_sms_charges.py),
    # с задержкой — провайдер отдаёт стоимость не сразу, а в истории.
    charge_id: Mapped[int | None] = mapped_column(ForeignKey("charge.id", ondelete="SET NULL"), unique=True)

    person: Mapped["Person | None"] = relationship()
    charge: Mapped["Charge | None"] = relationship()


# ---------------------------------------------------------------------------
# Чат правления — плавающий виджет на всех страницах (см. app/board_chat.py)
# ---------------------------------------------------------------------------

class BoardChatMessage(Base):
    """Общий чат правления — хронологический лог; к сообщению можно приложить
    одну картинку (image_filename); автор может поправить своё сообщение (edited_at). Удаление — мягкое (deleted_at,
    строка остаётся для истории, в чате не показывается): своё сообщение —
    автор, любое — председатель. Закреплено не больше одного сообщения
    (pinned_at). Удаление, закреп, ответы и правка повторяются в группах
    правления в мессенджерах (app/board_chat.py, MessengerOutbox.board_message_id)."""
    __tablename__ = "board_chat_message"
    __table_args__ = (
        UniqueConstraint("source", "external_message_id", name="uq_board_chat_message_source_external"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    # NULL — сообщение пришло из группы правления в мессенджере от человека,
    # чей мессенджер не привязан к профилю члена правления (тогда автор —
    # external_author). См. app/board_chat.py: ingest_external.
    author_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"), index=True)
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow, index=True)
    # Откуда сообщение: "site" (виджет), "telegram" или "max" — группа
    # правления (TelegramSettings/MaxSettings.board_chat_id). Мост пересылает
    # сообщение во все точки, кроме той, откуда оно пришло.
    source: Mapped[str] = mapped_column(String(16), default="site", server_default="site")
    # Имя в мессенджере — только когда author_id не найден.
    external_author: Mapped[str | None] = mapped_column(String(128))
    # id сообщения в мессенджере — повторный апдейт не создаст дубль.
    external_message_id: Mapped[str | None] = mapped_column(String(64))
    deleted_at: Mapped[dt.datetime | None] = mapped_column(DateTime, index=True)
    deleted_by_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"))
    pinned_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    pinned_by_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"))
    # Ответ на сообщение (с сайта или из группы — по reply в мессенджере).
    reply_to_id: Mapped[int | None] = mapped_column(ForeignKey("board_chat_message.id", ondelete="SET NULL"))
    # Цитата — выделенный фрагмент сообщения reply_to (ответ не на всё
    # сообщение, а на кусок, как в Telegram); None — ответ на всё.
    reply_quote: Mapped[str | None] = mapped_column(Text)
    # Последняя правка текста (автором на сайте или в группе мессенджера).
    edited_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    # Последнее изменение уже отправленного сообщения — правка или реакции
    # (BoardChatReaction): опрос виджета по нему отдаёт обновлённые
    # сообщения, которые виджет уже показывает.
    changed_at: Mapped[dt.datetime | None] = mapped_column(DateTime, index=True)
    # Картинка или PDF (файл в UPLOAD_FOLDER, app/chat_files.py), с сайта или из группы мессенджера; body тогда может быть пустым.
    image_filename: Mapped[str | None] = mapped_column(String(255))
    file_name: Mapped[str | None] = mapped_column(String(255))  # исходное имя PDF; у картинок пусто

    author: Mapped["User | None"] = relationship(foreign_keys=[author_id])
    reply_to: Mapped["BoardChatMessage | None"] = relationship(remote_side=[id], foreign_keys=[reply_to_id])


class BoardChatReaction(Base):
    """Реакция на сообщение чата правления. С сайта — эмодзи из короткого
    набора (app/board_chat.py: REACTIONS), повторный клик снимает. Из группы
    правления в Telegram (source="telegram", апдейт message_reaction) — любой
    эмодзи: от члена правления с привязанным Telegram — от его имени
    (user_id), иначе от имени в мессенджере (external_*). В группы
    мессенджеров реакции с сайта не пересылаются."""
    __tablename__ = "board_chat_reaction"
    __table_args__ = (
        UniqueConstraint("message_id", "user_id", "emoji", name="uq_board_chat_reaction"),
        UniqueConstraint("message_id", "source", "external_user_id", "emoji", name="uq_board_chat_reaction_external"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    message_id: Mapped[int] = mapped_column(ForeignKey("board_chat_message.id", ondelete="CASCADE"), index=True)
    # NULL — реакция из мессенджера от человека без привязки к члену правления.
    user_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"))
    emoji: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow)
    # Откуда реакция: "site" или мессенджер (как BoardChatMessage.source).
    source: Mapped[str] = mapped_column(String(16), default="site", server_default="site")
    external_user_id: Mapped[str | None] = mapped_column(String(64))
    external_name: Mapped[str | None] = mapped_column(String(128))

    user: Mapped["User | None"] = relationship()


# ---------------------------------------------------------------------------
# Чат ревизионной комиссии — тот же плавающий виджет, но для другого
# избранного органа (RevisionCommission, см. governance.py), не для роли
# User.role — см. app/revision_chat.py
# ---------------------------------------------------------------------------

class RevisionChatMessage(Base):
    """Общий чат ревизионной комиссии — та же механика, что и у
    BoardChatMessage (см. там докстринг), отдельная таблица: состав
    ревизионной комиссии по уставу обычно не пересекается с правлением
    (см. RevisionCommission), поэтому и переписка разделена."""
    __tablename__ = "revision_chat_message"

    id: Mapped[int] = mapped_column(primary_key=True)
    author_id: Mapped[int] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"), index=True)
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow, index=True)
    image_filename: Mapped[str | None] = mapped_column(String(255))  # как у BoardChatMessage
    file_name: Mapped[str | None] = mapped_column(String(255))  # исходное имя PDF; у картинок пусто

    author: Mapped["User"] = relationship()


# ---------------------------------------------------------------------------
# Общий чат членов кооператива — см. app/member_chat.py
# ---------------------------------------------------------------------------

class MemberChatMessage(Base):
    """Общий чат — поля как у BoardChatMessage (см. там докстринг), но без
    моста с мессенджерами; отдельная таблица, чтобы переписка правления не
    попала к членам."""
    __tablename__ = "member_chat_message"

    id: Mapped[int] = mapped_column(primary_key=True)
    author_id: Mapped[int] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"), index=True)
    body: Mapped[str] = mapped_column(Text)
    image_filename: Mapped[str | None] = mapped_column(String(255))
    file_name: Mapped[str | None] = mapped_column(String(255))  # исходное имя PDF; у картинок пусто
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow, index=True)
    edited_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    # Последняя правка или реакция — по нему опрос отдаёт обновлённые.
    changed_at: Mapped[dt.datetime | None] = mapped_column(DateTime, index=True)
    deleted_at: Mapped[dt.datetime | None] = mapped_column(DateTime, index=True)
    deleted_by_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"))
    pinned_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    pinned_by_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"))
    reply_to_id: Mapped[int | None] = mapped_column(ForeignKey("member_chat_message.id", ondelete="SET NULL"))
    reply_quote: Mapped[str | None] = mapped_column(Text)

    author: Mapped["User"] = relationship(foreign_keys=[author_id])
    reply_to: Mapped["MemberChatMessage | None"] = relationship(remote_side=[id], foreign_keys=[reply_to_id])


class MemberChatReaction(Base):
    """Реакция на сообщение общего чата (набор — board_chat.REACTIONS)."""
    __tablename__ = "member_chat_reaction"
    __table_args__ = (UniqueConstraint("message_id", "user_id", "emoji", name="uq_member_chat_reaction"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    message_id: Mapped[int] = mapped_column(ForeignKey("member_chat_message.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"))
    emoji: Mapped[str] = mapped_column(String(16))

    user: Mapped["User"] = relationship()


# ---------------------------------------------------------------------------
# Заказные письма через Почту России (см. app/postal_letters.py). Два канала:
# основной — API ИС ЭПС «Система-Система» через агента на ПК председателя
# (там Рутокен с КЭП: подпись PDF и ГОСТ-TLS до Почты, см. agents/ezp/),
# статусы и ШПИ приходят сами; запасной — Excel-реестр (.xls) + PDF для
# ручной загрузки в otpravka.pochta.ru, статусы правление вносит вручную.
# ---------------------------------------------------------------------------

class PostalDispatchStatus(str, enum.Enum):
    DRAFT = "draft"          # письмо сформировано, ещё не включено в экспорт
    EXPORTED = "exported"    # включено в скачанный ZIP-пакет для otpravka.pochta.ru
    QUEUED = "queued"        # ждёт, пока агент ЭЗП заберёт, подпишет и отправит через API
    SENT = "sent"            # принято ИС ЭПС (requestCode) или вручную отмечено загруженным в ЛК Почты
    DELIVERED = "delivered"  # доставлено (статус ИС ЭПС или вручную по ЛК Почты)
    FAILED = "failed"        # Почта отклонила / доставка не удалась


class PostalDispatch(Base):
    """Одно заказное письмо (ЭЗП), отправляемое через otpravka.pochta.ru.

    document_id — сгенерированная PDF-печатная форма письма (Document с
    doc_type=LETTER), та же сущность, что и у остальных печатных форм
    кооператива — чтобы письмо было видно и в общем списке документов.
    reg_number — свой внутренний номер (LETTER_REG_NUMBER в реестре Почты,
    не более 30 символов, см. temp/Инструкция.docx) — Почта не требует
    реальной регистрации, годится произвольный уникальный номер; у новых
    писем «<год>-<порядковый номер письма в этом году>» (2026-1, 2026-2…,
    см. postal_letters.next_reg_number), у ранних — «ГСК-<id>».

    intro_text/closing_text — свой текст вводного и заключительного абзацев
    письма, если правление поправило черновик (NULL — стандартный текст, см.
    legal_docs/_macros.html: debt_notice_doc); categories — JSON-список видов
    задолженности, на которые формировалось письмо (legal_docs.debt_categories),
    чтобы PDF после правки текста пересобирался на ту же задолженность.
    """
    __tablename__ = "postal_dispatch"

    id: Mapped[int] = mapped_column(primary_key=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("person.id", ondelete="CASCADE"), index=True)
    document_id: Mapped[int | None] = mapped_column(ForeignKey("document.id", ondelete="SET NULL"), index=True)
    reg_number: Mapped[str] = mapped_column(String(30), unique=True)
    title: Mapped[str] = mapped_column(String(200))
    status: Mapped[PostalDispatchStatus] = mapped_column(Enum(PostalDispatchStatus), default=PostalDispatchStatus.DRAFT, index=True)
    tracking_number: Mapped[str | None] = mapped_column(String(20))  # ШПИ, вписывается вручную из ЛК Почты
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow)
    exported_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    sent_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    delivered_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    comment: Mapped[str | None] = mapped_column(Text)  # причина FAILED и т.п.
    created_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"))
    intro_text: Mapped[str | None] = mapped_column(Text)
    closing_text: Mapped[str | None] = mapped_column(Text)
    categories: Mapped[str | None] = mapped_column(Text)

    # Отправка через API ИС ЭПС (агент ЭЗП): requestCode из ответа POST
    # /letters, сырой статус из GET /letters/{requestCode}/status (ACCEPTED,
    # ONLINE_DELIVERED…) и когда его последний раз спрашивали — по нему агент
    # выдерживает рекомендованные Почтой интервалы опроса (п. 7.6.1).
    queued_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    api_request_code: Mapped[str | None] = mapped_column(String(64))
    api_status: Mapped[str | None] = mapped_column(String(32))
    api_checked_at: Mapped[dt.datetime | None] = mapped_column(DateTime)

    person: Mapped["Person"] = relationship()
    document: Mapped["Document | None"] = relationship()
    created_by: Mapped["User | None"] = relationship()


class PostalApiSettings(Base):
    """Единственная запись — подключение к API ИС ЭПС через агента ЭЗП
    (agents/ezp/ на ПК председателя). ID и токен отправителя от Почты здесь
    НЕ хранятся — они только в конфиге агента, запросы к Почте идёт он.
    sender_id — тот же ID отправителя, но несекретный: из него собирается
    sender.code = CODE_<id> в метаданных письма. agent_token_hash — sha256
    токена, которым агент авторизуется на сайте (сам токен показывается
    председателю один раз при выпуске)."""
    __tablename__ = "postal_api_settings"

    id: Mapped[int] = mapped_column(primary_key=True)
    sender_id: Mapped[str | None] = mapped_column(String(64))
    agent_token_hash: Mapped[str | None] = mapped_column(String(64))
    agent_last_seen_at: Mapped[dt.datetime | None] = mapped_column(DateTime)


class PostalLetterCounter(Base):
    """Последний выданный порядковый номер заказного письма за год (см.
    postal_letters.next_reg_number) — отдельно от самих писем: удалённое
    письмо могло уже уйти в личный кабинет Почты под своим номером, и
    «максимальный номер среди оставшихся + 1» выдал бы его повторно."""
    __tablename__ = "postal_letter_counter"

    year: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    last_number: Mapped[int] = mapped_column(Integer, default=0)


notification_group_user = Table(
    "notification_group_user",
    Base.metadata,
    Column("group_code", String(50), ForeignKey("notification_group.code", ondelete="CASCADE"), primary_key=True),
    Column("user_id", Integer, ForeignKey("user.id", ondelete="CASCADE"), primary_key=True),
)


class NotificationGroup(Base):
    """Состав получателей одной группы уведомлений правления (код — ключ
    notifications.BOARD_EVENT_GROUPS): группы пользователей ERP (roles —
    JSON-список кодов из notifications.RECIPIENT_ROLES: председатель,
    правление, бухгалтер, ревизионная комиссия) плюс отдельные люди
    (users). Получатель — каждый активный пользователь, попавший хоть в
    одно из двух. Нет строки для кода — группа ещё не настраивалась,
    действует notifications.DEFAULT_GROUP_ROLES. Настраивает правление на
    странице «Группы уведомлений» (app/notification_groups.py)."""
    __tablename__ = "notification_group"

    code: Mapped[str] = mapped_column(String(50), primary_key=True)
    roles: Mapped[str] = mapped_column(Text, default="[]")

    users: Mapped[list["User"]] = relationship(secondary=notification_group_user)


class FailureNotification(Base):
    """Счёт неудачных прогонов подряд и когда правлению последний раз
    сообщали о сбое фоновой синхронизации (банк, eWeLink, регистратор) —
    см. notifications.notify_failure. Cron
    опрашивает раз в минуту/пять, и без этой отметки сообщение о том же
    сбое уходило бы на каждый прогон."""
    __tablename__ = "failure_notification"

    id: Mapped[int] = mapped_column(primary_key=True)
    # Источник сбоя: "bank:<id счёта>", "counterparty_api:<id>", "ewelink",
    # "power_phase:<id устройства>" (фаза офлайн), "dvr:<id регистратора>".
    source: Mapped[str] = mapped_column(String(100), unique=True)
    # Неудачных прогонов подряд — уведомляем, только когда их набралось
    # достаточно (см. notifications.FREQUENT_FAILURE_THRESHOLD).
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)
    # Когда началась текущая серия неудач (первая неудача после удачного
    # прогона) — для порога по длительности (notify_failure: min_duration).
    failing_since: Mapped[dt.datetime | None] = mapped_column(DateTime)
    notified_at: Mapped[dt.datetime | None] = mapped_column(DateTime)


class FieldEntry(Base):
    """Запись, сделанная правлением на территории без сети (оффлайн-страница,
    app/offline_sync.py): показания, контрольные показания, новый счётчик,
    принятая оплата, новый человек, правка карточки, привязка к гаражу.

    uuid — от телефона: повторная отправка той же записи (оборвалась связь
    на середине) не создаёт дубль. payload — JSON того, что ввели в поле.
    status: applied — внесено в учёт; pending — ждёт подтверждения (оплату,
    принятую рядовым членом правления, проводит председатель или
    бухгалтер); review — не прошла проверку или есть расхождение, решает
    правление (/offline/entries); rejected — отклонена; done — сделано
    вручную на сайте. entity_type/entity_id — что получилось (показание,
    платёж, человек). captured_at — время на телефоне в момент записи."""
    __tablename__ = "field_entry"

    id: Mapped[int] = mapped_column(primary_key=True)
    uuid: Mapped[str] = mapped_column(String(36), unique=True, index=True)
    kind: Mapped[str] = mapped_column(String(30))
    status: Mapped[str] = mapped_column(String(20), index=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"), index=True)
    captured_at: Mapped[dt.datetime] = mapped_column(DateTime)
    received_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.now, index=True)
    payload: Mapped[str] = mapped_column(Text)
    photo_path: Mapped[str | None] = mapped_column(String(500))
    receipt_number: Mapped[str | None] = mapped_column(String(30), index=True)
    message: Mapped[str | None] = mapped_column(Text)
    entity_type: Mapped[str | None] = mapped_column(String(30))
    entity_id: Mapped[int | None] = mapped_column(Integer)
    resolved_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"))
    resolved_at: Mapped[dt.datetime | None] = mapped_column(DateTime)

    user: Mapped["User | None"] = relationship(foreign_keys=[user_id])
    resolved_by: Mapped["User | None"] = relationship(foreign_keys=[resolved_by_user_id])


class MaxUserRoute(Base):
    """Один бот MAX на все кооперативы сервера (app/max_router.py): в каком
    кооперативе привязан этот аккаунт MAX. Ведёт основной кооператив (он
    принимает апдейты и пересылает их остальным) — запись появляется, когда
    другой кооператив ответил «привязал». coop_code — MAX_COOP_CODE того
    кооператива; selected — с каким кооперативом человек сейчас работает
    в диалоге с ботом, если привязан в нескольких."""
    __tablename__ = "max_user_route"

    id: Mapped[int] = mapped_column(primary_key=True)
    max_user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    coop_code: Mapped[str] = mapped_column(String(64))
    selected: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    linked_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.now)

    __table_args__ = (UniqueConstraint("max_user_id", "coop_code", name="uq_max_user_route"),)


# ---------------------------------------------------------------------------
# Автоматика гаражей (app/garage_modules.py, прошивки — firmware/)
# ---------------------------------------------------------------------------

class GarageModule(Base):
    """Модуль автоматики (ESP32) в гараже: котёл и т.п. Модуль сам ходит на
    сайт (app/device_api.py) с токеном, в БД — только его sha256. Настройки
    (config, JSON по схеме вида) уходят модулю, когда его config_rev отстал."""
    __tablename__ = "garage_module"

    id: Mapped[int] = mapped_column(primary_key=True)
    garage_id: Mapped[int] = mapped_column(ForeignKey("garage.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(20))  # garage_modules.KINDS
    name: Mapped[str] = mapped_column(String(60))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow)
    # Одноразовый код привязки: вводится на самом модуле, меняется на токен.
    pair_code_hash: Mapped[str | None] = mapped_column(String(64), index=True)
    pair_expires_at: Mapped[dt.datetime | None] = mapped_column(DateTime)  # UTC
    token_hash: Mapped[str | None] = mapped_column(String(64), index=True)
    uid: Mapped[str | None] = mapped_column(String(20))        # MAC платы
    version: Mapped[str | None] = mapped_column(String(20))    # прошивка
    board: Mapped[str] = mapped_column(String(20), default="s2mini", server_default="s2mini")  # app/module_boards.py
    config: Mapped[str] = mapped_column(Text, default="{}")
    config_rev: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    device_rev: Mapped[int] = mapped_column(Integer, default=0, server_default="0")  # применено модулем
    manual: Mapped[str | None] = mapped_column(Text)           # JSON команды ручного режима
    manual_until: Mapped[dt.datetime | None] = mapped_column(DateTime)  # UTC
    state: Mapped[str | None] = mapped_column(Text)            # JSON последнего состояния
    rssi: Mapped[int | None] = mapped_column(Integer)
    seen_at: Mapped[dt.datetime | None] = mapped_column(DateTime)    # UTC, последний обмен
    viewed_at: Mapped[dt.datetime | None] = mapped_column(DateTime)  # UTC, страница открыта — опрос чаще
    alarms_sent: Mapped[str | None] = mapped_column(Text)      # JSON {код аварии: когда сообщили}
    update_firmware_id: Mapped[int | None] = mapped_column(ForeignKey("module_firmware.id", ondelete="SET NULL"))
    update_sent: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")  # образ уже скачан
    update_error: Mapped[str | None] = mapped_column(String(100))
    # Сети Wi-Fi (app/module_wifi.py): команды модулю с паролями — до их выполнения.
    wifi_rev: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    wifi_queue_encrypted: Mapped[str | None] = mapped_column(Text)  # Fernet, JSON
    wifi_state: Mapped[str | None] = mapped_column(Text)       # JSON {ssid, nets} со слов модуля
    command_error: Mapped[str | None] = mapped_column(String(20))  # чем кончилась последняя команда, module_remote.ERRORS

    garage: Mapped["Garage"] = relationship()
    update_firmware: Mapped["ModuleFirmware | None"] = relationship()


class ModuleButton(Base):
    """Кнопка пульта (app/module_remote.py) с кодом, записанным модулем."""
    __tablename__ = "module_button"

    id: Mapped[int] = mapped_column(primary_key=True)
    module_id: Mapped[int] = mapped_column(ForeignKey("garage_module.id", ondelete="CASCADE"), index=True)
    device: Mapped[str] = mapped_column(String(40))            # «Кондиционер» — кнопки одной техники вместе
    name: Mapped[str] = mapped_column(String(40))
    code: Mapped[str | None] = mapped_column(Text)             # None — ещё не записана


class ModuleCommand(Base):
    """Разовая команда модулю, ещё не выполненная. Номера не повторяются:
    по ним модуль отличает новую команду от уже полученной."""
    __tablename__ = "module_command"

    id: Mapped[int] = mapped_column(primary_key=True)
    module_id: Mapped[int] = mapped_column(ForeignKey("garage_module.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow)
    op: Mapped[str] = mapped_column(String(10))                # ir | key | learn | pair | forget
    button_id: Mapped[int | None] = mapped_column(ForeignKey("module_button.id", ondelete="CASCADE"))
    key: Mapped[str | None] = mapped_column(String(20))        # module_remote.KEYS

    button: Mapped["ModuleButton | None"] = relationship()

    __table_args__ = {"sqlite_autoincrement": True}


class ModuleFirmware(Base):
    """Прошивка в библиотеке сайта: загружает админ, модуль скачивает её
    сам, когда хозяин нажал «Обновить»."""
    __tablename__ = "module_firmware"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(20))
    board: Mapped[str] = mapped_column(String(20), default="s2mini", server_default="s2mini")  # app/module_boards.py
    version: Mapped[str] = mapped_column(String(20))
    sha256: Mapped[str] = mapped_column(String(64))
    size: Mapped[int] = mapped_column(Integer)
    notes: Mapped[str | None] = mapped_column(Text)
    uploaded_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow)
    image: Mapped[bytes] = mapped_column(LargeBinary, deferred=True)

    __table_args__ = (UniqueConstraint("kind", "board", "version", name="uq_module_firmware"),)
