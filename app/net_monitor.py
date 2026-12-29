"""
«Администрирование» → «Состояние сети»: какие устройства схемы в сети,
сигнал Wi-Fi, время работы.

Откуда данные (собираются при открытии страницы, нигде не хранятся):
  - ping устройств из подсетей, которые видит сайт (как на схеме, /net-status);
  - OpenWrt-устройства с ключом сайта — по ssh командой STATUS_CMD
    (app/net_device.sh): время работы, нагрузка, память, клиенты Wi-Fi с
    уровнем сигнала, аренды DHCP, ARP, падения линка за 10 минут.
Камера, счётчик и т.п. находятся среди клиентов хотспотов по MAC: он — из
объекта схемы, а не указан — по IP из ARP и аренд DHCP. Чужие телефоны
в гостевой сети только считаются, поимённо не показываются.
"""
import concurrent.futures
import dataclasses
import datetime as dt
import json
import subprocess

import sqlalchemy as sa
from flask import render_template

from . import database
from .auth import admin_required
from .garage_map import bp
from .garage_map_devices import _ping, lan_subnets, object_ip, reachable_ip
from .i18n import translate as _
from .models import GarageMapObject
from .net_backup import BACKUP_KINDS, STATUS_CMD, NetBackupError, _ssh_error, route, ssh_command

STATUS_TIMEOUT = 20
GUEST_BRIDGE = "br-guest"
RECENT_BOOT = 3600  # с; перезагрузка за последний час — повод обратить внимание
FLAPS = 3  # падений линка за 10 минут — порт мигает


@dataclasses.dataclass
class Client:
    mac: str
    signal: int | None
    seconds: int | None
    ssid: str
    guest: bool


@dataclasses.dataclass
class Status:
    """Ответ одного OpenWrt-устройства."""
    uptime: int | None = None
    load: float | None = None
    memory: int | None = None  # занято, %
    firmware: str | None = None
    uplink_signal: int | None = None  # само подключено по Wi-Fi (мост, репитер)
    clients: list[Client] = dataclasses.field(default_factory=list)
    is_ap: bool = False
    flaps: int = 0
    arp: dict[str, str] = dataclasses.field(default_factory=dict)  # IP → MAC
    names: dict[str, str] = dataclasses.field(default_factory=dict)  # MAC → имя


def _mac(value: str | None) -> str:
    return (value or "").strip().lower().replace("-", ":")


def _assoc(text: str) -> list[dict]:
    """Клиенты из прореженного вывода iwinfo assoclist: строки mac, signal, connected_time."""
    clients: list[dict] = []
    for line in text.splitlines():
        key, sep, value = line.strip().rstrip(",").partition(": ")
        key = key.strip('"')
        if not sep:
            continue
        if key == "mac":
            clients.append({"mac": _mac(value.strip('"'))})
        elif key in ("signal", "connected_time") and clients:
            try:
                clients[-1].setdefault(key, int(value))
            except ValueError:
                pass
    return clients


def parse_status(text: str) -> Status:
    sections: list[tuple[list[str], str]] = []
    for chunk in ("\n" + text).split("\n@@")[1:]:
        head, _sep, body = chunk.partition("\n")
        sections.append((head.split(), body))
    status = Status()
    if not sections or sections[-1][0] != ["end"]:
        raise ValueError("incomplete")
    wifi: dict[str, tuple[dict, str]] = {}
    for head, body in sections:
        name = head[0]
        if name in ("board", "info", "wifi"):
            try:
                data = json.loads(body)
            except ValueError:
                continue
            if name == "board":
                release = data.get("release") or {}
                status.firmware = " ".join(filter(None, (release.get("distribution"), release.get("version")))) or None
            elif name == "info":
                status.uptime = data.get("uptime")
                if data.get("load"):
                    status.load = round(data["load"][1] / 65536, 2)  # за 5 минут
                memory = data.get("memory") or {}
                if memory.get("total") and memory.get("available") is not None:
                    status.memory = round(100 - memory["available"] * 100 / memory["total"])
            else:
                wifi[head[1]] = (data, head[2] if len(head) > 2 else "")
        elif name == "assoc":
            info, bridge = wifi.get(head[1], ({}, ""))
            peers = _assoc(body)
            if info.get("mode") == "Client":
                if peers:
                    status.uplink_signal = peers[0].get("signal")
                continue
            status.is_ap = True
            status.clients += [Client(p["mac"], p.get("signal"), p.get("connected_time"), info.get("ssid") or "",
                                      bridge == GUEST_BRIDGE) for p in peers]
        elif name == "arp":
            status.arp = {ip: _mac(mac) for ip, mac in (row.split()[:2] for row in body.splitlines() if len(row.split()) > 1)}
        elif name == "leases":
            for row in body.splitlines():
                parts = row.split()
                if len(parts) > 2:
                    status.arp.setdefault(parts[0], _mac(parts[1]))
                    if parts[2] != "*":
                        status.names[_mac(parts[1])] = parts[2]
        elif name == "linkdown":
            status.flaps = int(body.strip() or 0) if body.strip().isdigit() else 0
    return status


def _run(cmd: list[str]) -> tuple[int | None, bytes, bytes]:
    """Без Flask: выполняется в потоках. None — не ответило вовремя."""
    try:
        proc = subprocess.run(cmd, input=b"", capture_output=True, timeout=STATUS_TIMEOUT, start_new_session=True)
    except subprocess.TimeoutExpired:
        return None, b"", b""
    except OSError as exc:
        return 1, b"", str(exc).encode()
    return proc.returncode, proc.stdout, proc.stderr


def _read(result: tuple[int | None, bytes, bytes]) -> Status:
    code, out, err = result
    if code is None:
        raise NetBackupError(_("Устройство не ответило вовремя."))
    if code != 0:
        raise NetBackupError(_ssh_error(err))
    if out.startswith(b"\x1f\x8b"):  # прежнее ограничение ключа: на любую команду — копия настроек
        raise NetBackupError(_("Подключите устройство заново: прежний ключ сайта умеет только копии."))
    try:
        return parse_status(out.decode("utf-8", "replace"))
    except ValueError:
        raise NetBackupError(_("Непонятный ответ устройства.")) from None


@dataclasses.dataclass
class Row:
    obj: GarageMapObject
    up: bool | None = None  # None — сайт это устройство не видит
    status: Status | None = None
    error: str | None = None
    via: GarageMapObject | None = None  # к какому хотспоту подключено по Wi-Fi
    signal: int | None = None
    seconds: int | None = None
    others: list[tuple[str, Client]] = dataclasses.field(default_factory=list)  # клиенты не со схемы
    guests: int = 0
    warnings: list[str] = dataclasses.field(default_factory=list)

    @property
    def name(self) -> str:
        return self.obj.title or self.obj.hostname or self.obj.ip_address or f"#{self.obj.id}"


def _order(row: Row):
    ip = object_ip(row.obj)
    return row.up is not False, tuple(int(p) for p in ip.split(".")) if ip and "." in ip else (999,)


def collect() -> tuple[list[Row], list[Row]]:
    """(OpenWrt-устройства, остальные устройства с IP или MAC), неотвечающие — сверху."""
    nets = lan_subnets()
    objs = database.db_session.query(GarageMapObject).filter(
        sa.or_(GarageMapObject.ip_address.isnot(None), GarageMapObject.mac.isnot(None))).all()
    rows = {o.id: Row(o) for o in objs if object_ip(o) or _mac(o.mac)}
    commands = {}
    for row in rows.values():
        if row.obj.kind in BACKUP_KINDS and row.obj.net_backup:
            try:
                ip, jump = route(row.obj)
                commands[row.obj.id] = ssh_command(row.obj, ip, jump, STATUS_CMD)
            except NetBackupError as exc:
                row.error = str(exc)
    targets = {i: ip for i, row in rows.items() if (ip := reachable_ip(row.obj, nets))}
    # пинг и опрос вместе: неотвечающее устройство не задерживает остальные
    with concurrent.futures.ThreadPoolExecutor(max_workers=32) as pool:
        pings = {i: pool.submit(_ping, ip) for i, ip in targets.items()}
        answers = {i: pool.submit(_run, cmd) for i, cmd in commands.items()}
        for i, job in pings.items():
            rows[i].up = job.result()
        results = {i: job.result() for i, job in answers.items()}
    for i, result in results.items():
        row = rows[i]
        try:
            row.status, row.up = _read(result), True
        except NetBackupError as exc:
            if row.up is not False:  # не в сети — причина и так видна
                row.error = str(exc)
    _link(rows)
    boxes = [r for r in rows.values() if r.obj.kind in BACKUP_KINDS]
    return sorted(boxes, key=_order), sorted((r for r in rows.values() if r.obj.kind not in BACKUP_KINDS), key=_order)


def _link(rows: dict[int, Row]) -> None:
    """Находит устройства схемы среди клиентов хотспотов и собирает замечания."""
    arp: dict[str, str] = {}
    names: dict[str, str] = {}
    for row in rows.values():
        if row.status:
            arp.update(row.status.arp)
            names.update(row.status.names)
    by_mac = {}
    for row in rows.values():
        mac = _mac(row.obj.mac) or arp.get(object_ip(row.obj) or "")
        if mac:
            by_mac.setdefault(mac, row)
    for row in rows.values():
        st = row.status
        if not st:
            continue
        for client in st.clients:
            known = by_mac.get(client.mac)
            if known is not None and known is not row:
                if known.via is None or (client.seconds or 0) < (known.seconds or 0):  # перешло — верно последнее
                    known.via, known.signal, known.seconds = row.obj, client.signal, client.seconds
            elif client.guest:
                row.guests += 1
            else:
                row.others.append((names.get(client.mac, client.mac), client))
        row.others.sort(key=lambda item: item[0].lower())
        if st.uptime is not None and st.uptime < RECENT_BOOT:
            row.warnings.append(_("недавно перезагружалось"))
        elif st.flaps >= FLAPS:
            row.warnings.append(_("порт мигает: {n} падений за 10 минут", n=st.flaps))
    for row in rows.values():
        if row.up is None and row.via is not None:
            row.up = True  # адрес на схеме не указан, но хотспот устройство видит
        if row.up is False and row.via is not None:
            row.warnings.append(_("подключено к Wi-Fi, но не отвечает: слабая связь или нет адреса"))


def signal_level(value: int | None) -> int:
    """0–4 деления, как значок сигнала телефона."""
    if value is None:
        return 0
    return sum(value >= edge for edge in (-85, -78, -70, -60))


def duration(seconds: int | None) -> str:
    if seconds is None:
        return "—"
    minutes = seconds // 60
    days, hours, minutes = minutes // 1440, minutes % 1440 // 60, minutes % 60
    if days:
        return _("{d} дн {h} ч", d=days, h=hours)
    if hours:
        return _("{h} ч {m} мин", h=hours, m=minutes)
    return _("{m} мин", m=minutes)


@bp.route("/network")
@admin_required
def net_monitor_page():
    return render_template("garage_map/net_monitor.html")


@bp.route("/network/data")
@admin_required
def net_monitor_data():
    boxes, devices = collect()
    return render_template("garage_map/_net_monitor.html", boxes=boxes, devices=devices, enabled=bool(lan_subnets()),
                           signal_level=signal_level, duration=duration, now=dt.datetime.now())
