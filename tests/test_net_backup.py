"""Копии настроек OpenWrt (app/net_backup.py): ключ сайта, маршрут через
соседнее устройство, разбор архива и версии, маршруты карточки, askpass."""
import datetime as dt
import io
import os
import stat
import tarfile

import pytest

from app import net_backup
from app.models import AuditLog, GarageMapObject, GarageMapObjectFile, RoleEnum

from tests.conftest import login, make_user


def make_archive(files: dict[str, bytes], mtime: int = 1) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mtime = mtime
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


BASE = {"etc/config/network": b"config interface 'lan'\n", "etc/config/wireless": b"option key 'secret'\n",
        "etc/shadow": b"root:$1$x:0:0\n"}


@pytest.fixture
def lan(app):
    app.config["GARAGE_MAP_LAN_SUBNETS"] = "192.168.2.0/24"
    yield
    app.config["GARAGE_MAP_LAN_SUBNETS"] = ""


def _topology(db):
    """Link0 (за домом, сайт не видит) → Link1 (шлюз, видит) → хотспот."""
    link0 = GarageMapObject(kind="wifi", x=0, y=0, title="Link0", ip_address="192.168.1.8/24")
    db.add(link0)
    db.flush()
    link1 = GarageMapObject(kind="wifi", x=0, y=0, title="Link1", ip_address="192.168.2.1/24", uplink_id=link0.id)
    db.add(link1)
    db.flush()
    hot = GarageMapObject(kind="wifi", x=0, y=0, title="Router-1", hostname="GM-Voshod-Router-1",
                          ip_address="192.168.2.150/24", uplink_id=link1.id)
    db.add(hot)
    db.commit()
    return link0, link1, hot


def _admin(db, client):
    make_user(db, "nb_admin", "pass12345", role=RoleEnum.BOARD, is_admin=True)
    db.commit()
    login(client, "nb_admin", "pass12345")


def test_key_and_authorized_line(app):
    with app.app_context():
        path = net_backup.ensure_key()
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
        assert net_backup.ensure_key() == path  # второй раз не пересоздаёт
        pub = net_backup.public_key()
        assert pub.startswith("ssh-ed25519 ") and pub.endswith(net_backup.KEY_COMMENT)
        plain = net_backup.authorized_line([])
        assert plain.startswith('command="sysupgrade -b -",no-pty,') and "no-port-forwarding" in plain
        jump = net_backup.authorized_line(["192.168.1.8"])
        assert 'permitopen="192.168.1.8:22"' in jump and "no-port-forwarding" not in jump
        assert jump.endswith(pub)


def test_route_through_neighbor(db, app, lan):
    link0, link1, hot = _topology(db)
    assert net_backup.route(hot) == ("192.168.2.150", None)
    ip, jump = net_backup.route(link0)
    assert ip == "192.168.1.8" and jump.id == link1.id
    assert [o.title for o in net_backup.forward_candidates(link1)] == ["Link0"]
    assert net_backup.forward_candidates(hot) == []
    cmd = net_backup.ssh_command(link0, ip, jump, "sysupgrade -b -")
    proxy = next(c for c in cmd if c.startswith("ProxyCommand="))
    assert "-W %h:%p" in proxy and "root@192.168.2.1" in proxy and "HostKeyAlias=coop-net-%d" % link1.id in proxy
    assert cmd[-2:] == ["root@192.168.1.8", "sysupgrade -b -"] and "BatchMode=yes" in cmd
    assert f"HostKeyAlias=coop-net-{link0.id}" in cmd


def test_route_errors(db, app):
    link0, _link1, _hot = _topology(db)
    with pytest.raises(net_backup.NetBackupError, match="VPN"):
        net_backup.route(link0)  # сайт не видит сеть вовсе
    app.config["GARAGE_MAP_LAN_SUBNETS"] = "10.0.0.0/24"
    try:
        with pytest.raises(net_backup.NetBackupError, match="вне подсетей"):
            net_backup.route(link0)
    finally:
        app.config["GARAGE_MAP_LAN_SUBNETS"] = ""


def test_store_only_changed_versions(db, app):
    _l0, _l1, hot = _topology(db)
    first = net_backup.store_backup(hot, make_archive(BASE, mtime=1), dt.datetime(2026, 11, 1))
    db.commit()
    assert first.auto and first.changes is None and first.original_name == "GM-Voshod-Router-1-2026-11-01-0000.tar.gz"
    # тот же контент, другой архив (даты внутри) — новой версии нет
    assert net_backup.store_backup(hot, make_archive(BASE, mtime=999), dt.datetime(2026, 11, 2)) is None
    changed = dict(BASE, **{"etc/config/wireless": b"option key 'new'\n", "etc/config/dhcp": b"x"})
    del changed["etc/shadow"]
    second = net_backup.store_backup(hot, make_archive(changed), dt.datetime(2026, 11, 3))
    db.commit()
    assert "изменены: /etc/config/wireless" in second.changes
    assert "добавлены: /etc/config/dhcp" in second.changes and "удалены: /etc/shadow" in second.changes
    with pytest.raises(net_backup.NetBackupError):
        net_backup.store_backup(hot, b"not a tar", dt.datetime(2026, 11, 4))
    with pytest.raises(net_backup.NetBackupError, match="etc/config"):
        net_backup.store_backup(hot, make_archive({"etc/passwd": b"x"}), dt.datetime(2026, 11, 4))


def test_old_auto_versions_pruned_manual_kept(db, app, monkeypatch):
    monkeypatch.setattr(net_backup, "KEEP_AUTO", 2)
    _l0, _l1, hot = _topology(db)
    manual = GarageMapObjectFile(object_id=hot.id, file_path="manual.bin", original_name="manual.bin",
                                 uploaded_at=dt.datetime(2020, 1, 1))
    db.add(manual)
    db.commit()
    for day in range(1, 5):
        net_backup.store_backup(hot, make_archive(dict(BASE, **{"etc/config/system": str(day).encode()})),
                                dt.datetime(2026, 11, day))
        db.commit()
    files = db.query(GarageMapObjectFile).filter_by(object_id=hot.id).all()
    autos = sorted(f.uploaded_at.day for f in files if f.auto)
    assert autos == [3, 4] and any(f.original_name == "manual.bin" for f in files)
    on_disk = os.listdir(app.config["UPLOAD_FOLDER"])
    assert len([n for n in on_disk if n.endswith(".tar.gz")]) == 2


def test_connect_run_disable_routes(db, client, app, lan, monkeypatch):
    link0, link1, hot = _topology(db)
    _admin(db, client)
    calls = []

    def fake_run(cmd, stdin=None, password=None):
        calls.append((cmd, stdin, password))
        if cmd[-1] == "sh -s":
            return b"FIRMWARE=OpenWrt 24.10.5\n"
        return make_archive(BASE)

    monkeypatch.setattr(net_backup, "run_ssh", fake_run)
    card = client.get(f"/garages/map/object/{link1.id}").get_data(as_text=True)
    assert 'name="forward" value="192.168.1.8"' in card
    # чужой адрес в forward не попадёт в ключ
    res = client.post(f"/garages/map/object/{link1.id}/net-backup/connect",
                      data={"password": "rootpw", "forward": ["192.168.1.8", "8.8.8.8"]}).get_json()
    assert res["ok"] and "первая копия" in res["message"]
    cmd, script, password = calls[0]
    assert password == "rootpw" and "PubkeyAuthentication=no" in cmd
    assert b'permitopen="192.168.1.8:22"' in script and b"/etc/dropbear/authorized_keys" in script
    assert b"rootpw" not in script and b"8.8.8.8" not in script
    db.expire_all()
    link1 = db.get(GarageMapObject, link1.id)
    assert link1.net_backup and link1.firmware == "OpenWrt 24.10.5" and link1.backup_forward == "192.168.1.8"
    assert link1.backup_ok_at and len(link1.files) == 1
    log = db.query(AuditLog).filter_by(action="garage_map.net_backup_connect").one()
    assert "192.168.1.8" in log.summary

    card = client.get(f"/garages/map/object/{link1.id}").get_data(as_text=True)
    assert "OpenWrt 24.10.5" in card and "Снять копию сейчас" in card and "пускает к 192.168.1.8" in card

    # Link0 копируется через Link1
    assert client.post(f"/garages/map/object/{link0.id}/net-backup/connect", data={"password": "pw0"}).get_json()["ok"]
    assert any(c.startswith("ProxyCommand=") for c in calls[-1][0])
    assert "через" in client.get(f"/garages/map/object/{link0.id}").get_data(as_text=True)

    again = client.post(f"/garages/map/object/{link1.id}/net-backup/run").get_json()
    assert again == {"ok": True, "message": "Настройки не менялись с прошлой копии."}

    # за Link1 появились роутер дома и репитер: роутер по умолчанию не отмечен
    db.add(GarageMapObject(kind="wifi", x=0, y=0, title="Дом", net_role="router", ip_address="192.168.1.1/24",
                           uplink_id=link1.id))
    rep = GarageMapObject(kind="wifi", x=0, y=0, title="Репитер", ip_address="192.168.1.7/24", uplink_id=link1.id,
                          net_backup=True)
    db.add(rep)
    db.commit()
    card = client.get(f"/garages/map/object/{link1.id}").get_data(as_text=True)
    assert "не пускает к Репитер" in card
    assert 'value="192.168.1.1" id' in card and 'value="192.168.1.1" id="gmFwd%d_' % link1.id in card
    import re
    home = re.search(r'value="192\.168\.1\.1"[^>]*>', card).group(0)
    assert "checked" not in home

    def failing(cmd, stdin=None, password=None):
        raise net_backup.NetBackupError("Устройство не ответило вовремя.")
    monkeypatch.setattr(net_backup, "run_ssh", failing)
    bad = client.post(f"/garages/map/object/{hot.id}/net-backup/run")
    assert bad.status_code == 502
    db.expire_all()
    assert db.get(GarageMapObject, hot.id).backup_error == "Устройство не ответило вовремя."

    assert client.post(f"/garages/map/object/{link1.id}/net-backup/disable").get_json()["ok"]
    db.expire_all()
    assert not db.get(GarageMapObject, link1.id).net_backup


def test_routes_admin_only(db, client, app, lan):
    _l0, link1, _hot = _topology(db)
    make_user(db, "nb_board", "pass12345", role=RoleEnum.BOARD)
    db.commit()
    login(client, "nb_board", "pass12345")
    assert client.post(f"/garages/map/object/{link1.id}/net-backup/connect", data={"password": "x"}).status_code == 302
    assert client.post(f"/garages/map/object/{link1.id}/net-backup/run").status_code == 302


def test_run_all_and_stale_warning(db, client, app, lan, monkeypatch):
    _l0, link1, hot = _topology(db)
    link1.net_backup = hot.net_backup = True
    db.commit()

    def fake_run(cmd, stdin=None, password=None):
        if "root@192.168.2.150" in cmd:
            raise net_backup.NetBackupError("Устройство не пустило")
        return make_archive(BASE)

    monkeypatch.setattr(net_backup, "run_ssh", fake_run)
    done, changed, errors = net_backup.run_all()
    assert (done, changed) == (1, 1) and len(errors) == 1 and "Router-1" in errors[0]
    later = dt.datetime.now() + dt.timedelta(days=4)
    assert {o.title for o in net_backup.stale_devices(later)} == {"Link1", "Router-1"}
    assert net_backup.stale_devices() == []

    db.get(GarageMapObject, hot.id).backup_checked_at = dt.datetime.now() - dt.timedelta(days=5)
    db.commit()
    _admin(db, client)
    page = client.get("/dashboard").get_data(as_text=True)
    assert "Копия настроек «Router-1» ни разу не снялась" in page


def test_run_ssh_passes_password_via_askpass(app, tmp_path):
    """Пароль уходит ssh только через SSH_ASKPASS, файл askpass потом удаляется."""
    fake = tmp_path / "ssh"
    fake.write_text('#!/bin/sh\n[ "$SSH_ASKPASS_REQUIRE" = force ] || exit 3\n"$SSH_ASKPASS" "Password:"\n')
    fake.chmod(0o700)
    with app.app_context():
        assert net_backup.run_ssh([str(fake)], password="s3cret") == b"s3cret\n"
        assert not [n for n in os.listdir(net_backup.key_dir()) if n.startswith("askpass-")]
        fail = tmp_path / "fail"
        fail.write_text("#!/bin/sh\necho 'root@192.168.2.1: Permission denied (publickey).' >&2\nexit 255\n")
        fail.chmod(0o700)
        with pytest.raises(net_backup.NetBackupError, match="не пустило"):
            net_backup.run_ssh([str(fail)])
