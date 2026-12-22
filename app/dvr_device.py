"""
Сервисные функции камер и регистраторов Xiongmai по DVRIP (app/dvrip.py):
карточка устройства и действия — сеть/DHCP, имя и названия каналов,
надписи на видео, время, часовой пояс и NTP, автоперезагрузка, пароль,
перезагрузка.

Общие для двух мест, откуда устройство открывается:
  - схема территории (app/garage_map_devices.py) — объект схемы с IP;
  - видеонаблюдение (app/surveillance.py) — меню «⋮» регистратора и
    каждой камеры; адрес и доступ камеры берутся из канала регистратора.
Каждое место собирает Device (адрес, доступ, что обновить у себя после
смены адреса/пароля) и URL действий; карточка — templates/devices/_device.html.
"""
import copy
import datetime as dt
import ipaddress
import re
import time
from dataclasses import dataclass, field
from typing import Callable

from flask import jsonify, request

from . import audit, database
from .bank_api import crypto
from .dvrip import DATE_FORMATS, DEFAULT_PORT, REBOOT_DAYS, TIME_FORMATS, DvripClient, DvripError
from .i18n import translate as _
from .models import DvrRecorder, GarageMapObject

ACTIONS = ("network", "time", "reboot", "password", "channel", "camera", "settings")
CHANNEL_WAIT = 12  # с: сколько ждать, пока регистратор подключится к камере с новым паролем
TZ_CHOICES = list(range(-12 * 60, 14 * 60 + 1, 30))
HOSTNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,31}$")
NTP_SERVER_RE = re.compile(r"^[A-Za-z0-9.-]{1,64}$")
TITLE_MAX = 30


@dataclass
class Device:
    ip: str | None              # адрес, по которому сайт ходит к устройству; None — не дотянуться
    username: str = "admin"
    password: str = ""
    port: int = DEFAULT_PORT
    access_source: str | None = None   # откуда взят доступ — подпись в карточке
    unreachable: str | None = None     # почему нет ip — текст в карточке
    audit_label: str = ""              # «Схема: «cam4»» — начало записи аудита
    audit_action: str = "garage_map.device_change"
    entity_type: str | None = None
    entity_id: int | None = None
    on_network: Callable[[str, int], None] | None = None   # статический адрес записан: (ip, prefix)
    on_password: Callable[[str], None] | None = None       # пароль сменён
    is_camera: bool = False            # подключена к регистратору: пароль пишется и в его канал
    recorder: DvrRecorder | None = None   # это регистратор: в карточке — доступ к камерам каналов
    extra: dict = field(default_factory=dict)  # в шаблон как есть

    def client(self) -> DvripClient:
        return DvripClient(self.ip, self.port, self.username, self.password)


def tz_label(minutes: int) -> str:
    sign = "+" if minutes >= 0 else "−"
    h, m = divmod(abs(minutes), 60)
    return f"UTC{sign}{h}" + (f":{m:02d}" if m else "")


def recorder_channels(rec: DvrRecorder, timeout: float = 5) -> list[dict | None]:
    """IP-камеры по каналам регистратора (с 0): {"ip", "username",
    "password", "port"} или None — канал пуст. DvripError — регистратор не
    ответил."""
    with DvripClient(rec.host, DEFAULT_PORT, rec.username or "admin",
                     crypto.decrypt(rec.password_encrypted) or "", timeout=timeout) as dev:
        return _parse_channels(dev.get("NetWork.RemoteDeviceV3"))


def _parse_channels(channels) -> list[dict | None]:
    result = []
    for channel in channels or []:
        decoder = next(iter((channel or {}).get("Decoder") or []), None)
        if decoder and decoder.get("IPAddress"):
            result.append({"index": len(result), "ip": decoder["IPAddress"], "username": decoder.get("UserName") or "admin",
                           "password": decoder.get("PassWord") or "", "port": decoder.get("Port") or DEFAULT_PORT})
        else:
            result.append(None)
    return result


def _recorder_client(rec: DvrRecorder) -> DvripClient:
    return DvripClient(rec.host, DEFAULT_PORT, rec.username or "admin", crypto.decrypt(rec.password_encrypted) or "")


def find_channel(ip: str) -> tuple[DvrRecorder, int] | None:
    """Канал регистратора (с 0), который подключает камеру с этим адресом.
    Регистратор не ответил — DvripError: нельзя сказать, что канала нет."""
    for rec in database.db_session.query(DvrRecorder).order_by(DvrRecorder.id).all():
        for index, cam in enumerate(recorder_channels(rec)):
            if cam and cam["ip"] == ip:
                return rec, index
    return None


def set_channel_access(rec: DvrRecorder, index: int, ip: str, username: str, password: str) -> bool:
    """Логин и пароль камеры — в канал регистратора. Остальные каналы и поля
    пишутся как прочитаны. Записанное перечитывается; True — регистратор
    подключился к камере, False — за CHANNEL_WAIT ещё нет."""
    name = "NetWork.RemoteDeviceV3"
    with _recorder_client(rec) as dev:
        channels = copy.deepcopy(dev.get(name) or [])
        decoder = next(iter((channels[index] if index < len(channels) else {}).get("Decoder") or []), None)
        if not decoder or decoder.get("IPAddress") != ip:
            raise DvripError(_("канал регистратора изменился, откройте карточку заново"))
        decoder["UserName"], decoder["PassWord"] = username, password
        try:
            dev.set(name, channels)
        except DvripError:
            dev.set(f"{name}.[{index}]", channels[index])  # прошивки, где каналы пишутся по одному
        saved = (dev.get(name) or [])[index]["Decoder"][0]
        if (saved.get("UserName"), saved.get("PassWord") or "") != (username, password):
            raise DvripError(_("регистратор не сохранил доступ к камере"))
        deadline = time.monotonic() + CHANNEL_WAIT
        while True:
            time.sleep(min(3, CHANNEL_WAIT))
            try:
                status = (dev.get("NetWork.ChnStatus") or [])[index].get("Status")
            except (DvripError, IndexError):
                return False
            if status == "Connected":
                return True
            if time.monotonic() >= deadline:
                return False


def _channel_message(rec: DvrRecorder, index: int, connected: bool) -> str:
    text = _("Доступ к камере записан в канал {n} регистратора «{name}».", n=index + 1, name=rec.name)
    return text if connected else text + " " + _("Регистратор ещё не подключился к камере — проверьте кадр через несколько минут.")


def _store_password(ip: str, username: str, password: str):
    """Новый пароль — везде, где сайт хранит доступ к этому устройству:
    регистратор видеонаблюдения и объект схемы со своим паролем."""
    for rec in database.db_session.query(DvrRecorder).filter(DvrRecorder.host == ip):
        if (rec.username or "admin") == username:
            rec.password_encrypted = crypto.encrypt(password)
    for obj in database.db_session.query(GarageMapObject).filter(GarageMapObject.device_password_encrypted.isnot(None)):
        if (obj.ip_address or "").split("/")[0] == ip and (obj.device_username or "admin") == username:
            obj.device_password_encrypted = crypto.encrypt(password)


def surveillance_credentials(ip: str) -> tuple[str, str, str] | None:
    """Доступ к устройству из видеонаблюдения: регистратор с этим адресом —
    его логин/пароль; камера — те, с которыми её подключает регистратор.
    (логин, пароль, откуда) или None."""
    recorders = database.db_session.query(DvrRecorder).order_by(DvrRecorder.id).all()
    for rec in recorders:
        if rec.host == ip:
            return rec.username or "admin", crypto.decrypt(rec.password_encrypted) or "", \
                _("из настроек видеонаблюдения («{name}»)", name=rec.name)
    for rec in recorders:
        try:
            channels = recorder_channels(rec)
        except (DvripError, OSError):
            continue
        for number, cam in enumerate(channels, start=1):
            if cam and cam["ip"] == ip:
                return cam["username"], cam["password"], \
                    _("как у канала {n} регистратора «{name}»", n=number, name=rec.name)
    return None


def context(device: Device, urls: dict, dom_id: str) -> dict:
    """Контекст templates/devices/_device.html. urls — действия (ACTIONS)."""
    ctx = {"device": device, "urls": urls, "dom_id": dom_id, "info": None, "net": None, "settings": None, "channels": None,
           "error": None, "clock_drift": None, "tz_choices": TZ_CHOICES, "tz_label": tz_label,
           "date_formats": DATE_FORMATS, "time_formats": TIME_FORMATS, "reboot_days": REBOOT_DAYS, **device.extra}
    if device.ip:
        try:
            with device.client() as dev:
                ctx["info"] = dev.system_info()
                ctx["net"] = dev.network()
                ctx["settings"] = settings = dev.settings()
                if device.recorder is not None:
                    ctx["channels"] = _parse_channels(dev._get_or_none("NetWork.RemoteDeviceV3"))
            if settings["time"] and settings["tz_offset"] is not None:
                expected = dt.datetime.now(dt.UTC).replace(tzinfo=None) + dt.timedelta(minutes=settings["tz_offset"])
                ctx["clock_drift"] = int((settings["time"] - expected).total_seconds())
        except DvripError as exc:
            ctx["error"] = str(exc)
    return ctx


def run(device: Device, action: str):
    """POST-действие карточки (action из ACTIONS): соединение, аудит, JSON."""
    handler = HANDLERS.get(action)
    if handler is None:
        return jsonify(ok=False, error=_("Неизвестный раздел настроек.")), 404
    if not device.ip:
        return jsonify(ok=False, error=device.unreachable or _("Сайт не видит это устройство в сети.")), 400
    try:
        if action in ("channel", "camera"):  # сами входят на камеру и регистратор
            message, summary = handler(device)
        else:
            with device.client() as dev:
                message, summary = handler(device, dev)
    except DvripError as exc:
        return jsonify(ok=False, error=str(exc)), 502
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    if summary:
        audit.record(device.audit_action, f"{device.audit_label} ({device.ip}) — {summary}",
                     entity_type=device.entity_type, entity_id=device.entity_id)
    database.db_session.commit()
    return jsonify(ok=True, message=message)


def _parse_ip(value: str, label: str) -> str:
    try:
        return str(ipaddress.IPv4Address((value or "").strip()))
    except ValueError:
        raise ValueError(_("Неверное значение: {label}.", label=label)) from None


def _int_field(name: str, low: int, high: int, label: str) -> int:
    try:
        value = int(request.form.get(name) or "")
    except ValueError:
        raise ValueError(_("Неверное значение: {label}.", label=label)) from None
    if not low <= value <= high:
        raise ValueError(_("Неверное значение: {label}.", label=label))
    return value


def _network(device: Device, dev: DvripClient):
    dhcp = request.form.get("dhcp") == "1"
    ip = mask = gateway = None
    if not dhcp:
        ip = _parse_ip(request.form.get("ip"), _("IP-адрес"))
        mask = _parse_ip(request.form.get("mask"), _("маска"))
        gateway = _parse_ip(request.form.get("gateway"), _("шлюз"))
        if device.on_network:
            device.on_network(ip, ipaddress.IPv4Network(f"0.0.0.0/{mask}").prefixlen)
    try:
        dev.set_network(dhcp, ip, mask, gateway)
    except DvripError as exc:
        # устройство могло применить настройки и сразу уйти из сети
        raise DvripError(_("Связь прервалась при записи ({error}). Проверьте, в сети ли устройство.",
                           error=str(exc))) from exc
    summary = "сеть: DHCP" if dhcp else f"сеть: статический {ip}/{mask}, шлюз {gateway}"
    return _("Настройки сети записаны. Устройство может переподключиться через несколько секунд."), summary


def _time(device: Device, dev: DvripClient):
    dev.set_time()
    return _("Время на устройстве выставлено по серверу."), None


def _reboot(device: Device, dev: DvripClient):
    dev.reboot()
    return _("Устройство перезагружается, это займёт около минуты."), "перезагрузка"


def _rollback(cam: DvripClient, old: str, exc: DvripError):
    """В регистратор новый пароль не записался — камере вернуть прежний."""
    try:
        cam.change_password(old)
    except DvripError:
        raise DvripError(_("Пароль на камере новый, а в канал регистратора он не записан ({error}). "
                           "Запишите его в карточке камеры: «Доступ к камере в регистраторе».", error=str(exc))) from exc
    raise DvripError(_("Пароль не изменён: не удалось записать его в канал регистратора ({error}). "
                       "На камере оставлен прежний пароль.", error=str(exc))) from exc


def _password(device: Device, dev: DvripClient):
    new = request.form.get("new_password") or ""
    if len(new) < 6:
        raise ValueError(_("Пароль — не короче 6 символов."))
    if new != (request.form.get("new_password2") or ""):
        raise ValueError(_("Пароли не совпадают."))
    # регистратор ищем до смены: не отвечает — камеру не трогаем, иначе он её потеряет
    found = find_channel(device.ip) if device.is_camera else None
    old = dev.password
    dev.change_password(new)
    message, summary = _("Пароль изменён и сохранён."), "смена пароля"
    if found:
        try:
            connected = set_channel_access(*found, device.ip, device.username, new)
        except DvripError as exc:
            _rollback(dev, old, exc)
        message += " " + _channel_message(*found, connected)
        summary += f", канал {found[1] + 1} регистратора «{found[0].name}»"
    _store_password(device.ip, device.username, new)
    if device.on_password:
        device.on_password(new)
    return message, summary


def _channel(device: Device):
    """Пароль на камере уже другой (сменили не через сайт) — записать его в
    канал регистратора. Сначала проверяется входом на саму камеру."""
    if not device.is_camera:
        raise ValueError(_("Неизвестный раздел настроек."))
    username = (request.form.get("camera_username") or "").strip() or device.username
    password = request.form.get("camera_password") or ""
    with DvripClient(device.ip, device.port, username, password):
        pass
    found = find_channel(device.ip)
    if not found:
        raise ValueError(_("Камеры с адресом {ip} нет ни в одном канале регистраторов.", ip=device.ip))
    connected = set_channel_access(*found, device.ip, username, password)
    _store_password(device.ip, username, password)
    return _channel_message(*found, connected), f"доступ к камере записан в канал {found[1] + 1} регистратора «{found[0].name}»"


def _camera(device: Device):
    """Карточка регистратора: логин и пароль камеры в канале. Камера их уже
    принимает — пишутся только в канал; нет, но пускает с прежними —
    пароль меняется и на самой камере. Иначе не меняется ничего: доступ в
    канале не должен расходиться с камерой."""
    rec = device.recorder
    if rec is None:
        raise ValueError(_("Неизвестный раздел настроек."))
    index = _int_field("channel", 0, 255, _("канал"))
    channels = recorder_channels(rec)
    current = channels[index] if index < len(channels) else None
    if not current:
        raise ValueError(_("В канале {n} регистратора нет IP-камеры — настраивать нечего.", n=index + 1))
    username = (request.form.get("camera_username") or "").strip() or current["username"]
    password = request.form.get("camera_password") or ""
    ip, port = current["ip"], current["port"]
    label = f"канал {index + 1}, камера {ip}"
    try:
        with DvripClient(ip, port, username, password):
            pass
    except DvripError as exc:
        if not getattr(exc, "auth", False):
            raise DvripError(_("Доступ к камере {ip} не изменён: {error}", ip=ip, error=str(exc))) from exc
    else:
        connected = set_channel_access(rec, index, ip, username, password)
        _store_password(ip, username, password)
        return _channel_message(rec, index, connected), f"{label}: записан доступ"

    refused = _("Камера не принимает ни введённый пароль, ни прежний из регистратора. Введите тот, что сейчас стоит на камере.")
    if username != current["username"]:  # завести на камере другого пользователя сайт не умеет
        raise ValueError(_("Камера не принимает этот логин и пароль."))
    try:
        cam = DvripClient(ip, port, username, current["password"])
        cam.login()
    except DvripError as exc:
        raise (ValueError(refused) if getattr(exc, "auth", False) else exc) from exc
    try:
        if len(password) < 6:
            raise ValueError(_("Пароль — не короче 6 символов."))
        cam.change_password(password)
        try:
            connected = set_channel_access(rec, index, ip, username, password)
        except DvripError as exc:
            _rollback(cam, current["password"], exc)
    finally:
        cam.close()
    _store_password(ip, username, password)
    return _("Пароль на камере изменён.") + " " + _channel_message(rec, index, connected), \
        f"{label}: смена пароля на камере и в канале"


def _settings(device: Device, dev: DvripClient):
    """Сервисные настройки по разделам карточки (section): name — имя в
    сети и названия каналов, time — часовой пояс и NTP, overlay — надписи
    на видео и формат даты, maintain — автоперезагрузка. Пишется только
    изменившееся: каждая запись на устройство — риск, что прошивка что-то
    сбросит."""
    section = request.form.get("section")
    current = dev.settings()
    changes = []
    if section == "name":
        hostname = (request.form.get("hostname") or "").strip()
        if hostname and hostname != current["hostname"]:
            if not HOSTNAME_RE.match(hostname):
                raise ValueError(_("Имя в сети — латиница, цифры и дефис, до 32 символов."))
            dev.set_hostname(hostname)
            changes.append(f"имя в сети {hostname}")
        if current["titles"] is not None:
            titles = list(current["titles"])
            for i in range(len(titles)):
                value = request.form.get(f"title_{i}")
                if value is not None:
                    value = value.strip()
                    if len(value) > TITLE_MAX:
                        raise ValueError(_("Название — не длиннее {n} символов.", n=TITLE_MAX))
                    titles[i] = value
            if titles != current["titles"]:
                dev.set_titles(titles)
                changes.append("названия: " + ", ".join(t for t, old in zip(titles, current["titles"]) if t != old))
    elif section == "time":
        if current["tz_offset"] is not None:
            offset = _int_field("tz", TZ_CHOICES[0], TZ_CHOICES[-1], _("часовой пояс"))
            if offset != current["tz_offset"]:
                dev.set_timezone(offset)
                changes.append(f"пояс {tz_label(offset)}")
        if current["ntp"] is not None:
            enable = request.form.get("ntp_enable") == "1"
            server = (request.form.get("ntp_server") or "").strip()
            if enable and not NTP_SERVER_RE.match(server):
                raise ValueError(_("Укажите сервер времени: имя или IP-адрес."))
            period = _int_field("ntp_period", 10, 10080, _("период синхронизации"))
            if (enable, server or current["ntp"]["server"], period) != (
                    current["ntp"]["enable"], current["ntp"]["server"], current["ntp"]["period"]):
                dev.set_ntp(enable, server, period)
                changes.append(f"NTP {server}, раз в {period} мин" if enable else "NTP выключен")
    elif section == "overlay":
        show_time, show_title = request.form.get("osd_time") == "1", request.form.get("osd_title") == "1"
        if (current["osd_time"], current["osd_title"]) != (None, None) and (show_time, show_title) != (
                bool(current["osd_time"]), bool(current["osd_title"])):
            dev.set_overlay(show_time, show_title)
            changes.append(f"надписи на видео: время {'да' if show_time else 'нет'}, "
                           f"название {'да' if show_title else 'нет'}")
        if current["date_format"] is not None:
            date_format, time_format = request.form.get("date_format"), request.form.get("time_format")
            if date_format not in DATE_FORMATS or time_format not in TIME_FORMATS:
                raise ValueError(_("Неверный формат даты или времени."))
            if (date_format, time_format) != (current["date_format"], current["time_format"]):
                dev.set_date_format(date_format, time_format)
                changes.append(f"формат {date_format}, {time_format} ч")
    elif section == "maintain" and current["auto_reboot"] is not None:
        day = request.form.get("reboot_day")
        if day not in REBOOT_DAYS:
            raise ValueError(_("Неверный день перезагрузки."))
        hour = _int_field("reboot_hour", 0, 23, _("час перезагрузки"))
        if (day, hour) != (current["auto_reboot"]["day"], current["auto_reboot"]["hour"]):
            dev.set_auto_reboot(day, hour)
            changes.append("автоперезагрузка выключена" if day == "Never" else f"автоперезагрузка {day} в {hour}:00")
    else:
        raise ValueError(_("Неизвестный раздел настроек."))
    if not changes:
        return _("Изменений нет."), None
    return _("Записано на устройство."), "; ".join(changes)


HANDLERS = {"network": _network, "time": _time, "reboot": _reboot, "password": _password, "channel": _channel, "camera": _camera,
            "settings": _settings}
