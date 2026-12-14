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
import datetime as dt
import ipaddress
import re
from dataclasses import dataclass, field
from typing import Callable

from flask import jsonify, request

from . import audit, database
from .bank_api import crypto
from .dvrip import DATE_FORMATS, DEFAULT_PORT, REBOOT_DAYS, TIME_FORMATS, DvripClient, DvripError
from .i18n import translate as _
from .models import DvrRecorder

ACTIONS = ("network", "time", "reboot", "password", "settings")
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
    password_note: str = ""            # добавка к сообщению после смены пароля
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
        channels = dev.get("NetWork.RemoteDeviceV3") or []
    result = []
    for channel in channels:
        decoder = next(iter((channel or {}).get("Decoder") or []), None)
        if decoder and decoder.get("IPAddress"):
            result.append({"ip": decoder["IPAddress"], "username": decoder.get("UserName") or "admin",
                           "password": decoder.get("PassWord") or "", "port": decoder.get("Port") or DEFAULT_PORT})
        else:
            result.append(None)
    return result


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
    ctx = {"device": device, "urls": urls, "dom_id": dom_id, "info": None, "net": None, "settings": None,
           "error": None, "clock_drift": None, "tz_choices": TZ_CHOICES, "tz_label": tz_label,
           "date_formats": DATE_FORMATS, "time_formats": TIME_FORMATS, "reboot_days": REBOOT_DAYS, **device.extra}
    if device.ip:
        try:
            with device.client() as dev:
                ctx["info"] = dev.system_info()
                ctx["net"] = dev.network()
                ctx["settings"] = settings = dev.settings()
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


def _password(device: Device, dev: DvripClient):
    new = request.form.get("new_password") or ""
    if len(new) < 6:
        raise ValueError(_("Пароль — не короче 6 символов."))
    if new != (request.form.get("new_password2") or ""):
        raise ValueError(_("Пароли не совпадают."))
    dev.change_password(new)
    if device.on_password:
        device.on_password(new)
    return " ".join(filter(None, [_("Пароль изменён и сохранён."), device.password_note])), "смена пароля"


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


HANDLERS = {"network": _network, "time": _time, "reboot": _reboot, "password": _password, "settings": _settings}
