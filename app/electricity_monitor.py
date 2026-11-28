"""
Страница мониторинга текущей мощности/напряжения/тока по 3 фазам вводного
щита с устройств Sonoff POWCT (облако eWeLink) — см. app/ewelink/ (клиент),
app/models.py (EWeLinkAccount/PowerPhaseDevice/PowerPhaseReading),
scripts/poll_ewelink.py (фоновый опрос раз в минуту по cron, как и
scripts/update_key_rate.py для ставки ЦБ РФ).

Это отдельная подсистема от app/power.py (помесячный биллинг по общему
счётчику) — здесь только снимки для мониторинга, без начислений.

Права: просмотр — любой вошедший член кооператива (по прямой просьбе —
данные о текущем энергопотреблении не чувствительны); настройки
подключения к eWeLink и привязка устройств к фазам — только председатель
(CHAIRMAN), по аналогии с настройками API банка в app/bank_sync.py.
Шаблон (electricity/monitor.html) уже гейтит все админ-элементы через
is_chairman(), а не is_board() — открытие view()/history_data() всем
не расширяет доступ ни к чему настроечному.

Авторизация в eWeLink — официальный OAuth2 Open API (authorization code
flow, приложение зарегистрировано на dev.ewelink.cc), см. app/ewelink/client.py.
Председатель проходит три шага: 1) сохраняет App ID/App Secret приложения
(save_settings), 2) жмёт «Войти через eWeLink» (start_oauth) — браузер
уходит на страницу авторизации eWeLink и возвращается на oauth_callback с
кодом, 3) выбирает дом (family) — без family_id список устройств не
получить (save_family).
"""
import datetime as dt
import secrets
from decimal import Decimal

from flask import Blueprint, render_template, request, redirect, url_for, flash, session, jsonify
from sqlalchemy import func, or_

from . import database
from . import progress as progress_ui
from .accounting import map_lamps_by_phase
from .i18n import translate as _
from .auth import login_required, roles_required, grant_required
from .models import RoleEnum, EWeLinkAccount, PowerPhaseDevice, PowerPhaseReading
from .bank_api import crypto
from .ewelink import EWeLinkClient, EWeLinkTokens, EWeLinkApiError, EWeLinkAuthError

bp = Blueprint("electricity_monitor", __name__, url_prefix="/electricity")

HISTORY_FETCH_HOURS = 24 * 30  # период по умолчанию для ЗАГРУЗКИ данных при первом открытии страницы (без ?since=&until=, см. history_data()) — грузим сразу за 30 дней, чтобы прокрутка/масштаб графика назад не требовали лишнего похода на сервер
HISTORY_VIEW_HOURS = 24 * 3  # период НАЧАЛЬНОГО масштаба графика (см. monitor.html) — узкое окно поверх уже загруженных HISTORY_FETCH_HOURS, чтобы сразу открывался читаемый недавний график, а не размазанный на весь месяц; раздвинуть/промотать до полных 30 дней можно прямо в браузере без перезагрузки
MAX_CHART_POINTS = 8640  # точек на устройство в ответе history_data() — при опросе раз в 5 минут за HISTORY_FETCH_HOURS (30 дней) сырых точек ~8640, т.е. порог практически не прореживает дефолтный запрос (иначе даже начальный узкий масштаб HISTORY_VIEW_HOURS получил бы точку раз в ~29 минут вместо раз в ~5); прореживание реально включается только при вручную расширенном периоде за пределами 30 дней — без ограничения совсем график на таком периоде будет тормозить
OAUTH_STATE_SESSION_KEY = "ewelink_oauth_state"
RAW_READINGS_KEEP_DAYS = 90  # поминутные показания храним 3 месяца, дальше — почасовые (см. compact_old_readings)
STALE_AFTER = dt.timedelta(minutes=10)  # поллер пишет отметку каждую минуту; дольше нет ни одной — опрос не проходит (токен, сеть), и «онлайн» в карточке уже ничего не значит
COMPACT_BATCH_GROUPS = 200  # (~2 с на пачку) устройство-часов за один прогон поллера — первый запуск разбирает накопившееся порциями

# Индикатор «на фазе есть потребление» (кружок у бейджей карточки, см.
# load_threshold): мощность выше фона — счётчики, потери в проводах и
# изоляции, плюс уличные фонари, если они на этой фазе.
#
# Фон — самый низкий устойчивый уровень фазы, без привязки ко времени
# суток: регулярная нагрузка (зарядка электромобиля каждую ночь, свет в
# гараже по вечерам) — это потребление, в фон она попадать не должна.
# Считается по суточному профилю: сутки делятся на слоты по
# LOAD_SLOT_MINUTES, в каждом слоте за каждый из LOAD_PROFILE_DAYS последних
# дней берётся минимум мощности (то, что потреблялось весь слот без
# перерыва), по дням — медиана; фон — минимум профиля. Новые счётчики,
# снятая на ремонт половина ряда — подстраивается за ~половину окна.
#
# Фонари (lights_w у фазы — их мощность, задаёт председатель) по мощности
# не отличить от света в гараже (~130–260 Вт), поэтому их узнаём по времени
# — тоже из профиля, без расписания: горят там, где профиль выше фона на
# половину их мощности (сезонный сдвиг заката профиль отслеживает сам).
# В ±LOAD_SLOT_TOLERANCE от таких слотов фонари — часть фона (фотореле
# каждый день срабатывает чуть в другое время); в ±LIGHTS_EARLY_SLOTS
# (пасмурно, метель — включились на час-два раньше обычного, утром
# выключились позже) фоном считается только уровень «фон + фонари ± запас».
LOAD_PROFILE_DAYS = 5
LOAD_SLOT_MINUTES = 10
LOAD_SLOT_TOLERANCE = 3  # слотов в каждую сторону — ±30 минут
LOAD_MIN_DAYS = 2  # меньше дней с данными в слоте — фон по нему не считаем
LOAD_MARGIN_MIN_W = Decimal("15")  # запас над фоном на шум измерения: не меньше 15 Вт…
LOAD_MARGIN_RATIO = Decimal("0.10")  # …и не меньше 10 % фона
LIGHTS_EARLY_SLOTS = 12  # ±2 часа от обычного горения фонарей


def _parse_iso_utc(value: str | None) -> dt.datetime | None:
    """Разбирает ISO-таймстамп от JS (Date#toISOString(), всегда UTC с суффиксом
    "Z") в наивный UTC datetime — тот же формат, что хранится в PowerPhaseReading.ts
    (см. models.py). None при отсутствии/некорректном значении — вызывающий код
    сам решает, что подставить по умолчанию."""
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(dt.timezone.utc).replace(tzinfo=None)
    return parsed


def _downsample(rows: list, max_points: int) -> list:
    """Прореживает ряд точек до max_points элементов равномерным шагом по
    индексу (не усреднением) — для визуального графика мониторинга этого
    достаточно, а усреднение по интервалам добавило бы отдельную логику
    ради вспомогательного эндпоинта, который не участвует в биллинге."""
    if len(rows) <= max_points:
        return rows
    step = len(rows) / max_points
    return [rows[int(i * step)] for i in range(max_points)]


def reading_from_snapshot(device_id: int, snapshot, ts: dt.datetime) -> PowerPhaseReading:
    """Запись для поллера (scripts/poll_ewelink.py). Пока устройство офлайн,
    облако eWeLink продолжает отдавать его последние известные params — сутками
    одни и те же числа (так было 2026-10-08, когда в гаражах пропала связь).
    Такие «показания» не сохраняем: пишем только отметку офлайн без значений —
    на графике получается разрыв, а не ложная ровная линия, и view() видит,
    с какого момента нет связи."""
    if not snapshot.is_online:
        return PowerPhaseReading(device_id=device_id, ts=ts, is_online=False)
    return PowerPhaseReading(
        device_id=device_id,
        ts=ts,
        power_w=snapshot.power_w,
        voltage_v=snapshot.voltage_v,
        current_a=snapshot.current_a,
        day_kwh=snapshot.day_kwh,
        month_kwh=snapshot.month_kwh,
        is_online=True,
        sled_online=snapshot.sled_online,
        switch_on=snapshot.switch_on,
    )


def _avg(values: list) -> Decimal | None:
    values = [v for v in values if v is not None]
    if not values:
        return None
    return (sum(Decimal(v) for v in values) / len(values)).quantize(Decimal("0.001"))


def compact_old_readings(now: dt.datetime, max_groups: int = COMPACT_BATCH_GROUPS) -> int:
    """Сворачивает поминутные показания старше RAW_READINGS_KEEP_DAYS в одну
    запись на устройство-час (ts — начало часа): мощность/напряжение/ток —
    средние по онлайн-снимкам, day/month_kwh и реле/LED — последний онлайн-
    снимок часа; весь час офлайн — офлайн-отметка без значений (как пишет
    reading_from_snapshot). Таблица та же — график истории и прочие запросы
    работают без изменений, только точки за давние периоды реже.

    Вызывается поллером на каждом прогоне (scripts/poll_ewelink.py): за раз —
    не больше max_groups устройство-часов, так что накопившийся хвост (первый
    запуск) разбирается порциями. Уже свёрнутый час — одна запись, повторно
    не трогается. Возвращает число свёрнутых устройство-часов."""
    cutoff = now - dt.timedelta(days=RAW_READINGS_KEEP_DAYS)
    hour = func.strftime("%Y-%m-%d %H:00:00", PowerPhaseReading.ts)
    groups = (
        database.db_session.query(PowerPhaseReading.device_id, hour)
        .filter(PowerPhaseReading.ts < cutoff)
        .group_by(PowerPhaseReading.device_id, hour)
        .having(func.count() > 1)
        .limit(max_groups)
        .all()
    )
    for device_id, hour_str in groups:
        start = dt.datetime.strptime(hour_str, "%Y-%m-%d %H:%M:%S")
        rows = (
            database.db_session.query(PowerPhaseReading)
            .filter(
                PowerPhaseReading.device_id == device_id,
                PowerPhaseReading.ts >= start,
                PowerPhaseReading.ts < start + dt.timedelta(hours=1),
            )
            .order_by(PowerPhaseReading.ts)
            .all()
        )
        online = [r for r in rows if r.is_online]
        if online:
            last = online[-1]
            summary = PowerPhaseReading(
                device_id=device_id, ts=start, is_online=True,
                power_w=_avg([r.power_w for r in online]),
                voltage_v=_avg([r.voltage_v for r in online]),
                current_a=_avg([r.current_a for r in online]),
                day_kwh=last.day_kwh, month_kwh=last.month_kwh,
                sled_online=last.sled_online, switch_on=last.switch_on,
            )
        else:
            summary = PowerPhaseReading(device_id=device_id, ts=start, is_online=False)
        for r in rows:
            database.db_session.delete(r)
        database.db_session.add(summary)
    database.db_session.commit()
    return len(groups)


def _slot_of(ts: dt.datetime) -> int:
    return (ts.hour * 60 + ts.minute) // LOAD_SLOT_MINUTES


def load_profile(device_id: int, now: dt.datetime) -> dict[int, Decimal]:
    """Суточный профиль фона устройства: {номер слота: фон, Вт} — см.
    комментарий у LOAD_PROFILE_DAYS. Слоты, где данных меньше чем за
    LOAD_MIN_DAYS дней, в профиль не входят."""
    # «YYYY-MM-DD HH:M» — день + час + десятки минут, т.е. ключ 10-минутного слота дня.
    bucket = func.substr(func.strftime("%Y-%m-%d %H:%M", PowerPhaseReading.ts), 1, 15)
    rows = (
        database.db_session.query(bucket, func.min(PowerPhaseReading.power_w))
        .filter(
            PowerPhaseReading.device_id == device_id,
            PowerPhaseReading.ts >= now - dt.timedelta(days=LOAD_PROFILE_DAYS),
            PowerPhaseReading.ts <= now,
            PowerPhaseReading.is_online.is_(True),
            # 0 Вт — фаза обесточена (авария, работы на вводе), не фон.
            PowerPhaseReading.power_w > 0,
        )
        .group_by(bucket)
        .all()
    )
    floors: dict[int, list[Decimal]] = {}
    for key, floor in rows:
        hour, tens = int(key[11:13]), int(key[14])
        slot = (hour * 60 + tens * 10) // LOAD_SLOT_MINUTES
        floors.setdefault(slot, []).append(Decimal(str(floor)))
    profile = {}
    for slot, values in floors.items():
        if len(values) < LOAD_MIN_DAYS:
            continue
        values.sort()
        n = len(values)
        median = values[n // 2] if n % 2 else (values[n // 2 - 1] + values[n // 2]) / 2
        profile[slot] = median.quantize(Decimal("0.01"))
    return profile


def _near(slots: set[int], ts: dt.datetime, tolerance: int) -> bool:
    """Есть ли среди slots слот в ±tolerance от времени суток ts (через полночь — по кругу)."""
    slots_per_day = 24 * 60 // LOAD_SLOT_MINUTES
    center = _slot_of(ts)
    return any((center + d) % slots_per_day in slots for d in range(-tolerance, tolerance + 1))


def auto_threshold(baseline: Decimal) -> Decimal:
    return baseline + max(LOAD_MARGIN_MIN_W, (baseline * LOAD_MARGIN_RATIO).quantize(Decimal("0.01")))


PHASE_LETTERS = ("A", "B", "C")  # sort_order устройства → фаза (см. save_devices)


def phase_lights_w(device: PowerPhaseDevice) -> tuple[Decimal, bool]:
    """Мощность фонарей на фазе устройства, Вт, и взята ли она со схемы
    территории. Если у фонарей схемы указаны фаза и мощность — сумма по
    схеме (accounting.map_lamps_by_phase), иначе ручное поле lights_w."""
    by_phase = map_lamps_by_phase()
    if by_phase is not None and 0 <= device.sort_order < len(PHASE_LETTERS):
        return by_phase[PHASE_LETTERS[device.sort_order]], True
    return Decimal(device.lights_w or 0), False


def load_threshold(device: PowerPhaseDevice, now: dt.datetime) -> dict:
    """Порог «есть потребление» для фазы на момент now — см. комментарий у
    LOAD_PROFILE_DAYS: {"threshold": Вт | None, "baseline": фон сейчас
    (с фонарями, если горят) | None, "lights_on": bool, "step_band": (от, до)
    | None — уровень «фонари включились не в обычное время», "fixed": bool,
    "profile_min"/"profile_max": разброс профиля за сутки (подсказка
    председателю в окне «Устройства»)}. Фиксированный порог
    (device.load_threshold_w) заменяет авто целиком; поправка
    (load_threshold_offset_w) прибавляется к авто-порогу."""
    profile = load_profile(device.id, now)
    info = {
        "baseline": None,
        "lights_on": False,
        "step_band": None,
        "profile_min": min(profile.values()) if profile else None,
        "profile_max": max(profile.values()) if profile else None,
        "fixed": device.load_threshold_w is not None,
        "threshold": None,
    }
    if device.load_threshold_w is not None:
        info["threshold"] = Decimal(device.load_threshold_w)
        return info
    if not profile:
        return info

    floor = info["profile_min"]
    lights = phase_lights_w(device)[0]
    baseline = floor
    if lights > 0:
        lit_slots = {slot for slot, value in profile.items() if value >= floor + lights / 2}
        if _near(lit_slots, now, LOAD_SLOT_TOLERANCE):
            info["lights_on"] = True
            baseline = floor + lights
        elif _near(lit_slots, now, LIGHTS_EARLY_SLOTS):
            center = floor + lights
            margin = auto_threshold(center) - center
            info["step_band"] = (center - margin, center + margin)
    info["baseline"] = baseline
    info["threshold"] = auto_threshold(baseline) + Decimal(device.load_threshold_offset_w or 0)
    return info


def is_load(power_w: Decimal, info: dict) -> bool:
    """Есть ли потребление сверх фона — см. load_threshold()."""
    if power_w <= info["threshold"]:
        return False
    band = info.get("step_band")
    return not (band and band[0] <= power_w <= band[1])


def _get_or_create_account() -> EWeLinkAccount:
    account = database.db_session.query(EWeLinkAccount).first()
    if account is None:
        account = EWeLinkAccount()
        database.db_session.add(account)
        database.db_session.flush()
    return account


def build_client(account: EWeLinkAccount) -> EWeLinkClient | None:
    """None, если подключение ещё не настроено (нет app_id/секрета) —
    вызывающий код (view() ниже, scripts/poll_ewelink.py) должен показать
    понятное сообщение вместо ошибки, как и bank_api.get_client(). Клиент
    без токенов (до прохождения authorize_url/exchange_code) валиден —
    им можно построить только authorize_url()."""
    if not (account.app_id and account.app_secret_encrypted):
        return None

    app_secret = crypto.decrypt(account.app_secret_encrypted)
    if not app_secret:
        # decrypt() вернул None — расшифровать не удалось (например,
        # SECRET_KEY/BANK_API_ENCRYPTION_KEY с тех пор сменился). Без секрета
        # клиент неработоспособен (authorize_url/_sign используют его сразу,
        # без токена) — тот же случай, что и «не настроено».
        return None

    tokens = None
    if account.access_token_encrypted and account.refresh_token_encrypted:
        access_token = crypto.decrypt(account.access_token_encrypted)
        refresh_token = crypto.decrypt(account.refresh_token_encrypted)
        # decrypt() возвращает None, если расшифровать не удалось (например,
        # SECRET_KEY/BANK_API_ENCRYPTION_KEY отличается между веб-процессом и
        # cron-скриптом poll_ewelink.py) — в этом случае считаем, что токенов
        # нет, а не строим EWeLinkTokens с access_token=None: иначе клиент
        # молча отправит в eWeLink заголовок "Bearer None" вместо понятной
        # ошибки "нужна повторная авторизация".
        if access_token and refresh_token:
            tokens = EWeLinkTokens(
                access_token=access_token,
                refresh_token=refresh_token,
                region=account.region or "eu",
                obtained_at=account.token_obtained_at.timestamp() if account.token_obtained_at else 0.0,
            )

    return EWeLinkClient(
        app_id=account.app_id,
        app_secret=app_secret,
        tokens=tokens,
        region=account.region or "eu",
    )


def persist_tokens(account: EWeLinkAccount, client: EWeLinkClient) -> None:
    """Сохраняет токены клиента в account (без commit — вызывающий код коммитит сам).
    Вызывать сразу после exchange_code()/refresh(), даже если следующий запрос упадёт —
    тот же принцип, что и для Sberbank (см. app/bank_sync.py:_persist_rotated_refresh_token).
    Без подчёркивания (в отличие от bank_sync.py) — эту функцию, в отличие от
    того аналога, использует не только сам модуль, но и внешний скрипт
    scripts/poll_ewelink.py, которому нужна публичная точка входа."""
    if not client.tokens:
        return
    account.access_token_encrypted = crypto.encrypt(client.tokens.access_token)
    account.refresh_token_encrypted = crypto.encrypt(client.tokens.refresh_token)
    account.region = client.tokens.region
    account.token_obtained_at = dt.datetime.utcnow()


def _callback_redirect_uri() -> str:
    return url_for("electricity_monitor.oauth_callback", _external=True)


@bp.route("/")
@login_required
def view():
    account = _get_or_create_account()
    devices = (
        database.db_session.query(PowerPhaseDevice)
        .order_by(PowerPhaseDevice.sort_order, PowerPhaseDevice.id)
        .all()
    )

    # latest_by_device — последние РЕАЛЬНЫЕ показания (онлайн); offline_since_by_device —
    # с какого момента устройство офлайн, если последняя отметка поллера — офлайн
    # (тогда показания в карточке устаревшие, см. reading_from_snapshot).
    # stale_since_by_device — последняя отметка поллера старше STALE_AFTER:
    # что с устройством сейчас, неизвестно (не «офлайн» — это сообщает само
    # облако). Показания — как последние известные, в итоги не входят.
    latest_by_device = {}
    offline_since_by_device = {}
    stale_since_by_device = {}
    stale_before = dt.datetime.utcnow() - STALE_AFTER
    for device in devices:
        readings = database.db_session.query(PowerPhaseReading).filter_by(device_id=device.id)
        latest = readings.order_by(PowerPhaseReading.ts.desc()).first()
        if latest is not None and latest.ts < stale_before:
            stale_since_by_device[device.id] = latest.ts
            latest_by_device[device.id] = (
                latest if latest.is_online
                else readings.filter_by(is_online=True).order_by(PowerPhaseReading.ts.desc()).first()
            )
            continue
        if latest is None or latest.is_online:
            latest_by_device[device.id] = latest
            continue
        last_online = readings.filter_by(is_online=True).order_by(PowerPhaseReading.ts.desc()).first()
        latest_by_device[device.id] = last_online
        offline_since_by_device[device.id] = (
            readings.filter(PowerPhaseReading.ts > last_online.ts) if last_online else readings
        ).with_entities(func.min(PowerPhaseReading.ts)).scalar()

    # Итоги — только по фазам на связи: устаревшие показания офлайн-фазы в сумме
    # выглядели бы как текущие.
    # Индикатор потребления — только для фаз на связи со свежими показаниями.
    now = dt.datetime.utcnow()
    load_by_device = {}
    for device in devices:
        info = load_threshold(device, now)
        reading = latest_by_device.get(device.id)
        fresh = device.id not in offline_since_by_device and device.id not in stale_since_by_device
        info["active"] = (
            is_load(reading.power_w, info)
            if fresh and reading and reading.power_w is not None and info["threshold"] is not None
            else None
        )
        load_by_device[device.id] = info

    online_readings = [
        r for device_id, r in latest_by_device.items()
        if r and device_id not in offline_since_by_device and device_id not in stale_since_by_device
    ]
    power_values = [r.power_w for r in online_readings if r.power_w is not None]
    total_power = sum(power_values) if power_values else None

    day_kwh_values = [r.day_kwh for r in online_readings if r.day_kwh is not None]
    month_kwh_values = [r.month_kwh for r in online_readings if r.month_kwh is not None]
    total_day_kwh = sum(day_kwh_values) if day_kwh_values else None
    total_month_kwh = sum(month_kwh_values) if month_kwh_values else None

    # Дом (family) ещё не выбран, но токен уже есть — предложить выбор
    # прямо на странице, не отдельным шагом мастера. Живой запрос только в
    # этом переходном состоянии (между авторизацией и выбором family_id),
    # не на каждый обычный визит на страницу.
    families = []
    families_error = None
    if account.access_token_encrypted and not account.family_id:
        client = build_client(account)
        if client is not None:
            try:
                families = client.list_families()
            except EWeLinkAuthError:
                try:
                    client.refresh()
                    persist_tokens(account, client)
                    database.db_session.commit()
                    families = client.list_families()
                except EWeLinkApiError as exc:
                    families_error = str(exc)
            except EWeLinkApiError as exc:
                families_error = str(exc)

    devices_json = [{"id": d.id, "label": d.label} for d in devices]

    # Границы для датапикеров «с/по» на графике истории (см. monitor.html) —
    # самая ранняя и самая поздняя запись по всем устройствам сразу, не по
    # каждому отдельно: один общий диапазон на весь график проще для
    # пользователя, чем разные пределы на разных фазах.
    history_min, history_max = database.db_session.query(
        func.min(PowerPhaseReading.ts), func.max(PowerPhaseReading.ts)
    ).one()

    return render_template(
        "electricity/monitor.html",
        account=account,
        devices=devices,
        devices_json=devices_json,
        latest_by_device=latest_by_device,
        offline_since_by_device=offline_since_by_device,
        stale_since_by_device=stale_since_by_device,
        load_by_device=load_by_device,
        map_lights={d.id: phase_lights_w(d)[0] for d in devices} if map_lamps_by_phase() is not None else None,
        total_power=total_power,
        total_day_kwh=total_day_kwh,
        total_month_kwh=total_month_kwh,
        history_fetch_hours_default=HISTORY_FETCH_HOURS,
        history_view_hours_default=HISTORY_VIEW_HOURS,
        history_min=history_min,
        history_max=history_max,
        is_configured=bool(account.app_id and account.family_id),
        is_authorized=bool(account.access_token_encrypted),
        families=families,
        families_error=families_error,
        callback_redirect_uri=_callback_redirect_uri(),
    )


@bp.route("/history-data")
@login_required
def history_data():
    """JSON для графика истории на странице (см. monitor.html): произвольный
    период — параметрами ?since=&until= (ISO UTC, см. _parse_iso_utc), задаётся
    пользователем через два datetime-local в браузере, ограниченные реальными
    границами данных (см. view():history_min/history_max). Без параметров —
    последние HISTORY_FETCH_HOURS часов, тот же диапазон, что при первом
    открытии страницы (там же грузится этот же "полный" запас данных — видимый
    поначалу масштаб графика уже, см. HISTORY_VIEW_HOURS в monitor.html, но
    прокрутка/отдаление назад в пределах этого запаса не требует нового
    запроса). Отдаёт мощность в Вт, как она хранится в БД, — перевод в кВт и
    выбор видимых фаз/масштаб/прокрутка по времени делает JS на клиенте, без
    повторных запросов к серверу (кроме смены диапазона дат)."""
    until = _parse_iso_utc(request.args.get("until")) or dt.datetime.utcnow()
    since = _parse_iso_utc(request.args.get("since")) or (until - dt.timedelta(hours=HISTORY_FETCH_HOURS))
    if since > until:
        since, until = until, since

    devices = (
        database.db_session.query(PowerPhaseDevice)
        .order_by(PowerPhaseDevice.sort_order, PowerPhaseDevice.id)
        .all()
    )

    result = []
    for device in devices:
        rows = (
            database.db_session.query(PowerPhaseReading.ts, PowerPhaseReading.power_w)
            .filter(
                PowerPhaseReading.device_id == device.id,
                PowerPhaseReading.ts >= since,
                PowerPhaseReading.ts <= until,
                # Офлайн-отметки (см. reading_from_snapshot) идут точками с w=null —
                # график опускает на них линию в ноль (см. linePoints в monitor.html),
                # а не тянет её через время без связи.
                or_(PowerPhaseReading.power_w.isnot(None), PowerPhaseReading.is_online.is_(False)),
            )
            .order_by(PowerPhaseReading.ts.asc())
            .all()
        )
        rows = _downsample(rows, MAX_CHART_POINTS)
        result.append({
            "id": device.id,
            "label": device.label,
            # "Z" — ts в БД наивный UTC (см. models.py); суффикс делает JS-Date() на
            # клиенте однозначным (иначе браузер трактует его как локальное время).
            "points": [{"t": ts.isoformat() + "Z", "w": None if w is None else float(w)} for ts, w in rows],
        })

    return jsonify(devices=result)


@bp.route("/settings", methods=["POST"])
@grant_required("equipment")
def save_settings():
    """
    App Secret шифруется перед сохранением. Пустое поле в форме оставляет
    прежнее значение (чтобы не заставлять председателя заново вводить его
    при каждой правке App ID, например) — как и в
    app/bank_sync.py:save_api_settings для client_secret.
    Смена App ID/App Secret сбрасывает сохранённые токены и family_id — со
    старым приложением dev.ewelink.cc они всё равно больше не действительны.
    """
    account = _get_or_create_account()
    f = request.form

    app_id = f.get("app_id", "").strip()
    app_secret = f.get("app_secret", "").strip()

    credentials_changed = (
        app_id != (account.app_id or "")
        or bool(app_secret)
    )

    account.app_id = app_id or None
    if app_secret:
        account.app_secret_encrypted = crypto.encrypt(app_secret)

    if credentials_changed:
        account.access_token_encrypted = None
        account.refresh_token_encrypted = None
        account.token_obtained_at = None
        account.family_id = None
        account.last_error = None

    database.db_session.commit()
    flash(_("Настройки подключения к eWeLink сохранены."), "success")
    return redirect(url_for("electricity_monitor.view"))


@bp.route("/ewelink/authorize")
@grant_required("equipment")
def start_oauth():
    """Перенаправляет председателя на страницу авторизации eWeLink. State —
    случайная строка в сессии, сверяется в oauth_callback — защита от
    CSRF/подмены чужого кода авторизации сторонним сайтом."""
    account = _get_or_create_account()
    client = build_client(account)
    if client is None:
        flash(_("Сначала укажите App ID и App Secret приложения eWeLink."), "warning")
        return redirect(url_for("electricity_monitor.view"))

    state = secrets.token_urlsafe(24)
    session[OAUTH_STATE_SESSION_KEY] = state
    return redirect(client.authorize_url(_callback_redirect_uri(), state))


@bp.route("/ewelink/callback")
@grant_required("equipment")
def oauth_callback():
    """Точка возврата из браузерной авторизации eWeLink — см. предупреждение
    в app/ewelink/client.py о том, что точный формат этой страницы/её
    редиректа не подтверждён живым тестом. Этот URL (полностью, со схемой
    и доменом) нужно прописать как redirect URI в настройках приложения на
    dev.ewelink.cc — он выводится на странице мониторинга."""
    expected_state = session.pop(OAUTH_STATE_SESSION_KEY, None)
    state = request.args.get("state")
    code = request.args.get("code")
    region = request.args.get("region")

    if not code:
        flash(_("eWeLink не вернул код авторизации: {error}", error=request.args.get("error") or "—"), "danger")
        return redirect(url_for("electricity_monitor.view"))
    if not expected_state or state != expected_state:
        flash(_("Не удалось подтвердить запрос авторизации (state не совпадает) — попробуйте ещё раз."), "danger")
        return redirect(url_for("electricity_monitor.view"))

    account = _get_or_create_account()
    client = build_client(account)
    if client is None:
        flash(_("Сначала укажите App ID и App Secret приложения eWeLink."), "warning")
        return redirect(url_for("electricity_monitor.view"))
    if region:
        client.region = region

    try:
        client.exchange_code(code, _callback_redirect_uri())
        persist_tokens(account, client)
        account.family_id = None  # новая авторизация — попросим выбрать дом заново
        account.last_error = None
        database.db_session.commit()
        flash(_("Авторизация в eWeLink прошла успешно. Осталось выбрать дом (family) ниже."), "success")
    except EWeLinkApiError as exc:
        account.last_error = str(exc)
        database.db_session.commit()
        flash(_("Ошибка авторизации в eWeLink: {error}", error=str(exc)), "danger")

    return redirect(url_for("electricity_monitor.view"))


@bp.route("/ewelink/family", methods=["POST"])
@grant_required("equipment")
def save_family():
    account = _get_or_create_account()
    family_id = request.form.get("family_id", "").strip()
    if not family_id:
        flash(_("Выберите дом (family) из списка."), "warning")
        return redirect(url_for("electricity_monitor.view"))
    account.family_id = family_id
    database.db_session.commit()
    flash(_("Дом выбран. Теперь привяжите устройства к фазам ниже."), "success")
    return redirect(url_for("electricity_monitor.view"))


@bp.route("/ewelink/unbind", methods=["POST"])
@grant_required("equipment")
def unbind():
    """Полный сброс подключения — отвязывает приложение от аккаунта eWeLink
    (DELETE /v2/user/oauth/token) и очищает токены/family_id локально.
    App ID/App Secret не трогает — обычно их менять не нужно, если
    председатель просто хочет переавторизоваться на том же приложении."""
    account = _get_or_create_account()
    client = build_client(account)
    if client is not None and client.tokens is not None:
        try:
            client.unbind()
        except EWeLinkApiError as exc:
            flash(_("Не удалось отвязать приложение на стороне eWeLink: {error}", error=str(exc)), "warning")

    account.access_token_encrypted = None
    account.refresh_token_encrypted = None
    account.token_obtained_at = None
    account.family_id = None
    account.last_error = None
    database.db_session.commit()
    flash(_("Подключение к eWeLink сброшено."), "success")
    return redirect(url_for("electricity_monitor.view"))


def _parse_watts(value: str | None, allow_negative: bool) -> Decimal | None:
    """Поле «Вт» из формы: пусто/мусор — None (порог авто / без поправки)."""
    value = (value or "").strip().replace(",", ".").replace(" ", "")
    if not value:
        return None
    try:
        watts = Decimal(value).quantize(Decimal("0.01"))
    except ArithmeticError:
        return None
    if not watts.is_finite() or (watts < 0 and not allow_negative):
        return None
    return watts


@bp.route("/devices", methods=["POST"])
@grant_required("equipment")
def save_devices():
    """
    Сохраняет привязку ровно 3 устройств к фазам A/B/C одной формой (проще
    для председателя, чем добавлять/редактировать по одному) — если
    устройство с таким id фазы уже есть, обновляет его deviceid/label,
    иначе создаёт. Пустой deviceid у фазы просто пропускается (например,
    третье устройство ещё не куплено/не подключено).
    """
    f = request.form
    labels = {"a": _("Фаза A"), "b": _("Фаза B"), "c": _("Фаза C")}
    for i, phase in enumerate(("a", "b", "c")):
        device_id = f.get(f"device_id_{phase}", "").strip()
        if not device_id:
            continue
        existing = (
            database.db_session.query(PowerPhaseDevice)
            .filter_by(sort_order=i)
            .first()
        )
        if existing is None:
            existing = PowerPhaseDevice(sort_order=i, label=labels[phase])
            database.db_session.add(existing)
        existing.label = f.get(f"label_{phase}", "").strip() or labels[phase]
        existing.ewelink_device_id = device_id
        existing.is_active = True
        existing.load_threshold_w = _parse_watts(f.get(f"load_threshold_{phase}"), allow_negative=False)
        existing.load_threshold_offset_w = _parse_watts(f.get(f"load_offset_{phase}"), allow_negative=True)
        if f"lights_{phase}" in f:  # поле выключено, когда фонари берутся со схемы, — не затирать ручное
            existing.lights_w = _parse_watts(f.get(f"lights_{phase}"), allow_negative=False)

    database.db_session.commit()
    flash(_("Устройства сохранены."), "success")
    return redirect(url_for("electricity_monitor.view"))


@bp.route("/test-connection", methods=["POST"])
@grant_required("equipment")
def test_connection():
    """Ручная проверка подключения прямо со страницы — обновляет токен, если
    нужно, и один раз запрашивает список устройств выбранного дома, не
    дожидаясь следующего запуска cron-поллера."""
    account = _get_or_create_account()
    client = build_client(account)
    if client is None:
        flash(_("Сначала укажите App ID и App Secret приложения eWeLink."), "warning")
        return redirect(url_for("electricity_monitor.view"))
    if client.tokens is None:
        flash(_("Сначала пройдите авторизацию — кнопка «Войти через eWeLink»."), "warning")
        return redirect(url_for("electricity_monitor.view"))
    if not account.family_id:
        flash(_("Сначала выберите дом (family) ниже."), "warning")
        return redirect(url_for("electricity_monitor.view"))

    back = url_for("electricity_monitor.view")

    def task(progress):
        account = _get_or_create_account()
        client = build_client(account)
        try:
            devices = None
            with progress.step(_("Список устройств дома")) as step:
                try:
                    devices = client.list_devices(account.family_id)
                    step.ok(_("устройств: {n}", n=len(devices)))
                except EWeLinkAuthError:
                    step.warn(_("токен доступа истёк — обновляю"))
            if devices is None:
                with progress.step(_("Обновление токена eWeLink")):
                    client.refresh()
                    persist_tokens(account, client)
                with progress.step(_("Список устройств дома (повторно)")) as step:
                    devices = client.list_devices(account.family_id)
                    step.ok(_("устройств: {n}", n=len(devices)))
            persist_tokens(account, client)
            account.last_error = None
            account.last_poll_at = dt.datetime.utcnow()
            result = progress_ui.Result(True, _("Подключение к eWeLink работает."), back)
        except EWeLinkApiError as exc:
            account.last_error = str(exc)
            result = progress_ui.Result(False, _("Ошибка подключения к eWeLink: {error}", error=str(exc)), back)
        database.db_session.commit()
        return result

    return progress_ui.respond(task)
