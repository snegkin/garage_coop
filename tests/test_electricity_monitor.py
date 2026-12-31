"""
Тесты подсистемы мониторинга электроэнергии по фазам (app/ewelink/,
app/electricity_monitor.py, scripts/poll_ewelink.py).

Реальные сетевые запросы к облаку eWeLink не делаются (домен не в allowlist
сети окружения, а часть деталей официального OAuth2 Open API не подтверждена
живым тестом, см. app/ewelink/client.py): роуты и поллер тестируются с
подменённым (monkeypatch) клиентом, как и SberbankClient в test_bank_sync.py.
Разбор ответа устройства (parse_phase_snapshot) и построение authorize_url
проверяются отдельно, без сети.
"""
import datetime as dt
from decimal import Decimal
from urllib.parse import urlparse, parse_qs

import pytest

from app import database
from app.bank_api import crypto
from app.electricity_monitor import (
    HISTORY_FETCH_HOURS, RAW_READINGS_KEEP_DAYS, compact_old_readings, reading_from_snapshot,
    load_threshold, is_load,
)
from app.models import RoleEnum, EWeLinkAccount, PowerPhaseDevice, PowerPhaseReading
from app.ewelink import EWeLinkClient, EWeLinkTokens, EWeLinkApiError, EWeLinkAuthError, parse_phase_snapshot
from app.ewelink.client import AUTHORIZE_PAGE_URL, _extract_token_pair

from tests.conftest import make_user, login


def make_ewelink_account(db_session, **kwargs):
    account = EWeLinkAccount(**kwargs)
    db_session.add(account)
    db_session.flush()
    return account


def make_phase_device(db_session, label="Фаза A", ewelink_device_id="10023349b3", sort_order=0, **kwargs):
    device = PowerPhaseDevice(label=label, ewelink_device_id=ewelink_device_id, sort_order=sort_order, **kwargs)
    db_session.add(device)
    db_session.flush()
    return device


# ---------------------------------------------------------------------------
# Разбор ответа устройства (без сети)
# ---------------------------------------------------------------------------

def test_parse_phase_snapshot_reads_unsuffixed_keys():
    """params приходят домноженными на 100 (центиВатты/центиВольты/
    центиАмперы) — подтверждено 2026-09-01 сверкой с показаниями в
    приложении eWeLink на живых устройствах, см. parse_phase_snapshot()."""
    device = {"itemData": {"deviceid": "10023349b3", "online": True, "params": {
        "power": "61230", "voltage": "23150", "current": "265", "dayKwh": 579, "monthKwh": 1234,
        "sledOnline": "on", "switches": [{"switch": "on", "outlet": 0}],
    }}}
    snap = parse_phase_snapshot(device)
    assert snap.power_w == Decimal("612.3")
    assert snap.voltage_v == Decimal("231.5")
    assert snap.current_a == Decimal("2.65")
    assert snap.day_kwh == Decimal("5.79")
    assert snap.month_kwh == Decimal("12.34")
    assert snap.is_online is True
    assert snap.sled_online is True
    assert snap.switch_on is True


def test_parse_phase_snapshot_reads_switch_state_off():
    device = {"itemData": {"deviceid": "x", "online": True, "params": {
        "sledOnline": "off", "switches": [{"switch": "off", "outlet": 0}],
    }}}
    snap = parse_phase_snapshot(device)
    assert snap.sled_online is False
    assert snap.switch_on is False


def test_parse_phase_snapshot_switch_falls_back_to_top_level_key():
    """Прошивки без массива switches (одноканальные) — запасной вариант
    params["switch"] напрямую, см. _switch_on() в app/ewelink/client.py."""
    device = {"itemData": {"deviceid": "x", "online": True, "params": {"switch": "on"}}}
    snap = parse_phase_snapshot(device)
    assert snap.switch_on is True


def test_parse_phase_snapshot_reads_suffixed_keys():
    """Некоторые прошивки POWCT отдают параметры с суффиксом _00 (см.
    докстринг app/ewelink/client.py:POWER_KEYS) — сам суффикс не подтверждён
    живым тестом (подтверждён только вариант без суффикса), но масштаб ×100
    — общая для POWCT единица измерения, применяется к обоим вариантам."""
    device = {"itemData": {"deviceid": "x", "online": True, "params": {
        "power_00": "10000", "voltage_00": "22000", "current_00": "45",
    }}}
    snap = parse_phase_snapshot(device)
    assert snap.power_w == Decimal("100")
    assert snap.voltage_v == Decimal("220")
    assert snap.current_a == Decimal("0.45")


def test_parse_phase_snapshot_missing_fields_are_none():
    device = {"itemData": {"deviceid": "x", "online": False, "params": {}}}
    snap = parse_phase_snapshot(device)
    assert snap.power_w is None
    assert snap.voltage_v is None
    assert snap.current_a is None
    assert snap.day_kwh is None
    assert snap.month_kwh is None
    assert snap.is_online is False
    assert snap.sled_online is None
    assert snap.switch_on is None


# ---------------------------------------------------------------------------
# Клиент: authorize_url, разбор токенов (без сети)
# ---------------------------------------------------------------------------

def test_authorize_url_contains_required_params():
    """state и redirect_uri должны дойти до страницы авторизации без искажений —
    state сверяется в oauth_callback (защита от CSRF), redirect_uri должен
    совпасть символ-в-символ с тем, что указан в настройках приложения на
    dev.ewelink.cc, иначе eWeLink откажет в авторизации."""
    client = EWeLinkClient("my-app-id", "my-app-secret")
    url = client.authorize_url("https://coop.example/electricity/ewelink/callback", state="s3cr3t-state")

    parsed = urlparse(url)
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == AUTHORIZE_PAGE_URL
    qs = parse_qs(parsed.query)
    assert qs["state"] == ["s3cr3t-state"]
    assert qs["clientId"] == ["my-app-id"]
    assert qs["redirectUrl"] == ["https://coop.example/electricity/ewelink/callback"]
    assert qs["grantType"] == ["authorization_code"]
    assert "authorization" in qs and qs["authorization"][0]
    assert "nonce" in qs and "seq" in qs


def test_extract_token_pair_accepts_camel_case():
    at, rt = _extract_token_pair({"accessToken": "at1", "refreshToken": "rt1"})
    assert (at, rt) == ("at1", "rt1")


def test_extract_token_pair_accepts_short_names():
    at, rt = _extract_token_pair({"at": "at1", "rt": "rt1"})
    assert (at, rt) == ("at1", "rt1")


def test_extract_token_pair_raises_on_missing_fields():
    with pytest.raises(EWeLinkApiError):
        _extract_token_pair({"somethingElse": 1})


# ---------------------------------------------------------------------------
# Права доступа
# ---------------------------------------------------------------------------

def test_view_accessible_to_member(app, db, client):
    """Мониторинг доступен любому вошедшему члену кооператива — данные о
    текущем энергопотреблении не чувствительны; настройки подключения
    остаются только председателю (см. test_save_settings_requires_chairman
    и остальные test_*_requires_chairman ниже)."""
    make_user(db, "member1", "pass12345", role=RoleEnum.MEMBER)
    db.commit()
    login(client, "member1", "pass12345")

    resp = client.get("/electricity/")
    assert resp.status_code == 200


def test_view_accessible_to_board(app, db, client):
    make_user(db, "board1", "pass12345", role=RoleEnum.BOARD)
    db.commit()
    login(client, "board1", "pass12345")

    resp = client.get("/electricity/")
    assert resp.status_code == 200


def test_member_does_not_see_chairman_settings_buttons(app, db, client):
    """Открытие просмотра всем членам не должно раскрывать элементы
    настройки подключения — шаблон гейтит их отдельно через is_chairman()
    (см. electricity/monitor.html), это регресс-проверка именно этой
    развязки ролей."""
    make_user(db, "member1", "pass12345", role=RoleEnum.MEMBER)
    db.commit()
    login(client, "member1", "pass12345")

    body = client.get("/electricity/").get_data(as_text=True)
    # Не голая подстрока "Подключение к eWeLink" — она есть и в тексте
    # предупреждения "не настроено, обратитесь к председателю", видимом
    # всем; проверяем конкретно кнопку/модалку настроек.
    assert 'data-bs-target="#settingsModal"' not in body
    assert 'data-bs-target="#devicesModal"' not in body


def test_save_settings_requires_chairman(app, db, client):
    make_user(db, "board2", "pass12345", role=RoleEnum.BOARD)
    db.commit()
    login(client, "board2", "pass12345")

    resp = client.post("/electricity/settings", data={"app_id": "aid", "app_secret": "secret"})
    assert resp.status_code == 302
    db.expire_all()
    assert database.db_session.query(EWeLinkAccount).first() is None


# ---------------------------------------------------------------------------
# Сохранение настроек подключения (шифрование секретов)
# ---------------------------------------------------------------------------

def test_save_settings_stores_encrypted_secret(app, db, client):
    make_user(db, "chair1", "pass12345", role=RoleEnum.CHAIRMAN, is_admin=True)
    db.commit()
    login(client, "chair1", "pass12345")

    resp = client.post("/electricity/settings", data={"app_id": "my-app-id", "app_secret": "top-secret"})
    assert resp.status_code == 302

    db.expire_all()
    account = database.db_session.query(EWeLinkAccount).first()
    assert account.app_id == "my-app-id"
    assert account.app_secret_encrypted != "top-secret"
    with app.app_context():
        assert crypto.decrypt(account.app_secret_encrypted) == "top-secret"


def test_save_settings_blank_secret_keeps_existing(app, db, client):
    account = make_ewelink_account(db, app_id="old-id", app_secret_encrypted=None)
    account.app_secret_encrypted = crypto.encrypt("original-secret")
    make_user(db, "chair2", "pass12345", role=RoleEnum.CHAIRMAN, is_admin=True)
    db.commit()
    login(client, "chair2", "pass12345")

    resp = client.post("/electricity/settings", data={"app_id": "old-id", "app_secret": ""})
    assert resp.status_code == 302

    db.expire_all()
    account = database.db_session.query(EWeLinkAccount).first()
    with app.app_context():
        assert crypto.decrypt(account.app_secret_encrypted) == "original-secret"


def test_save_settings_credential_change_resets_tokens_and_family(app, db, client):
    """Смена App ID делает сохранённые токены/выбор дома бессмысленными —
    они получены для другого приложения на dev.ewelink.cc и должны сбрасываться."""
    account = make_ewelink_account(
        db, app_id="old-id", family_id="fam-1",
        access_token_encrypted="enc-at", refresh_token_encrypted="enc-rt",
        token_obtained_at=dt.datetime.utcnow(),
    )
    account.app_secret_encrypted = crypto.encrypt("secret")
    make_user(db, "chair3", "pass12345", role=RoleEnum.CHAIRMAN, is_admin=True)
    db.commit()
    login(client, "chair3", "pass12345")

    resp = client.post("/electricity/settings", data={"app_id": "new-id", "app_secret": ""})
    assert resp.status_code == 302

    db.expire_all()
    account = database.db_session.query(EWeLinkAccount).first()
    assert account.app_id == "new-id"
    assert account.access_token_encrypted is None
    assert account.refresh_token_encrypted is None
    assert account.family_id is None


# ---------------------------------------------------------------------------
# Авторизация (OAuth2 authorization code) и выбор дома
# ---------------------------------------------------------------------------

class _FakeAuthClient:
    """Подмена EWeLinkClient для start_oauth/oauth_callback — не делает
    сетевых запросов, но ведёт себя как настоящий клиент достаточно, чтобы
    проверить, что роуты правильно передают code/redirect_uri и сохраняют
    результат exchange_code()."""

    def __init__(self):
        self.tokens = None
        self.region = "eu"
        self.rotated_refresh_token = None
        self.exchanged_with = None

    def authorize_url(self, redirect_uri, state):
        return f"https://fake.example/authorize?state={state}&redirect_uri={redirect_uri}"

    def exchange_code(self, code, redirect_uri):
        self.exchanged_with = (code, redirect_uri)
        self.tokens = EWeLinkTokens(access_token="at1", refresh_token="rt1", region=self.region, obtained_at=0.0)
        return self.tokens

    def list_families(self):
        # После успешной авторизации view() сразу подгружает список домов,
        # чтобы предложить выбор — здесь достаточно вернуть пустой список.
        return []


def test_start_oauth_without_credentials_shows_warning(app, db, client):
    make_user(db, "chair4", "pass12345", role=RoleEnum.CHAIRMAN, is_admin=True)
    db.commit()
    login(client, "chair4", "pass12345")

    resp = client.get("/electricity/ewelink/authorize", follow_redirects=True)
    assert resp.status_code == 200
    assert "app id" in resp.get_data(as_text=True).lower()


def test_start_oauth_redirects_to_authorize_page(app, db, client, monkeypatch):
    account = make_ewelink_account(db, app_id="aid")
    account.app_secret_encrypted = crypto.encrypt("secret")
    make_user(db, "chair5", "pass12345", role=RoleEnum.CHAIRMAN, is_admin=True)
    db.commit()
    login(client, "chair5", "pass12345")

    from app import electricity_monitor
    monkeypatch.setattr(electricity_monitor, "build_client", lambda acc: _FakeAuthClient())

    resp = client.get("/electricity/ewelink/authorize")
    assert resp.status_code == 302
    assert resp.headers["Location"].startswith("https://fake.example/authorize?state=")


def test_oauth_callback_rejects_state_mismatch(app, db, client):
    make_user(db, "chair6", "pass12345", role=RoleEnum.CHAIRMAN, is_admin=True)
    db.commit()
    login(client, "chair6", "pass12345")

    resp = client.get("/electricity/ewelink/callback?code=abc&state=wrong", follow_redirects=True)
    assert resp.status_code == 200
    assert "не совпадает" in resp.get_data(as_text=True).lower()


def test_oauth_callback_exchanges_code_and_stores_tokens(app, db, client, monkeypatch):
    account = make_ewelink_account(db, app_id="aid")
    account.app_secret_encrypted = crypto.encrypt("secret")
    make_user(db, "chair7", "pass12345", role=RoleEnum.CHAIRMAN, is_admin=True)
    db.commit()
    login(client, "chair7", "pass12345")

    from app import electricity_monitor
    fake = _FakeAuthClient()
    monkeypatch.setattr(electricity_monitor, "build_client", lambda acc: fake)

    start_resp = client.get("/electricity/ewelink/authorize")
    state = parse_qs(urlparse(start_resp.headers["Location"]).query)["state"][0]

    resp = client.get(f"/electricity/ewelink/callback?code=thecode&state={state}&region=us", follow_redirects=True)
    assert resp.status_code == 200
    assert "успешно" in resp.get_data(as_text=True).lower()
    assert fake.exchanged_with[0] == "thecode"
    assert fake.exchanged_with[1].endswith("/electricity/ewelink/callback")

    db.expire_all()
    account = database.db_session.query(EWeLinkAccount).first()
    assert account.access_token_encrypted is not None
    with app.app_context():
        assert crypto.decrypt(account.access_token_encrypted) == "at1"
    assert account.family_id is None  # новая авторизация — дом нужно выбрать заново


def test_oauth_callback_without_code_shows_error(app, db, client):
    make_user(db, "chair7b", "pass12345", role=RoleEnum.CHAIRMAN, is_admin=True)
    db.commit()
    login(client, "chair7b", "pass12345")

    # без предварительного start_oauth (нет ожидаемого state в сессии) —
    # запрос без code тоже должен быть отклонён с понятным сообщением, а не 500.
    resp = client.get("/electricity/ewelink/callback?error=access_denied", follow_redirects=True)
    assert resp.status_code == 200
    assert "код авторизации" in resp.get_data(as_text=True).lower()


def test_save_family_sets_family_id(app, db, client):
    account = make_ewelink_account(db, app_id="aid")
    account.app_secret_encrypted = crypto.encrypt("secret")
    account.access_token_encrypted = crypto.encrypt("at")
    account.refresh_token_encrypted = crypto.encrypt("rt")
    make_user(db, "chair8", "pass12345", role=RoleEnum.CHAIRMAN, is_admin=True)
    db.commit()
    login(client, "chair8", "pass12345")

    resp = client.post("/electricity/ewelink/family", data={"family_id": "fam-1"})
    assert resp.status_code == 302

    db.expire_all()
    account = database.db_session.query(EWeLinkAccount).first()
    assert account.family_id == "fam-1"


# ---------------------------------------------------------------------------
# Привязка устройств к фазам
# ---------------------------------------------------------------------------

def test_save_devices_creates_three_phases(app, db, client):
    make_user(db, "chair9", "pass12345", role=RoleEnum.CHAIRMAN, is_admin=True)
    db.commit()
    login(client, "chair9", "pass12345")

    resp = client.post("/electricity/devices", data={
        "label_a": "Фаза A", "device_id_a": "10023349b3",
        "label_b": "Фаза B", "device_id_b": "1002334597",
        "label_c": "Фаза C", "device_id_c": "1002333baf",
    })
    assert resp.status_code == 302

    db.expire_all()
    devices = (
        database.db_session.query(PowerPhaseDevice)
        .order_by(PowerPhaseDevice.sort_order)
        .all()
    )
    assert [d.ewelink_device_id for d in devices] == ["10023349b3", "1002334597", "1002333baf"]
    assert [d.label for d in devices] == ["Фаза A", "Фаза B", "Фаза C"]


def test_save_devices_skips_blank_device_id(app, db, client):
    """Третья фаза ещё не подключена — форма отправляется с пустым полем,
    и она просто не создаётся, вместо ошибки."""
    make_user(db, "chair10", "pass12345", role=RoleEnum.CHAIRMAN, is_admin=True)
    db.commit()
    login(client, "chair10", "pass12345")

    resp = client.post("/electricity/devices", data={
        "label_a": "Фаза A", "device_id_a": "10023349b3",
        "label_b": "Фаза B", "device_id_b": "1002334597",
        "label_c": "Фаза C", "device_id_c": "",
    })
    assert resp.status_code == 302

    db.expire_all()
    devices = database.db_session.query(PowerPhaseDevice).all()
    assert len(devices) == 2


def test_save_devices_updates_existing_by_sort_order(app, db, client):
    make_phase_device(db, label="Фаза A", ewelink_device_id="old-device", sort_order=0)
    make_user(db, "chair11", "pass12345", role=RoleEnum.CHAIRMAN, is_admin=True)
    db.commit()
    login(client, "chair11", "pass12345")

    resp = client.post("/electricity/devices", data={
        "label_a": "Фаза A (обновлено)", "device_id_a": "new-device",
        "label_b": "", "device_id_b": "",
        "label_c": "", "device_id_c": "",
    })
    assert resp.status_code == 302

    db.expire_all()
    devices = database.db_session.query(PowerPhaseDevice).all()
    assert len(devices) == 1
    assert devices[0].ewelink_device_id == "new-device"
    assert devices[0].label == "Фаза A (обновлено)"


# ---------------------------------------------------------------------------
# Отображение последних показаний
# ---------------------------------------------------------------------------

def test_view_shows_latest_reading_per_device(app, db, client):
    device = make_phase_device(db)
    db.add(PowerPhaseReading(
        device_id=device.id, ts=dt.datetime.utcnow() - dt.timedelta(minutes=5),
        power_w=Decimal("500"), voltage_v=Decimal("220"), current_a=Decimal("2.3"), is_online=True,
    ))
    db.add(PowerPhaseReading(
        device_id=device.id, ts=dt.datetime.utcnow(),
        power_w=Decimal("612.3"), voltage_v=Decimal("231.5"), current_a=Decimal("2.65"), is_online=True,
    ))
    make_user(db, "board3", "pass12345", role=RoleEnum.BOARD)
    db.commit()
    login(client, "board3", "pass12345")

    resp = client.get("/electricity/")
    assert resp.status_code == 200
    # последний по времени снимок (612.3 Вт = 0.61 кВт), не первый (500 Вт = 0.50 кВт)
    # — см. .desc() в electricity_monitor.view; мощность отображается в кВт (612.3 / 1000),
    # разделитель дробной части — запятая (локаль ru по умолчанию, см. fmt2()).
    assert "0,61" in resp.get_data(as_text=True)


def test_view_shows_and_sums_day_month_kwh_across_phases(app, db, client):
    """day_kwh/month_kwh — обычные колонки PowerPhaseReading (см. models.py),
    заполняются поллером напрямую из PhaseSnapshot. Суммируются по всем
    фазам так же, как total_power."""
    device_a = make_phase_device(db, label="Фаза A", ewelink_device_id="dev-a", sort_order=0)
    device_b = make_phase_device(db, label="Фаза B", ewelink_device_id="dev-b", sort_order=1)
    db.add(PowerPhaseReading(
        device_id=device_a.id, ts=dt.datetime.utcnow(), power_w=Decimal("300"), is_online=True,
        day_kwh=Decimal("5.79"), month_kwh=Decimal("120.50"),
    ))
    db.add(PowerPhaseReading(
        device_id=device_b.id, ts=dt.datetime.utcnow(), power_w=Decimal("200"), is_online=True,
        day_kwh=Decimal("4.21"), month_kwh=Decimal("90.00"),
    ))
    make_user(db, "board17", "pass12345", role=RoleEnum.BOARD)
    db.commit()
    login(client, "board17", "pass12345")

    resp = client.get("/electricity/")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "5,79" in body and "4,21" in body  # показания каждой фазы в её карточке
    assert "10,00" in body  # 5.79 + 4.21 — суммарный расход за сегодня
    assert "210,50" in body  # 120.5 + 90.0 — суммарный расход за месяц


def test_view_shows_switch_off_badge(app, db, client):
    device = make_phase_device(db)
    db.add(PowerPhaseReading(
        device_id=device.id, ts=dt.datetime.utcnow(), power_w=Decimal("0"), is_online=True,
        switch_on=False, sled_online=True,
    ))
    make_user(db, "board18", "pass12345", role=RoleEnum.BOARD)
    db.commit()
    login(client, "board18", "pass12345")

    resp = client.get("/electricity/")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "реле выкл" in body
    assert "LED" in body


def test_reading_from_snapshot_offline_keeps_no_values():
    """Офлайн-устройство облако отдаёт с последними известными params —
    сохранять их как показания нельзя (2026-10-08: сутки одних и тех же чисел)."""
    device = {"itemData": {"online": False, "params": {"power": "3577", "voltage": "24042", "dayKwh": 90}}}
    ts = dt.datetime(2026, 10, 9, 6, 23)
    reading = reading_from_snapshot(1, parse_phase_snapshot(device), ts)
    assert reading.is_online is False and reading.ts == ts
    assert reading.power_w is None and reading.voltage_v is None and reading.day_kwh is None

    device["itemData"]["online"] = True
    reading = reading_from_snapshot(1, parse_phase_snapshot(device), ts)
    assert reading.is_online is True and reading.power_w == Decimal("35.77")


def test_view_offline_device_shows_since_and_last_data_excluded_from_totals(app, db, client):
    device_a = make_phase_device(db, label="Фаза A", ewelink_device_id="dev-a", sort_order=0)
    device_b = make_phase_device(db, label="Фаза B", ewelink_device_id="dev-b", sort_order=1)
    now = dt.datetime.utcnow()
    db.add(PowerPhaseReading(device_id=device_a.id, ts=now - dt.timedelta(minutes=30), power_w=Decimal("1234"),
                             day_kwh=Decimal("7.77"), is_online=True))
    db.add(PowerPhaseReading(device_id=device_a.id, ts=now - dt.timedelta(minutes=29), is_online=False))
    db.add(PowerPhaseReading(device_id=device_a.id, ts=now, is_online=False))
    db.add(PowerPhaseReading(device_id=device_b.id, ts=now, power_w=Decimal("500"), day_kwh=Decimal("1.11"),
                             is_online=True))
    make_user(db, "board19", "pass12345", role=RoleEnum.BOARD)
    db.commit()
    login(client, "board19", "pass12345")

    body = client.get("/electricity/").get_data(as_text=True)
    assert "Нет связи с устройством с" in body
    offline_since = (now - dt.timedelta(minutes=29)).isoformat()
    assert f'data-utc-datetime="{offline_since}Z"' in body
    assert "1,23" in body  # последние реальные данные фазы A — в её карточке
    # итоги — только по фазе B на связи
    assert "0,50" in body and "1,11" in body and "8,88" not in body
    assert "Без учёта фаз офлайн." in body


def test_view_stale_poll_is_not_online_and_excluded_from_totals(app, db, client):
    """Опрос давно не проходит (истёк токен, нет сети) — последняя отметка
    «онлайн» уже ничего не значит: «нет свежих данных», не «онлайн», и в
    итоги фаза не входит."""
    device_a = make_phase_device(db, label="Фаза A", ewelink_device_id="dev-a", sort_order=0)
    device_b = make_phase_device(db, label="Фаза B", ewelink_device_id="dev-b", sort_order=1)
    device_c = make_phase_device(db, label="Фаза C", ewelink_device_id="dev-c", sort_order=2)
    now = dt.datetime.utcnow()
    stale_ts = now - dt.timedelta(minutes=11)
    db.add(PowerPhaseReading(device_id=device_a.id, ts=stale_ts, power_w=Decimal("1234"),
                             day_kwh=Decimal("7.77"), is_online=True, switch_on=False))
    # офлайн-отметка, но и она давняя — тоже «нет свежих данных», не «офлайн»
    db.add(PowerPhaseReading(device_id=device_c.id, ts=now - dt.timedelta(minutes=40), power_w=Decimal("999"),
                             is_online=True))
    db.add(PowerPhaseReading(device_id=device_c.id, ts=now - dt.timedelta(minutes=30), is_online=False))
    db.add(PowerPhaseReading(device_id=device_b.id, ts=now - dt.timedelta(minutes=9), power_w=Decimal("500"),
                             day_kwh=Decimal("1.11"), is_online=True))
    make_user(db, "board20", "pass12345", role=RoleEnum.BOARD)
    db.commit()
    login(client, "board20", "pass12345")

    body = client.get("/electricity/").get_data(as_text=True)
    assert body.count("нет свежих данных") == 2  # A и C; B (9 минут) — ещё онлайн
    assert body.count('badge bg-success">онлайн') == 1
    assert "офлайн</span>" not in body and "Нет связи с устройством с" not in body
    assert "реле выкл" not in body  # состояние реле тоже давнее
    assert f'data-utc-datetime="{stale_ts.isoformat()}Z"' in body
    assert "1,23" in body and "1,00" in body  # последние известные показания A и C — в карточках
    assert "0,50" in body and "1,11" in body and "8,88" not in body  # итоги — только B
    assert "Без учёта фаз без свежих данных." in body


# ---------------------------------------------------------------------------
# /electricity/history-data — JSON для графика (см. monitor.html)
# ---------------------------------------------------------------------------

def test_history_data_offline_marks_are_null_points(app, db, client):
    device = make_phase_device(db)
    now = dt.datetime.utcnow()
    db.add(PowerPhaseReading(device_id=device.id, ts=now - dt.timedelta(minutes=2), power_w=Decimal("100")))
    db.add(PowerPhaseReading(device_id=device.id, ts=now - dt.timedelta(minutes=1), is_online=False))
    db.add(PowerPhaseReading(device_id=device.id, ts=now, power_w=Decimal("200")))
    make_user(db, "board20", "pass12345", role=RoleEnum.BOARD)
    db.commit()
    login(client, "board20", "pass12345")

    points = client.get("/electricity/history-data").get_json()["devices"][0]["points"]
    assert [p["w"] for p in points] == [100.0, None, 200.0]


def test_history_data_returns_points_in_watts_per_device(app, db, client):
    device_a = make_phase_device(db, label="Фаза A", ewelink_device_id="dev-a", sort_order=0)
    device_b = make_phase_device(db, label="Фаза B", ewelink_device_id="dev-b", sort_order=1)
    now = dt.datetime.utcnow()
    db.add(PowerPhaseReading(device_id=device_a.id, ts=now - dt.timedelta(minutes=10), power_w=Decimal("300.5")))
    db.add(PowerPhaseReading(device_id=device_a.id, ts=now, power_w=Decimal("310.25")))
    db.add(PowerPhaseReading(device_id=device_b.id, ts=now, power_w=Decimal("50")))
    make_user(db, "board4", "pass12345", role=RoleEnum.BOARD)
    db.commit()
    login(client, "board4", "pass12345")

    # без since/until — последние HISTORY_FETCH_HOURS часов по умолчанию (данные свежие, попадают)
    resp = client.get("/electricity/history-data")
    assert resp.status_code == 200
    data = resp.get_json()
    by_id = {d["id"]: d for d in data["devices"]}
    # отдаёт Вт как хранится в БД (не кВт) — перевод единиц делает JS на клиенте
    assert [p["w"] for p in by_id[device_a.id]["points"]] == [300.5, 310.25]
    assert by_id[device_a.id]["label"] == "Фаза A"
    assert [p["w"] for p in by_id[device_b.id]["points"]] == [50.0]
    # ts сериализован с суффиксом "Z" — иначе JS Date() на клиенте трактует
    # naive-строку как локальное время, а не UTC (см. models.py)
    assert by_id[device_a.id]["points"][0]["t"].endswith("Z")


def test_history_data_defaults_to_last_history_hours(app, db, client):
    """Без since/until — окно в HISTORY_FETCH_HOURS часов от текущего момента."""
    device = make_phase_device(db)
    now = dt.datetime.utcnow()
    db.add(PowerPhaseReading(device_id=device.id, ts=now - dt.timedelta(hours=HISTORY_FETCH_HOURS + 1), power_w=Decimal("999")))
    db.add(PowerPhaseReading(device_id=device.id, ts=now, power_w=Decimal("42")))
    make_user(db, "board5", "pass12345", role=RoleEnum.BOARD)
    db.commit()
    login(client, "board5", "pass12345")

    resp = client.get("/electricity/history-data")
    data = resp.get_json()
    points = data["devices"][0]["points"]
    assert [p["w"] for p in points] == [42.0]


def test_history_data_respects_explicit_since_until(app, db, client):
    """since/until — ISO UTC с суффиксом "Z", как их шлёт JS (Date#toISOString());
    см. _parse_iso_utc в electricity_monitor.py."""
    device = make_phase_device(db)
    base = dt.datetime(2026, 1, 1, 12, 0, 0)
    db.add(PowerPhaseReading(device_id=device.id, ts=base, power_w=Decimal("10")))
    db.add(PowerPhaseReading(device_id=device.id, ts=base + dt.timedelta(hours=1), power_w=Decimal("20")))
    db.add(PowerPhaseReading(device_id=device.id, ts=base + dt.timedelta(hours=2), power_w=Decimal("30")))
    make_user(db, "board6", "pass12345", role=RoleEnum.BOARD)
    db.commit()
    login(client, "board6", "pass12345")

    since = (base + dt.timedelta(minutes=30)).isoformat() + "Z"
    until = (base + dt.timedelta(hours=1, minutes=30)).isoformat() + "Z"
    resp = client.get(f"/electricity/history-data?since={since}&until={until}")
    data = resp.get_json()
    points = data["devices"][0]["points"]
    assert [p["w"] for p in points] == [20.0]


def test_history_data_accessible_to_member(app, db, client):
    make_phase_device(db)
    make_user(db, "member1", "pass12345", role=RoleEnum.MEMBER)
    db.commit()
    login(client, "member1", "pass12345")

    resp = client.get("/electricity/history-data")
    assert resp.status_code == 200


def test_downsample_keeps_max_points_and_endpoints():
    from app.electricity_monitor import _downsample

    rows = list(range(1000))
    result = _downsample(rows, 100)
    assert len(result) == 100
    assert result[0] == 0
    # шаг равномерный по индексу, не усреднение — см. докстринг _downsample
    assert result == sorted(result)

    small = list(range(10))
    assert _downsample(small, 100) == small


def test_chart_points_keep_extremes_of_dropped_rows():
    """Пик между оставшимися точками не теряется: он в hi соседней точки."""
    from app.electricity_monitor import _chart_points

    start = dt.datetime(2026, 1, 1)
    power = [100, 100, 3000, 100, 50, None]
    rows = [(start + dt.timedelta(minutes=i), None if w is None else Decimal(w)) for i, w in enumerate(power)]
    points = _chart_points(rows, 2)
    assert [(p["w"], p["lo"], p["hi"]) for p in points] == [(100, 100, 3000), (100, 50, 100)]
    # и время — на какой секунде после точки было крайнее значение
    assert (points[0]["hi_s"], points[1]["lo_s"]) == (120, 60)

    # без прореживания — только сами значения
    assert _chart_points(rows, 100)[0] == {"t": "2026-01-01T00:00:00Z", "w": 100.0}
    assert _chart_points([], 100) == []


# ---------------------------------------------------------------------------
# test-connection: refresh при протухшем токене, ожидаемые состояния
# ---------------------------------------------------------------------------

class _FakeClient:
    def __init__(self, tokens=None, fail_list_devices_once=False, raise_on_list=None):
        self.tokens = tokens
        self._fail_once = fail_list_devices_once
        self._raise_on_list = raise_on_list
        self.rotated_refresh_token = None

    def list_devices(self, family_id):
        if self._raise_on_list:
            raise self._raise_on_list
        if self._fail_once:
            self._fail_once = False
            raise EWeLinkAuthError("token expired")
        return []

    def refresh(self):
        self.tokens = EWeLinkTokens(access_token="at2", refresh_token="rt2", region="eu", obtained_at=0.0)
        return self.tokens


def test_test_connection_without_credentials_shows_warning(app, db, client):
    make_user(db, "chair12", "pass12345", role=RoleEnum.CHAIRMAN, is_admin=True)
    db.commit()
    login(client, "chair12", "pass12345")

    resp = client.post("/electricity/test-connection", follow_redirects=True)
    assert resp.status_code == 200
    assert "app id" in resp.get_data(as_text=True).lower()


def test_test_connection_without_token_shows_warning(app, db, client, monkeypatch):
    account = make_ewelink_account(db, app_id="aid")
    account.app_secret_encrypted = crypto.encrypt("secret")
    make_user(db, "chair13", "pass12345", role=RoleEnum.CHAIRMAN, is_admin=True)
    db.commit()
    login(client, "chair13", "pass12345")

    from app import electricity_monitor
    monkeypatch.setattr(electricity_monitor, "build_client", lambda acc: _FakeClient())

    resp = client.post("/electricity/test-connection", follow_redirects=True)
    assert resp.status_code == 200
    assert "авторизацию" in resp.get_data(as_text=True).lower()


def test_test_connection_without_family_shows_warning(app, db, client, monkeypatch):
    account = make_ewelink_account(db, app_id="aid")
    account.app_secret_encrypted = crypto.encrypt("secret")
    make_user(db, "chair14", "pass12345", role=RoleEnum.CHAIRMAN, is_admin=True)
    db.commit()
    login(client, "chair14", "pass12345")

    tokens = EWeLinkTokens(access_token="at", refresh_token="rt", region="eu", obtained_at=0.0)
    from app import electricity_monitor
    monkeypatch.setattr(electricity_monitor, "build_client", lambda acc: _FakeClient(tokens=tokens))

    resp = client.post("/electricity/test-connection", follow_redirects=True)
    assert resp.status_code == 200
    assert "дом" in resp.get_data(as_text=True).lower()


def test_test_connection_refreshes_on_expired_token(app, db, client, monkeypatch):
    account = make_ewelink_account(db, app_id="aid", family_id="fam-1")
    account.app_secret_encrypted = crypto.encrypt("secret")
    account.access_token_encrypted = crypto.encrypt("old-at")
    account.refresh_token_encrypted = crypto.encrypt("old-rt")
    account.token_obtained_at = dt.datetime.utcnow()
    make_user(db, "chair15", "pass12345", role=RoleEnum.CHAIRMAN, is_admin=True)
    db.commit()
    login(client, "chair15", "pass12345")

    existing_tokens = EWeLinkTokens(access_token="old-at", refresh_token="old-rt", region="eu", obtained_at=0.0)
    from app import electricity_monitor
    monkeypatch.setattr(
        electricity_monitor, "build_client",
        lambda acc: _FakeClient(tokens=existing_tokens, fail_list_devices_once=True),
    )

    resp = client.post("/electricity/test-connection", follow_redirects=True)
    assert resp.status_code == 200
    assert "работает" in resp.get_data(as_text=True).lower()

    db.expire_all()
    account = database.db_session.query(EWeLinkAccount).first()
    with app.app_context():
        assert crypto.decrypt(account.access_token_encrypted) == "at2"


def test_test_connection_shows_api_error(app, db, client, monkeypatch):
    account = make_ewelink_account(db, app_id="aid", family_id="fam-1")
    account.app_secret_encrypted = crypto.encrypt("secret")
    account.access_token_encrypted = crypto.encrypt("at")
    account.refresh_token_encrypted = crypto.encrypt("rt")
    make_user(db, "chair16", "pass12345", role=RoleEnum.CHAIRMAN, is_admin=True)
    db.commit()
    login(client, "chair16", "pass12345")

    tokens = EWeLinkTokens(access_token="at", refresh_token="rt", region="eu", obtained_at=0.0)
    from app import electricity_monitor
    monkeypatch.setattr(
        electricity_monitor, "build_client",
        lambda acc: _FakeClient(tokens=tokens, raise_on_list=EWeLinkApiError("сеть недоступна")),
    )

    resp = client.post("/electricity/test-connection", follow_redirects=True)
    assert resp.status_code == 200
    assert "сеть недоступна" in resp.get_data(as_text=True)

    db.expire_all()
    account = database.db_session.query(EWeLinkAccount).first()
    assert account.last_error == "сеть недоступна"


# ---------------------------------------------------------------------------
# Свёртка старых показаний в почасовые (compact_old_readings)
# ---------------------------------------------------------------------------

def test_compact_old_readings_folds_hour_and_keeps_recent(app, db):
    device = make_phase_device(db)
    now = dt.datetime(2027, 1, 15, 12, 0)
    old_hour = now - dt.timedelta(days=RAW_READINGS_KEEP_DAYS, hours=5)
    old_hour = old_hour.replace(minute=0, second=0, microsecond=0)
    for minute, power, online in [(1, "100", True), (2, "200", True), (3, None, False), (59, "300", True)]:
        db.add(PowerPhaseReading(
            device_id=device.id, ts=old_hour + dt.timedelta(minutes=minute, seconds=4), is_online=online,
            power_w=Decimal(power) if power else None, voltage_v=Decimal("230") if power else None,
            day_kwh=Decimal(minute) if power else None,
        ))
    offline_hour = old_hour + dt.timedelta(hours=1)
    for minute in (5, 6):
        db.add(PowerPhaseReading(device_id=device.id, ts=offline_hour + dt.timedelta(minutes=minute), is_online=False))
    recent = now - dt.timedelta(days=1)
    for minute in (1, 2):
        db.add(PowerPhaseReading(device_id=device.id, ts=recent + dt.timedelta(minutes=minute), power_w=Decimal("5")))
    db.commit()

    assert compact_old_readings(now) == 2
    rows = db.query(PowerPhaseReading).order_by(PowerPhaseReading.ts).all()
    assert len(rows) == 4  # час с данными + офлайн-час + 2 свежие поминутные
    hourly, offline, *fresh = rows
    assert hourly.ts == old_hour and hourly.is_online
    assert hourly.power_w == Decimal("200")  # среднее онлайн-снимков 100/200/300
    assert hourly.voltage_v == Decimal("230") and hourly.day_kwh == Decimal("59")  # кВт·ч — последний снимок часа
    assert offline.ts == offline_hour and not offline.is_online and offline.power_w is None
    assert len(fresh) == 2

    assert compact_old_readings(now) == 0  # свёрнутый час повторно не трогается


def test_compact_old_readings_respects_batch_limit(app, db):
    device = make_phase_device(db)
    now = dt.datetime(2027, 1, 15, 12, 0)
    base = (now - dt.timedelta(days=RAW_READINGS_KEEP_DAYS + 1)).replace(minute=0, second=0, microsecond=0)
    for h in range(3):
        for minute in (1, 2):
            db.add(PowerPhaseReading(device_id=device.id, ts=base + dt.timedelta(hours=h, minutes=minute), power_w=Decimal("1")))
    db.commit()
    assert compact_old_readings(now, max_groups=2) == 2
    assert compact_old_readings(now, max_groups=2) == 1


# ---------------------------------------------------------------------------
# Индикатор потребления: ручной порог (load_threshold)
# ---------------------------------------------------------------------------

def test_load_threshold_only_manual_no_statistics(app, db):
    """Порог не вычисляется по истории: зимой тэн 1 кВт сутками — это
    потребление, даже если вся история фазы на этом уровне."""
    device = make_phase_device(db)
    now = dt.datetime(2026, 12, 15, 12, 0)
    ts = now - dt.timedelta(days=5)
    while ts <= now:
        db.add(PowerPhaseReading(device_id=device.id, ts=ts, power_w=Decimal("1100"), is_online=True))
        ts += dt.timedelta(minutes=5)
    db.flush()
    assert load_threshold(device)["threshold"] is None  # порог не задан — индикатора нет

    device.load_threshold_w = Decimal("120")
    info = load_threshold(device)
    assert info["threshold"] == Decimal("120") and info["lights_band"] is None
    assert is_load(Decimal("1100"), info)
    assert not is_load(Decimal("110"), info)


def test_lights_level_is_not_load_at_any_time(app, db):
    """Фонари 200 Вт при пороге 120: уровень ~320 Вт — не потребление
    (когда бы ни включились), меньше или больше — потребление."""
    device = make_phase_device(db, lights_w=Decimal("200"), load_threshold_w=Decimal("120"))
    info = load_threshold(device)
    assert info["lights_band"] == (Decimal("288.00"), Decimal("352.00"))  # ±10 % от 320
    assert not is_load(Decimal("310"), info)
    assert is_load(Decimal("220"), info)  # нагрузка меньше фонарей — видна
    assert is_load(Decimal("800"), info)  # фонари + нагрузка — видна

    device.lights_w = None
    assert is_load(Decimal("310"), load_threshold(device))


def test_view_load_indicator_green_above_threshold_grey_below(app, db, client):
    now = dt.datetime.utcnow()
    device_a = make_phase_device(db, label="Фаза A", ewelink_device_id="dev-a", sort_order=0, load_threshold_w=Decimal("50"))
    device_b = make_phase_device(db, label="Фаза B", ewelink_device_id="dev-b", sort_order=1, load_threshold_w=Decimal("50"))
    make_phase_device(db, label="Фаза C", ewelink_device_id="dev-c", sort_order=2)  # без порога — без кружка
    db.add(PowerPhaseReading(device_id=device_a.id, ts=now, power_w=Decimal("40"), is_online=True))
    db.add(PowerPhaseReading(device_id=device_b.id, ts=now, power_w=Decimal("1500"), is_online=True))
    make_user(db, "member_load", "pass12345", role=RoleEnum.MEMBER)
    db.commit()
    login(client, "member_load", "pass12345")

    body = client.get("/electricity/").get_data(as_text=True)
    assert body.count("bi-circle-fill") == 2
    assert body.count("text-secondary\"\n               title=\"Потребления нет") == 1
    assert body.count("text-success\"\n               title=\"Есть потребление") == 1


def test_save_devices_stores_load_threshold_settings(app, db, client):
    make_user(db, "chair_load", "pass12345", role=RoleEnum.CHAIRMAN, is_admin=True)
    db.commit()
    login(client, "chair_load", "pass12345")
    client.post("/electricity/devices", data={
        "device_id_a": "dev-a", "load_threshold_a": "",
        "device_id_b": "dev-b", "load_threshold_b": "450", "lights_b": "198",
        "device_id_c": "dev-c", "load_threshold_c": "-5",
    })
    db.expire_all()
    a, b, c = database.db_session.query(PowerPhaseDevice).order_by(PowerPhaseDevice.sort_order).all()
    assert a.load_threshold_w is None and a.lights_w is None
    assert b.load_threshold_w == Decimal("450") and b.lights_w == Decimal("198")
    assert c.load_threshold_w is None  # отрицательный порог — не задан


def test_lights_on_phase_taken_from_map(app, db):
    """Фонари схемы с фазой и мощностью заменяют ручное «Фонари на фазе»:
    фаза B — устройство с sort_order=1; на фазе A фонарей нет — 0."""
    from app.electricity_monitor import phase_lights_w
    from app.models import GarageMapObject
    device_a = make_phase_device(db, lights_w=Decimal("999"))
    device_b = make_phase_device(db, label="Фаза B", ewelink_device_id="10023349b4", sort_order=1, lights_w=Decimal("50"))
    assert phase_lights_w(device_b) == (Decimal("50"), False)  # схемы нет — ручное поле

    for watts in (50, 50, 50, 8, 8):
        db.add(GarageMapObject(kind="lamp", x=0, y=0, power_w=watts, phase="B"))
    db.add(GarageMapObject(kind="lamp", x=0, y=0, power_w=50))  # без фазы — в фазы не идёт
    db.flush()
    assert phase_lights_w(device_b) == (Decimal("166"), True)
    assert phase_lights_w(device_a) == (Decimal("0"), True)

    device_b.load_threshold_w = Decimal("100")
    assert load_threshold(device_b)["lights_band"] == (Decimal("239.40"), Decimal("292.60"))  # 266 ± 10 %


# --- Расход за месяц для сверки с общим счётчиком (app/power.py) -----------

def _month_snapshots(db, until_day=None):
    """Три фазы: по снимку в начале и в конце ноября 2026 (или до until_day)."""
    from app.electricity_monitor import _month_start_utc
    end = _month_start_utc(2026, 12) - dt.timedelta(minutes=1)
    if until_day:
        end = _month_start_utc(2026, 11) + dt.timedelta(days=until_day)
    for i, kwh in enumerate(("10.50", "20.25", "30.00")):
        device = make_phase_device(db, label=f"Фаза {'ABC'[i]}", ewelink_device_id=f"dev{i}", sort_order=i)
        db.add_all([
            PowerPhaseReading(device_id=device.id, ts=_month_start_utc(2026, 11), month_kwh=Decimal("0"), is_online=True),
            PowerPhaseReading(device_id=device.id, ts=end, month_kwh=Decimal(kwh), is_online=True),
            PowerPhaseReading(device_id=device.id, ts=_month_start_utc(2026, 12) + dt.timedelta(minutes=1),
                              month_kwh=Decimal("0.01"), is_online=True),
        ])
    db.commit()


def test_month_consumption_sums_last_snapshots(app, db):
    from app.electricity_monitor import month_consumption
    _month_snapshots(db)
    assert month_consumption(2026, 11) == {"kwh": Decimal("60.75"), "until": None}
    assert month_consumption(2026, 10) is None


def test_month_consumption_marks_incomplete_month(app, db):
    from app.electricity_monitor import month_consumption
    _month_snapshots(db, until_day=20)
    result = month_consumption(2026, 11)
    assert result["kwh"] == Decimal("60.75") and result["until"].date() == dt.date(2026, 11, 21)


def test_view_shows_previous_month_consumption(app, db, client):
    from app.electricity_monitor import _month_start_utc
    today = dt.date.today()
    this_month = _month_start_utc(today.year, today.month)
    for i, kwh in enumerate(("10.50", "20.25", "30.00")):
        device = make_phase_device(db, label=f"Фаза {'ABC'[i]}", ewelink_device_id=f"dev{i}", sort_order=i)
        db.add(PowerPhaseReading(device_id=device.id, ts=this_month - dt.timedelta(minutes=1),
                                 month_kwh=Decimal(kwh), is_online=True))
        db.add(PowerPhaseReading(device_id=device.id, ts=dt.datetime.utcnow(),
                                 month_kwh=Decimal("1"), is_online=True))
    from app.models import ElectricityTariff, ElectricityTariffKind
    last_month = (today.replace(day=1) - dt.timedelta(days=1)).replace(day=1)
    # Новый тариф с этого месяца на прошлый не влияет.
    db.add_all([ElectricityTariff(kind=ElectricityTariffKind.SUPPLIER, rate=Decimal(rate), effective_date=date)
                for rate, date in (("4", last_month), ("9", today.replace(day=1)))])
    make_user(db, "board_prev", "pw12345678", role=RoleEnum.BOARD)
    make_user(db, "member_prev", "pw12345678", role=RoleEnum.MEMBER)
    db.commit()

    def card():
        page = client.get("/electricity/").get_data(as_text=True)
        # Плитка целиком: стоимость — в подсказке на самой карточке, до заголовка.
        return page.split("Расход за месяц</div>")[1].split("История</h5>")[0]

    login(client, "member_prev", "pw12345678")
    assert "60,75" in card() and "Данные неполные" not in card() and "₽" not in card()
    client.get("/logout")
    login(client, "board_prev", "pw12345678")
    assert "60,75" in card() and "243,00 ₽" in card()  # 60,75 × 4


def test_power_page_shows_monitor_consumption(app, db, client):
    from app.models import ElectricityTariff, ElectricityTariffKind, MasterMeterReading
    tariff = ElectricityTariff(kind=ElectricityTariffKind.SUPPLIER, rate=Decimal("5"), effective_date=dt.date(2025, 1, 1))
    db.add(tariff)
    db.flush()
    db.add_all([MasterMeterReading(year=2026, month=m, reading_date=dt.date(2026, m, 1), reading=Decimal(r),
                                   tariff_id=tariff.id) for m, r in ((10, "100"), (11, "160"))])
    make_user(db, "board_mon", "pw12345678", role=RoleEnum.BOARD)
    db.commit()
    login(client, "board_mon", "pw12345678")
    assert "По Sonoff" not in client.get("/power/").get_data(as_text=True).split("<tbody>")[0]
    _month_snapshots(db)
    page = client.get("/power/").get_data(as_text=True)
    assert "60,75" in page and "+1,2 %" in page  # счётчик 60, датчики 60,75
    assert 'effective_date: "2025-01-01"' in page  # тариф для справочной суммы в форме
