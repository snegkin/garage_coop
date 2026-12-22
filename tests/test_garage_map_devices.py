"""Связь схемы территории с устройствами: клиент DVRIP (app/dvrip.py) против
поддельной камеры и маршруты карточки (app/garage_map_devices.py)."""
import json
import socket
import struct
import threading

import pytest

from app import dvrip
from app.bank_api import crypto
from app.models import AuditLog, DvrCamera, DvrRecorder, GarageMapObject, RoleEnum

from tests.conftest import login, make_user

HEADER = struct.Struct("<BB2xII2xHI")


class FakeCamera:
    """Камера Xiongmai в миниатюре: вход, SystemInfo, NetCommon/NetDHCP,
    время, перезагрузка, смена пароля. Принимает соединения в потоке."""

    def __init__(self, password="", host="127.0.0.1"):
        self.password_hash = dvrip.sofia_hash(password)
        self.common = {"HostIP": dvrip.ip_to_hex("192.168.2.244"), "Submask": dvrip.ip_to_hex("255.255.255.0"),
                       "GateWay": dvrip.ip_to_hex("192.168.2.1"), "MAC": "00:12:33:69:cc:78", "HostName": "cam4"}
        self.dhcp = [{"Enable": False, "Interface": "eth0"}, {"Enable": False, "Interface": "eth1"}]
        # сервисные настройки — как у камеры IPC_GK7205V200 Восхода (14.12.2026)
        self.configs = {
            "NetWork.NetNTP": {"Enable": False, "NtpServerList": [{"Port": 123, "Server": "time.windows.com"},
                                                                  {"Port": 123, "Server": "0.pool.ntp.org"}],
                               "Server": {"Address": "0x00000000", "Anonymity": False, "Name": "NTP", "Password": "",
                                          "Port": 123, "UserName": ""}, "TimeZone": 14, "UpdatePeriod": 60},
            "System.TimeZone": {"timeMin": -180},
            "AVEnc.VideoWidget": [{
                "ChannelTitle": {"Name": "cam 4", "SerialNo": "20081125"},
                "ChannelTitleAttribute": {"BackColor": "0x80000000", "EncodeBlend": True, "PreviewBlend": True,
                                          "RelativePos": [134, 7856, 255, 24]},
                "CoversNum": 0,
                "TimeTitleAttribute": {"BackColor": "0x80000000", "EncodeBlend": True, "PreviewBlend": True,
                                       "RelativePos": [5166, 512, 255, 24]},
            }],
            "General.Location": {"DSTRule": "Off", "DateFormat": "YYMMDD", "DateSeparator": "-", "TimeFormat": "24",
                                 "VideoFormat": "PAL"},
            "General.AutoMaintain": {"AutoDeleteFilesDays": 0, "AutoRebootDay": "Friday", "AutoRebootHour": 1},
        }
        self.titles = ["cam 4"]
        self.device_clock = "2026-12-14 08:04:13"
        self.writes = []
        self.time = None
        self.rebooted = False
        self.server = socket.socket()
        self.server.bind((host, 0))
        self.server.listen(5)
        self.port = self.server.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _recv(self, conn, n):
        buf = b""
        while len(buf) < n:
            chunk = conn.recv(n - len(buf))
            if not chunk:
                return None
            buf += chunk
        return buf

    def _handle(self, conn):
        with conn:
            while True:
                head = self._recv(conn, HEADER.size)
                if head is None:
                    return
                _h, _v, _sess, seq, msg, length = HEADER.unpack(head)
                req = json.loads(self._recv(conn, length)[:-2])
                reply = self._answer(msg, req)
                body = json.dumps(reply).encode() + b"\x0a\x00"
                conn.sendall(HEADER.pack(0xFF, 1, 0x1234, seq, msg + 1, len(body)) + body)

    def _answer(self, msg, req):
        name = req.get("Name")
        if msg == dvrip.MSG_LOGIN:
            ok = req["PassWord"] == self.password_hash
            return {"Ret": 100 if ok else 106, "SessionID": "0x00001234", "AliveInterval": 20}
        if msg == dvrip.MSG_LOGOUT:
            return {"Ret": 100}
        if msg == dvrip.MSG_SYSINFO:
            return {"Ret": 100, "Name": name, name: {"HardWare": "IPC_XM530", "SoftWareVersion": "V5.00.R02", "SerialNo": "abc"}}
        if msg == dvrip.MSG_CONFIG_GET:
            value = {"NetWork.NetCommon": self.common, "NetWork.NetDHCP": self.dhcp, **self.configs}.get(name)
            if value is None:
                return {"Ret": 607}  # как у прошивки: такой настройки нет
            return {"Ret": 100, "Name": name, name: value}
        if msg == dvrip.MSG_CONFIG_SET:
            self.writes.append(name)
            if name == "NetWork.NetCommon":
                self.common = req[name]
            elif name == "NetWork.NetDHCP":
                self.dhcp = req[name]
            elif name in self.configs:
                self.configs[name] = req[name]
            else:
                return {"Ret": 607}
            return {"Ret": 100}
        if msg == dvrip.MSG_CHANNEL_TITLE_GET:
            return {"Ret": 100, "Name": name, name: self.titles}
        if msg == dvrip.MSG_CHANNEL_TITLE_SET:
            self.writes.append("ChannelTitle")
            self.titles = req[name]
            return {"Ret": 100}
        if msg == dvrip.MSG_TIME_QUERY:
            return {"Ret": 100, "Name": name, name: self.device_clock}
        if msg == dvrip.MSG_OP:
            if name == "OPTimeSetting":
                self.time = req[name]
            elif name == "OPMachine":
                self.rebooted = req[name] == {"Action": "Reboot"}
            return {"Ret": 100}
        if msg == dvrip.MSG_PASSWORD:
            if req["PassWord"] != self.password_hash:
                return {"Ret": 203}
            self.password_hash = req["NewPassWord"]
            return {"Ret": 100}
        return {"Ret": 102}

    def close(self):
        self.server.close()


@pytest.fixture
def camera():
    cam = FakeCamera()
    yield cam
    cam.close()


def test_ip_hex_roundtrip_and_hash():
    assert dvrip.ip_to_hex("192.168.2.244") == "0xF402A8C0"
    assert dvrip.hex_to_ip("0xF402A8C0") == "192.168.2.244"
    assert dvrip.sofia_hash("") == "tlJwpbo6"  # известный хеш пустого пароля Xiongmai


def test_client_reads_and_switches_to_dhcp(camera):
    with dvrip.DvripClient("127.0.0.1", camera.port) as dev:
        assert dev.system_info()["HardWare"] == "IPC_XM530"
        net = dev.network()
        assert (net["ip"], net["mask"], net["gateway"], net["dhcp"]) == ("192.168.2.244", "255.255.255.0", "192.168.2.1", False)
        dev.set_network(True)
    assert camera.dhcp[0] == {"Enable": True, "Interface": "eth0"} and camera.dhcp[1]["Enable"] is False

    with pytest.raises(dvrip.DvripError, match="неверный логин"):
        with dvrip.DvripClient("127.0.0.1", camera.port, password="wrong"):
            pass


def _setup(db, client, app, camera, **fields):
    app.config["GARAGE_MAP_LAN_SUBNETS"] = "127.0.0.0/8"
    obj = GarageMapObject(kind="camera", x=1, y=1, title="cam4", ip_address="127.0.0.1/8",
                          device_username="admin", device_port=camera.port, **fields)
    db.add(obj)
    make_user(db, "dev_board", "pass12345", role=RoleEnum.BOARD)
    db.commit()
    login(client, "dev_board", "pass12345")
    return obj


def test_device_card_and_network_change(db, client, app, camera):
    obj = _setup(db, client, app, camera)
    html = client.get(f"/garages/map/object/{obj.id}/device").get_data(as_text=True)
    assert "IPC_XM530" in html and "192.168.2.244" in html and "статический" in html

    resp = client.post(f"/garages/map/object/{obj.id}/device/network", data={"dhcp": "0", "ip": "127.0.0.1",
                                                                            "mask": "255.0.0.0", "gateway": "127.0.0.254"})
    assert resp.get_json()["ok"]
    assert camera.common["HostIP"] == dvrip.ip_to_hex("127.0.0.1") and camera.dhcp[0]["Enable"] is False
    resp = client.post(f"/garages/map/object/{obj.id}/device/network", data={"dhcp": "1"})
    assert resp.get_json()["ok"] and camera.dhcp[0]["Enable"] is True
    assert db.query(AuditLog).filter(AuditLog.action == "garage_map.device_change").count() == 2

    bad = client.post(f"/garages/map/object/{obj.id}/device/network", data={"dhcp": "0", "ip": "1.2.3", "mask": "x"})
    assert bad.status_code == 400


def test_device_time_reboot_password_and_credentials(db, client, app, camera):
    obj = _setup(db, client, app, camera)
    assert client.post(f"/garages/map/object/{obj.id}/device/time").get_json()["ok"] and camera.time
    assert client.post(f"/garages/map/object/{obj.id}/device/reboot").get_json()["ok"] and camera.rebooted

    short = client.post(f"/garages/map/object/{obj.id}/device/password", data={"new_password": "123", "new_password2": "123"})
    assert short.status_code == 400
    ok = client.post(f"/garages/map/object/{obj.id}/device/password",
                     data={"new_password": "s3cret!", "new_password2": "s3cret!"})
    assert ok.get_json()["ok"]
    db.expire_all()
    assert crypto.decrypt(db.get(GarageMapObject, obj.id).device_password_encrypted) == "s3cret!"
    assert camera.password_hash == dvrip.sofia_hash("s3cret!")

    # смена сохранённого доступа: password_set=0 пароль не трогает, =1 — заменяет
    client.post(f"/garages/map/object/{obj.id}/device/credentials", data={"username": "op", "port": "", "password_set": "0"})
    db.expire_all()
    saved = db.get(GarageMapObject, obj.id)
    assert saved.device_username == "op" and saved.device_port is None and crypto.decrypt(saved.device_password_encrypted) == "s3cret!"
    assert client.post(f"/garages/map/object/{obj.id}/device/credentials", data={"port": "99999"}).status_code == 400


def test_device_unreachable_without_lan(db, client, app, camera):
    obj = _setup(db, client, app, camera)
    app.config["GARAGE_MAP_LAN_SUBNETS"] = ""
    assert "нужен VPN" in client.get(f"/garages/map/object/{obj.id}/device").get_data(as_text=True)
    assert client.post(f"/garages/map/object/{obj.id}/device/reboot").status_code == 400
    assert client.get("/garages/map/net-status").get_json() == {"ok": True, "enabled": False, "status": {}}


def test_net_status_pings_only_lan_objects(db, client, app, camera, monkeypatch):
    obj = _setup(db, client, app, camera)
    outside = GarageMapObject(kind="wifi", x=1, y=1, ip_address="192.168.1.1/24")
    db.add(outside)
    db.commit()
    from app import garage_map_devices
    monkeypatch.setattr(garage_map_devices, "_ping", lambda ip: ip == "127.0.0.1")
    res = client.get("/garages/map/net-status").get_json()
    assert res["enabled"] and res["status"] == {str(obj.id): True}


def test_device_card_shows_service_settings(db, client, app, camera):
    obj = _setup(db, client, app, camera)
    html = client.get(f"/garages/map/object/{obj.id}/device").get_data(as_text=True)
    assert 'value="cam4"' in html  # имя в сети
    assert 'value="cam 4"' in html and "Надпись на видео" in html
    assert '<option value="180" selected>UTC+3</option>' in html
    assert 'value="NTP"' in html and "Автоперезагрузка · по пятницам в 1:00" in html
    assert "отстаёт на" in html  # часы фейка стоят на 08:04 14.12.2026


def test_device_settings_write_only_changes(db, client, app, camera):
    obj = _setup(db, client, app, camera)
    url = f"/garages/map/object/{obj.id}/device/settings"

    same = client.post(url, data={"section": "name", "hostname": "cam4", "title_0": "cam 4"}).get_json()
    assert same["ok"] and camera.writes == []

    res = client.post(url, data={"section": "name", "hostname": "cam-nansena", "title_0": "Нансена-проезд"}).get_json()
    assert res["ok"]
    assert camera.common["HostName"] == "cam-nansena" and camera.titles == ["Нансена-проезд"]
    assert camera.configs["AVEnc.VideoWidget"][0]["ChannelTitle"] == {"Name": "Нансена-проезд", "SerialNo": "20081125"}
    assert client.post(url, data={"section": "name", "hostname": "кам 4"}).status_code == 400

    camera.writes.clear()
    res = client.post(url, data={"section": "time", "tz": "240", "ntp_enable": "1", "ntp_server": "ru.pool.ntp.org",
                                 "ntp_period": "1440"}).get_json()
    assert res["ok"]
    assert camera.configs["System.TimeZone"] == {"timeMin": -240}
    ntp = camera.configs["NetWork.NetNTP"]
    assert ntp["Enable"] is True and ntp["Server"]["Name"] == "ru.pool.ntp.org" and ntp["UpdatePeriod"] == 1440
    assert ntp["NtpServerList"][0]["Server"] == "ru.pool.ntp.org" and ntp["Server"]["Port"] == 123
    assert client.post(url, data={"section": "time", "tz": "240", "ntp_enable": "1", "ntp_server": "bad server!",
                                  "ntp_period": "60"}).status_code == 400

    res = client.post(url, data={"section": "overlay", "osd_title": "1", "date_format": "DDMMYY", "time_format": "24"}).get_json()
    assert res["ok"]
    widget = camera.configs["AVEnc.VideoWidget"][0]
    assert widget["TimeTitleAttribute"]["EncodeBlend"] is False and widget["TimeTitleAttribute"]["RelativePos"] == [5166, 512, 255, 24]
    assert widget["ChannelTitleAttribute"]["EncodeBlend"] is True
    assert camera.configs["General.Location"]["DateFormat"] == "DDMMYY"
    assert camera.configs["General.Location"]["VideoFormat"] == "PAL"  # остальное не трогаем

    res = client.post(url, data={"section": "maintain", "reboot_day": "Everyday", "reboot_hour": "4"}).get_json()
    assert res["ok"] and camera.configs["General.AutoMaintain"]["AutoRebootDay"] == "Everyday"
    assert camera.configs["General.AutoMaintain"]["AutoRebootHour"] == 4
    assert client.post(url, data={"section": "maintain", "reboot_day": "Someday", "reboot_hour": "4"}).status_code == 400

    audit = [a.summary for a in db.query(AuditLog).filter(AuditLog.action == "garage_map.device_change")]
    assert len(audit) == 4 and any("UTC+4" in a for a in audit)


def test_set_time_uses_device_timezone(camera):
    import datetime as dt
    with dvrip.DvripClient("127.0.0.1", camera.port, "admin", "") as dev:
        dev.set_time()
    sent = dt.datetime.strptime(camera.time, "%Y-%m-%d %H:%M:%S")
    expected = dt.datetime.now(dt.UTC).replace(tzinfo=None) + dt.timedelta(hours=3)
    assert abs((sent - expected).total_seconds()) < 5


def test_credentials_from_surveillance_recorder(db, client, app):
    """Доступ в объекте схемы не задан — берётся у регистратора видеонаблюдения
    с тем же адресом, а для камеры — из канала регистратора."""
    dvr = FakeCamera(password="dvrpass")
    cam = FakeCamera(password="campass", host="127.0.0.2")
    try:
        dvr.configs["NetWork.RemoteDeviceV3"] = [
            {"Decoder": None},
            {"Decoder": [{"IPAddress": "127.0.0.2", "UserName": "admin", "PassWord": "campass", "Port": 34567}]},
        ]
        app.config["GARAGE_MAP_LAN_SUBNETS"] = "127.0.0.0/8"
        db.add(DvrRecorder(name="Регистратор-4", host="127.0.0.1", port=554, username="admin",
                           password_encrypted=crypto.encrypt("dvrpass")))
        dvr_obj = GarageMapObject(kind="dvr", x=1, y=1, title="DVR", ip_address="127.0.0.1/8", device_port=dvr.port)
        cam_obj = GarageMapObject(kind="camera", x=1, y=1, title="cam", ip_address="127.0.0.2/8", device_port=cam.port)
        db.add_all([dvr_obj, cam_obj])
        make_user(db, "dev_board", "pass12345", role=RoleEnum.BOARD)
        db.commit()
        login(client, "dev_board", "pass12345")

        html = client.get(f"/garages/map/object/{dvr_obj.id}/device").get_data(as_text=True)
        assert "IPC_XM530" in html and "из настроек видеонаблюдения" in html

        from app import dvr_device
        dvr_device.DEFAULT_PORT, saved = dvr.port, dvr_device.DEFAULT_PORT
        try:
            html = client.get(f"/garages/map/object/{cam_obj.id}/device").get_data(as_text=True)
        finally:
            dvr_device.DEFAULT_PORT = saved
        assert "IPC_XM530" in html and "как у канала 2 регистратора" in html
    finally:
        dvr.close()
        cam.close()


def test_surveillance_menu_opens_recorder_and_camera_devices(db, client, app, monkeypatch):
    """Меню «⋮» видеонаблюдения: регистратор — по адресу и паролю из своих
    настроек, камера — по адресу и доступу из канала регистратора."""
    from app import dvr_device
    from app.models import DvrCamera
    dvr = FakeCamera(password="dvrpass")
    cam = FakeCamera(password="campass", host="127.0.0.2")
    try:
        dvr.configs["NetWork.RemoteDeviceV3"] = [
            {"Decoder": [{"IPAddress": "127.0.0.2", "UserName": "admin", "PassWord": "campass", "Port": cam.port}]},
            {"Decoder": None},
        ]
        monkeypatch.setattr(dvr_device, "DEFAULT_PORT", dvr.port)
        rec = DvrRecorder(name="Регистратор-4", host="127.0.0.1", port=554, username="admin",
                          password_encrypted=crypto.encrypt("dvrpass"))
        db.add(rec)
        db.flush()
        cam1 = DvrCamera(recorder_id=rec.id, label="Камера 1", channel=1, stream=0)
        cam2 = DvrCamera(recorder_id=rec.id, label="Камера 2", channel=2, stream=0)
        db.add_all([cam1, cam2])
        make_user(db, "dev_admin", "pass12345", role=RoleEnum.BOARD, is_admin=True)
        db.commit()
        login(client, "dev_admin", "pass12345")

        page = client.get("/surveillance/").get_data(as_text=True)
        assert f"/surveillance/recorders/{rec.id}/device" in page and f"/surveillance/cameras/{cam1.id}/device" in page

        html = client.get(f"/surveillance/recorders/{rec.id}/device").get_data(as_text=True)
        assert "IPC_XM530" in html and f"/surveillance/recorders/{rec.id}/device/settings" in html

        html = client.get(f"/surveillance/cameras/{cam1.id}/device").get_data(as_text=True)
        assert "IPC_XM530" in html and "как у канала 1" in html
        assert "нет IP-камеры" in client.get(f"/surveillance/cameras/{cam2.id}/device").get_data(as_text=True)

        res = client.post(f"/surveillance/cameras/{cam1.id}/device/settings",
                          data={"section": "maintain", "reboot_day": "Everyday", "reboot_hour": "3"}).get_json()
        assert res["ok"] and cam.configs["General.AutoMaintain"]["AutoRebootDay"] == "Everyday"
        assert dvr.configs["General.AutoMaintain"]["AutoRebootDay"] == "Friday"  # регистратор не тронут

        # смена пароля регистратора сохраняется и в настройках видеонаблюдения
        res = client.post(f"/surveillance/recorders/{rec.id}/device/password",
                          data={"new_password": "newpass1", "new_password2": "newpass1"}).get_json()
        assert res["ok"]
        db.expire_all()
        assert crypto.decrypt(db.get(DvrRecorder, rec.id).password_encrypted) == "newpass1"
        assert db.query(AuditLog).filter(AuditLog.action == "surveillance.device_change").count() == 2
        assert client.post(f"/surveillance/recorders/{rec.id}/device/format-disk").status_code == 404
    finally:
        dvr.close()
        cam.close()


# --- пароль камеры и канал регистратора

@pytest.fixture
def recorder(db, monkeypatch, camera):
    """Регистратор на соседнем адресе: канал 1 пуст, канал 2 подключает camera."""
    from app import dvr_device
    rec = FakeCamera(password="rec-pass", host="127.0.0.2")
    rec.configs["NetWork.RemoteDeviceV3"] = [
        {"ConnType": "SINGLE", "Decoder": None, "Enable": False},
        {"ConnType": "SINGLE", "Enable": True, "TourIntv": 10, "Decoder": [
            {"IPAddress": "127.0.0.1", "PassWord": "", "Port": camera.port, "UserName": "admin", "StreamType": "MAIN"}]},
    ]
    rec.configs["NetWork.ChnStatus"] = [{"Status": "NoConfig"}, {"Status": "Connected"}]
    monkeypatch.setattr(dvr_device, "DEFAULT_PORT", rec.port)
    monkeypatch.setattr(dvr_device, "CHANNEL_WAIT", 0)
    row = DvrRecorder(name="149", host="127.0.0.2", username="admin", password_encrypted=crypto.encrypt("rec-pass"))
    db.add(row)
    db.flush()
    db.add(DvrCamera(recorder_id=row.id, label="Выезд", channel=2))
    make_user(db, "dvr_admin", "pass12345", role=RoleEnum.BOARD, is_admin=True)
    db.commit()
    rec.row_id, rec.cam_id = row.id, db.query(DvrCamera).one().id
    yield rec
    rec.close()


def _channel_password(rec):
    return rec.configs["NetWork.RemoteDeviceV3"][1]["Decoder"][0]["PassWord"]


def test_camera_password_goes_to_recorder_channel(db, client, camera, recorder):
    login(client, "dvr_admin", "pass12345")
    url = f"/surveillance/cameras/{recorder.cam_id}/device"
    res = client.post(f"{url}/password", data={"new_password": "s3cret!", "new_password2": "s3cret!"}).get_json()
    assert res["ok"] and "канал 2" in res["message"] and "ещё не подключился" not in res["message"]
    assert camera.password_hash == dvrip.sofia_hash("s3cret!") and _channel_password(recorder) == "s3cret!"
    channels = recorder.configs["NetWork.RemoteDeviceV3"]
    assert channels[0] == {"ConnType": "SINGLE", "Decoder": None, "Enable": False}  # остальное как было
    assert channels[1]["TourIntv"] == 10 and channels[1]["Decoder"][0]["StreamType"] == "MAIN"
    assert "IPC_XM530" in client.get(url).get_data(as_text=True)  # карточка входит уже с новым паролем
    entry = db.query(AuditLog).filter(AuditLog.action == "surveillance.device_change").one()
    assert "s3cret!" not in entry.summary


def test_camera_password_rolled_back_when_recorder_fails(db, client, camera, recorder, monkeypatch):
    from app import dvr_device
    login(client, "dvr_admin", "pass12345")

    def fail(*_a):
        raise dvrip.DvripError("нет прав")
    monkeypatch.setattr(dvr_device, "set_channel_access", fail)
    resp = client.post(f"/surveillance/cameras/{recorder.cam_id}/device/password",
                       data={"new_password": "s3cret!", "new_password2": "s3cret!"})
    assert resp.status_code == 502 and "оставлен прежний" in resp.get_json()["error"]
    assert camera.password_hash == dvrip.sofia_hash("") and _channel_password(recorder) == ""


def test_channel_password_after_change_on_camera(db, client, camera, recorder):
    """Пароль на камере сменили раньше: карточка не открывается, но
    предлагает записать его в регистратор."""
    camera.password_hash = dvrip.sofia_hash("already")
    login(client, "dvr_admin", "pass12345")
    url = f"/surveillance/cameras/{recorder.cam_id}/device"
    assert "camera_password" in client.get(url).get_data(as_text=True)
    assert client.post(f"{url}/channel", data={"camera_password": "wrong"}).status_code == 502
    assert _channel_password(recorder) == ""  # неверный пароль в регистратор не попал
    recorder.configs["NetWork.ChnStatus"][1]["Status"] = "Offline"
    res = client.post(f"{url}/channel", data={"camera_password": "already"}).get_json()
    assert res["ok"] and "ещё не подключился" in res["message"] and _channel_password(recorder) == "already"
    assert "IPC_XM530" in client.get(url).get_data(as_text=True)
    # у самого регистратора такого действия нет
    assert client.post(f"/surveillance/recorders/{recorder.row_id}/device/channel", data={"camera_password": "x"}).status_code == 400


def test_recorder_card_sets_camera_access(db, client, camera, recorder):
    """Доступ к камере из карточки регистратора: меняется и на камере."""
    obj = GarageMapObject(kind="camera", x=1, y=1, title="cam", ip_address="127.0.0.1/8", device_username="admin",
                          device_password_encrypted=crypto.encrypt("old-map"))
    db.add(obj)
    db.commit()
    login(client, "dvr_admin", "pass12345")
    url = f"/surveillance/recorders/{recorder.row_id}/device"
    html = client.get(url).get_data(as_text=True)
    assert "Доступ к камерам" in html and "127.0.0.1" in html and "без пароля" in html

    def save(password, username="admin", channel=1):
        return client.post(f"{url}/camera", data={"channel": channel, "camera_username": username, "camera_password": password})

    assert save("123").status_code == 400  # короткий: на камере менять нельзя
    assert save("x" * 8, username="other").status_code == 400
    assert save("x" * 8, channel=0).status_code == 400  # пустой канал
    assert camera.password_hash == dvrip.sofia_hash("") and _channel_password(recorder) == ""

    res = save("s3cret!").get_json()  # камера пускала с прежним — меняем и на ней
    assert res["ok"] and "Пароль на камере изменён" in res["message"]
    assert camera.password_hash == dvrip.sofia_hash("s3cret!") and _channel_password(recorder) == "s3cret!"
    db.expire_all()
    assert crypto.decrypt(db.get(GarageMapObject, obj.id).device_password_encrypted) == "s3cret!"  # и на схеме
    assert "s3cret!" not in client.get(url).get_data(as_text=True)

    camera.password_hash = dvrip.sofia_hash("by-hand")  # сменили в обход сайта
    assert save("neither1").status_code == 400 and _channel_password(recorder) == "s3cret!"
    res = save("by-hand").get_json()
    assert res["ok"] and "изменён" not in res["message"] and _channel_password(recorder) == "by-hand"

    recorder.configs["NetWork.RemoteDeviceV3"][1]["Decoder"][0]["Port"] = 1  # камера недоступна
    assert save("another1").status_code == 502 and _channel_password(recorder) == "by-hand"



def test_recorder_password_updates_map_object(db, client, app, recorder):
    app.config["GARAGE_MAP_LAN_SUBNETS"] = "127.0.0.0/8"
    obj = GarageMapObject(kind="dvr", x=1, y=1, title="рег", ip_address="127.0.0.2/8", device_port=recorder.port)
    db.add(obj)
    db.commit()
    login(client, "dvr_admin", "pass12345")
    assert "Доступ к камерам" in client.get(f"/garages/map/object/{obj.id}/device").get_data(as_text=True)
    res = client.post(f"/garages/map/object/{obj.id}/device/password", data={"new_password": "new-rec", "new_password2": "new-rec"})
    assert res.get_json()["ok"] and recorder.password_hash == dvrip.sofia_hash("new-rec")
    db.expire_all()
    assert crypto.decrypt(db.get(DvrRecorder, recorder.row_id).password_encrypted) == "new-rec"  # кадры снимаются дальше
