"""
Схема территории: связь с сетевыми устройствами локальной сети кооператива.

Сайт видит локальную сеть территории только если сервер до неё
дотягивается (VPN до роутера) и подсеть перечислена в
GARAGE_MAP_LAN_SUBNETS (config.py). Тогда:
  - /net-status — пинг всех объектов схемы с IP из этих подсетей
    (на схеме — отметка «не в сети»);
  - камеры и регистраторы Xiongmai настраиваются из карточки по DVRIP
    (сами действия — app/dvr_device.py, общие с видеонаблюдением). Логин и пароль устройства хранятся в объекте схемы (пароль — зашифрован,
    как у регистраторов видеонаблюдения); не заданы — берутся у
    регистратора видеонаблюдения с тем же адресом, а для камеры — из
    канала регистратора, который её подключает. Изменения пишутся в аудит.
"""
import concurrent.futures
import ipaddress
import shutil
import socket
import subprocess

from flask import current_app, jsonify, render_template, request, url_for

from . import audit, database, dvr_device
from .auth import roles_required
from .bank_api import crypto
from .dvr_device import Device, surveillance_credentials
from .dvrip import DEFAULT_PORT
from .garage_map import _get_object, bp
from .i18n import translate as _
from .models import DvrRecorder, GarageMapObject, RoleEnum

DEVICE_KINDS = ("camera", "dvr")  # у них настройки по DVRIP


def lan_subnets() -> list:
    raw = current_app.config.get("GARAGE_MAP_LAN_SUBNETS") or ""
    nets = []
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if part:
            try:
                nets.append(ipaddress.ip_network(part, strict=False))
            except ValueError:
                current_app.logger.warning("GARAGE_MAP_LAN_SUBNETS: неверная подсеть %r", part)
    return nets


def object_ip(obj: GarageMapObject) -> str | None:
    if not obj.ip_address:
        return None
    try:
        return str(ipaddress.ip_interface(obj.ip_address).ip)
    except ValueError:
        return None


def reachable_ip(obj: GarageMapObject, nets=None) -> str | None:
    """IP объекта, если он в подсети, которую сайт видит."""
    ip = object_ip(obj)
    nets = lan_subnets() if nets is None else nets
    if ip and any(ipaddress.ip_address(ip) in net for net in nets):
        return ip
    return None


def _ping(ip: str) -> bool:
    ping = shutil.which("ping")
    if ping:
        try:
            return subprocess.run([ping, "-c", "1", "-W", "1", ip], stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, timeout=3).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            pass
    for port in (80, 554, DEFAULT_PORT):  # без ping — хотя бы один открытый порт
        try:
            with socket.create_connection((ip, port), timeout=1):
                return True
        except OSError:
            continue
    return False


@bp.route("/net-status")
@roles_required(RoleEnum.BOARD)
def net_status():
    nets = lan_subnets()
    if not nets:
        return jsonify(ok=True, enabled=False, status={})
    targets = {}
    for obj in database.db_session.query(GarageMapObject).filter(GarageMapObject.ip_address.isnot(None)).all():
        ip = reachable_ip(obj, nets)
        if ip:
            targets[obj.id] = ip
    status = {}
    if targets:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(32, len(targets))) as pool:
            for obj_id, up in zip(targets, pool.map(_ping, targets.values())):
                status[obj_id] = up
    return jsonify(ok=True, enabled=True, status=status)


def _device(obj: GarageMapObject) -> Device:
    """Объект схемы как устройство: доступ — свой; не задан — из видеонаблюдения."""
    ip = reachable_ip(obj)
    username, password, source = "admin", "", None
    if obj.device_username or obj.device_password_encrypted:
        username = obj.device_username or "admin"
        password = (crypto.decrypt(obj.device_password_encrypted) if obj.device_password_encrypted else "") or ""
    elif ip:
        username, password, source = surveillance_credentials(ip) or ("admin", "", None)
    if not lan_subnets():
        reason = _("Сайт не видит локальную сеть территории: нужен VPN от сервера до роутера кооператива и подсеть в настройке GARAGE_MAP_LAN_SUBNETS.")
    elif not object_ip(obj):
        reason = _("Укажите IP устройства в режиме правки схемы.")
    else:
        reason = _("Адрес {ip} вне подсетей, которые видит сайт.", ip=object_ip(obj))

    def on_network(new_ip, prefix):
        obj.ip_address = f"{new_ip}/{prefix}"  # на схеме — новый адрес

    def on_password(new):
        obj.device_password_encrypted = crypto.encrypt(new)

    return Device(ip=ip, username=username, password=password, port=obj.device_port or DEFAULT_PORT,
                  access_source=source, unreachable=None if ip else reason,
                  audit_label=f"Схема: «{obj.title or obj.id}»", entity_type="garage_map_object", entity_id=obj.id,
                  on_network=on_network, on_password=on_password,
                  is_camera=obj.kind == "camera",
                  recorder=database.db_session.query(DvrRecorder).filter(DvrRecorder.host == ip).first()
                  if ip and obj.kind == "dvr" else None)


def _device_urls(obj: GarageMapObject) -> dict:
    return {a: url_for(f"garage_map.object_device_{a}", object_id=obj.id) for a in dvr_device.ACTIONS}


@bp.route("/object/<int:object_id>/device")
@roles_required(RoleEnum.BOARD)
def object_device(object_id):
    obj = _get_object(object_id)
    if obj.kind not in DEVICE_KINDS:
        return jsonify(ok=False, error=_("Это устройство не настраивается с сайта.")), 400
    ctx = dvr_device.context(_device(obj), _device_urls(obj), f"gm{obj.id}")
    return render_template("garage_map/_device.html", obj=obj, **ctx)


@bp.route("/object/<int:object_id>/device/credentials", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def object_device_credentials(object_id):
    obj = _get_object(object_id)
    username = (request.form.get("username") or "").strip()[:100] or None
    port = request.form.get("port") or ""
    try:
        port = int(port) if port else None
        if port is not None and not 0 < port < 65536:
            raise ValueError
    except ValueError:
        return jsonify(ok=False, error=_("Неверный порт.")), 400
    obj.device_username = username
    obj.device_port = port
    if request.form.get("password_set") == "1":
        password = request.form.get("password") or ""
        obj.device_password_encrypted = crypto.encrypt(password) if password else None
    audit.record("garage_map.device_credentials", f"Схема: изменён доступ к устройству «{obj.title or obj.id}»",
                 entity_type="garage_map_object", entity_id=obj.id)
    database.db_session.commit()
    return jsonify(ok=True)


def _device_action(object_id, action):
    obj = _get_object(object_id)
    if obj.kind not in DEVICE_KINDS:
        return jsonify(ok=False, error=_("Сайт не видит это устройство в сети.")), 400
    return dvr_device.run(_device(obj), action)


@bp.route("/object/<int:object_id>/device/network", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def object_device_network(object_id):
    return _device_action(object_id, "network")


@bp.route("/object/<int:object_id>/device/time", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def object_device_time(object_id):
    return _device_action(object_id, "time")


@bp.route("/object/<int:object_id>/device/reboot", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def object_device_reboot(object_id):
    return _device_action(object_id, "reboot")


@bp.route("/object/<int:object_id>/device/password", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def object_device_password(object_id):
    return _device_action(object_id, "password")


@bp.route("/object/<int:object_id>/device/channel", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def object_device_channel(object_id):
    return _device_action(object_id, "channel")


@bp.route("/object/<int:object_id>/device/camera", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def object_device_camera(object_id):
    return _device_action(object_id, "camera")


@bp.route("/object/<int:object_id>/device/settings", methods=["POST"])
@roles_required(RoleEnum.BOARD)
def object_device_settings(object_id):
    return _device_action(object_id, "settings")
