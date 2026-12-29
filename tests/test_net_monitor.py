"""«Состояние сети» (app/net_monitor.py): разбор ответа устройства, поиск
устройств схемы среди клиентов хотспотов, страница и скрипт на устройстве."""
import os
import subprocess

import pytest

from app import net_backup, net_monitor
from app.models import GarageMapObject, RoleEnum

from tests.conftest import login, make_user
from tests.test_net_backup import _admin, _topology, lan  # noqa: F401 — фикстура


def reply(*, uptime=90000, clients="", guests="", arp="", leases="", down=0, mode="Master"):
    def assoc(text):
        rows = [c.split() for c in text.split(",") if c.strip()]
        # лишние скобки — как после прореживания grep на устройстве
        return '{\n\t"results": [\n' + "".join(
            f'\t\t{{\n\t\t\t"mac": "{m}",\n\t\t\t"signal": {s},\n\t\t\t"connected_time": {t},\n\t\t\t}},\n\t\t}},\n' for m, s, t in rows) + "\t]\n}\n"
    return (f'@@board\n{{"hostname": "x", "release": {{"distribution": "OpenWrt", "version": "25.12.5"}}}}\n'
            f'@@info\n{{"uptime": {uptime}, "load": [0, 32768, 0], "memory": {{"total": 1000, "available": 400}}}}\n'
            f'@@wifi phy0-ap0 br-lan\n{{"ssid": "Main", "mode": "{mode}"}}\n@@assoc phy0-ap0\n{assoc(clients)}'
            f'@@wifi phy0-ap1 br-guest\n{{"ssid": "Guest", "mode": "Master"}}\n@@assoc phy0-ap1\n{assoc(guests)}'
            f'@@arp\n{arp}\n@@leases\n{leases}\n@@linkdown\n{down}\n@@end\n').encode()


def test_parse_status():
    st = net_monitor.parse_status(reply(clients="AA:BB:CC:00:00:01 -70 60", guests="AA:BB:CC:00:00:02 -50 5",
                                        arp="192.168.2.71 aa:bb:cc:00:00:01", leases="192.168.2.90 AA:BB:CC:00:00:03 phone", down=4).decode())
    assert (st.uptime, st.load, st.memory, st.firmware, st.flaps) == (90000, 0.5, 60, "OpenWrt 25.12.5", 4)
    assert [(c.mac, c.signal, c.seconds, c.guest) for c in st.clients] == [
        ("aa:bb:cc:00:00:01", -70, 60, False), ("aa:bb:cc:00:00:02", -50, 5, True)]
    assert st.arp["192.168.2.90"] == "aa:bb:cc:00:00:03" and st.names == {"aa:bb:cc:00:00:03": "phone"}
    bridge = net_monitor.parse_status(reply(mode="Client", clients="AA:BB:CC:00:00:09 -38 60").decode())
    assert bridge.uplink_signal == -38 and bridge.clients == []


def test_truncated_reply_is_error():
    with pytest.raises(ValueError):
        net_monitor.parse_status(reply().decode().replace("@@end", ""))


def test_signal_level_and_duration(app):
    assert [net_monitor.signal_level(v) for v in (None, -90, -85, -75, -65, -40)] == [0, 0, 1, 2, 3, 4]
    with app.test_request_context():
        assert net_monitor.duration(None) == "—"
        assert net_monitor.duration(59) == "0 мин"
        assert net_monitor.duration(3700) == "1 ч 1 мин"
        assert net_monitor.duration(90000) == "1 дн 1 ч"


def _page(client, monkeypatch, replies, up):
    monkeypatch.setattr(net_monitor, "_ping", lambda ip: ip in up)
    monkeypatch.setattr(net_monitor, "_run", lambda cmd: replies[next(a for a in cmd if a.startswith("root@")).removeprefix("root@")])
    response = client.get("/garages/map/network/data")
    assert response.status_code == 200
    return response.get_data(as_text=True)


def test_page_links_devices_to_hotspots(db, client, app, lan, monkeypatch):  # noqa: F811
    link0, link1, hot = _topology(db)
    link1.net_backup = hot.net_backup = True
    db.add_all([
        GarageMapObject(kind="camera", x=0, y=0, title="Камера A", ip_address="192.168.2.71/24"),
        GarageMapObject(kind="camera", x=0, y=0, title="Камера B", ip_address="192.168.2.72/24"),
        GarageMapObject(kind="meter", x=0, y=0, title="Фаза C", mac="AA:BB:CC:00:00:07"),
        GarageMapObject(kind="lamp", x=0, y=0, title="Фонарь"),
    ])
    db.commit()
    _admin(db, client)
    page = _page(client, monkeypatch, {
        "192.168.2.1": (0, reply(arp="192.168.2.71 aa:bb:cc:00:00:01\n192.168.2.72 aa:bb:cc:00:00:02",
                                 leases="192.168.2.90 aa:bb:cc:00:00:03 Pixel"), b""),
        "192.168.2.150": (0, reply(uptime=120, clients="AA:BB:CC:00:00:01 -70 60,AA:BB:CC:00:00:02 -88 60,"
                                   "AA:BB:CC:00:00:03 -50 60,AA:BB:CC:00:00:07 -83 60", guests="AA:BB:CC:00:00:04 -50 5"), b""),
    }, up={"192.168.2.1", "192.168.2.150", "192.168.2.71"})
    assert "Фонарь" not in page
    assert "Pixel" in page and "aa:bb:cc:00:00:04" not in page  # гостей только считаем
    assert "гостей: 1" in page and "недавно перезагружалось" in page
    assert "подключено к Wi-Fi, но не отвечает" in page  # камера B
    assert "-70 дБм" in page and "-83 дБм" in page
    assert page.index("Камера B") < page.index("Камера A")  # неотвечающие сверху
    assert page.count("Router-1") >= 4  # своя строка + три устройства


def test_old_key_and_offline(db, client, app, lan, monkeypatch):  # noqa: F811
    _link0, link1, hot = _topology(db)
    link1.net_backup = hot.net_backup = True
    db.commit()
    _admin(db, client)
    page = _page(client, monkeypatch, {"192.168.2.1": (0, b"\x1f\x8b\x08archive", b""),
                                       "192.168.2.150": (255, b"", b"No route to host")}, up={"192.168.2.1"})
    assert "Подключите устройство заново" in page
    assert "No route to host" not in page  # не в сети — причина видна и так


def test_admin_only(db, client, app):
    make_user(db, "nm_board", "pass12345", role=RoleEnum.BOARD)
    db.commit()
    login(client, "nm_board", "pass12345")
    for path in ("/garages/map/network", "/garages/map/network/data"):
        assert client.get(path).status_code in (302, 403)


def test_device_script_only_backup_or_status(tmp_path):
    """Любая команда, кроме status, снимает копию — ничего другого ключом не запустить."""
    for name, body in {"sysupgrade": 'echo "BACKUP $*"', "ubus": "echo '{}'", "jsonfilter": ":", "logread": ":"}.items():
        path = tmp_path / name
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)
    script = tmp_path / "coop-net.sh"
    script.write_text(net_backup.device_script())

    def run(command):
        env = {"PATH": f"{tmp_path}:{os.environ['PATH']}", "SSH_ORIGINAL_COMMAND": command}
        return subprocess.run(["sh", str(script)], env=env, capture_output=True, text=True, timeout=10).stdout
    assert run(net_backup.BACKUP_CMD) == run("reboot; status") == "BACKUP -k -b -\n"
    assert run("status").startswith("@@board") and run("status").rstrip().endswith("@@end")


def test_install_script_writes_device_script(tmp_path):
    body = net_backup.INSTALL_SCRIPT.format(drop="-e x", lines="key", path="/etc/coop-net.sh",
                                            device_script=net_backup.device_script().rstrip("\n"))
    root = tmp_path / "etc"
    (root / "dropbear").mkdir(parents=True)
    (root / "openwrt_release").write_text("DISTRIB_ID=OpenWrt\nDISTRIB_RELEASE=1\n")
    out = subprocess.run(["sh", "-s"], input=body.replace("/etc/", f"{root}/"), capture_output=True, text=True, timeout=10)
    assert "FIRMWARE=OpenWrt 1" in out.stdout, out.stderr
    assert (root / "coop-net.sh").read_text().replace(f"{root}/", "/etc/") == net_backup.device_script()
    assert (root / "sysupgrade.conf").read_text() == f"{root}/coop-net.sh\n"
    assert (root / "dropbear/authorized_keys").read_text() == "key\n"
