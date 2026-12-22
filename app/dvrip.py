"""
Минимальный клиент протокола DVRIP (Xiongmai / XMEye, «Sofia»): IP-камеры и
регистраторы этого производителя настраиваются по TCP-порту 34567.

Используется схемой территории (app/garage_map_devices.py) для чтения и смены
сетевых настроек камер, имени, надписей на видео, времени/NTP, пароля,
автоперезагрузки и перезагрузки, и выгрузкой видео из
архива регистратора (app/dvr_video.py): поиск записей и скачивание отрезка. Формат сверен с
открытой библиотекой python-dvr (OpenIPC): пакет = 20-байтный заголовок
struct "BB2xII2xHI" (0xFF, версия, сессия, номер пакета, код сообщения,
длина) + JSON + b"\\x0a\\x00"; пароль передаётся «sofia-хешем» MD5.
IP-адреса в настройках — "0x%08X" от 4 байт адреса в порядке хоста
(little-endian), так их хранит прошивка.
"""
import datetime as dt
import hashlib
import ipaddress
import json
import socket
import struct
import time

DEFAULT_PORT = 34567
OK_CODES = (100, 515)
AUTH_CODES = (106, 203)  # неверный логин или пароль
HEADER = struct.Struct("<BB2xII2xHI")

MSG_LOGIN = 1000
MSG_LOGOUT = 1001
MSG_KEEPALIVE = 1006
MSG_SYSINFO = 1020
MSG_CONFIG_SET = 1040
MSG_CONFIG_GET = 1042
MSG_OP = 1450  # OPMachine, OPTimeSetting
MSG_PASSWORD = 1488
MSG_CHANNEL_TITLE_SET = 1046
MSG_CHANNEL_TITLE_GET = 1048
MSG_TIME_QUERY = 1452      # OPTimeQuery — текущее время устройства
MSG_PLAYBACK = 1420        # OPPlayBack: DownloadStart/DownloadStop — по управляющему соединению
MSG_PLAYBACK_CLAIM = 1424  # второе соединение «присоединяется» к сессии как канал данных
MSG_PLAYBACK_DATA = 1426   # пакеты данных; пустой — конец выгрузки
MSG_FILE_QUERY = 1440      # OPFileQuery — список записей канала за интервал
FILE_QUERY_PAGE = 64       # больше за раз прошивка не отдаёт
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
KEEPALIVE_SECONDS = 10
DATE_FORMATS = ("YYMMDD", "MMDDYY", "DDMMYY")
TIME_FORMATS = ("24", "12")
REBOOT_DAYS = ("Never", "Everyday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")

ERRORS = {
    101: "неизвестная ошибка", 102: "не поддерживается", 103: "неверный запрос", 104: "пользователь уже вошёл",
    105: "пользователь не вошёл", 106: "неверный логин или пароль", 107: "нет прав", 203: "неверный пароль",
    205: "пользователь заблокирован",
}


class DvripError(Exception):
    pass


def sofia_hash(password: str) -> str:
    digest = hashlib.md5(password.encode("utf-8")).digest()
    chars = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
    return "".join(chars[(a + b) % 62] for a, b in zip(digest[::2], digest[1::2]))


def ip_to_hex(ip: str) -> str:
    return "0x%08X" % struct.unpack("<I", ipaddress.IPv4Address(ip).packed)[0]


def hex_to_ip(value: str) -> str:
    return str(ipaddress.IPv4Address(struct.pack("<I", int(value, 16))))


class DvripClient:
    def __init__(self, host: str, port: int = DEFAULT_PORT, username: str = "admin", password: str = "",
                 timeout: float = 5.0):
        self.host, self.port, self.username, self.password = host, port, username, password
        self.timeout = timeout
        self.sock: socket.socket | None = None
        self.session = 0
        self.sequence = 0

    # --- транспорт
    def _recv_exact(self, length: int) -> bytes:
        buf = bytearray()
        while len(buf) < length:
            chunk = self.sock.recv(length - len(buf))
            if not chunk:
                raise DvripError("устройство закрыло соединение")
            buf.extend(chunk)
        return bytes(buf)

    def _send(self, msg_id: int, payload: dict) -> dict:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        packet = HEADER.pack(0xFF, 0, self.session, self.sequence, msg_id, len(body) + 2) + body + b"\x0a\x00"
        self.sequence += 1
        try:
            self.sock.sendall(packet)
            _head, _ver, session, _seq, _msg, length = HEADER.unpack(self._recv_exact(HEADER.size))
            data = self._recv_exact(length)
        except (OSError, struct.error) as exc:
            raise DvripError(f"нет связи с устройством: {exc}") from exc
        if session:
            self.session = session
        text = data.rstrip(b"\x00").rstrip(b"\x0a").decode("utf-8", errors="replace")
        try:
            return json.loads(text) if text else {}
        except ValueError as exc:
            raise DvripError("устройство прислало непонятный ответ") from exc

    def _check(self, reply: dict, action: str) -> dict:
        ret = reply.get("Ret")
        if ret not in OK_CODES:
            raise DvripError(f"{action}: {ERRORS.get(ret, f'код {ret}')}")
        return reply

    # --- сессия
    def __enter__(self):
        self.login()
        return self

    def __exit__(self, *exc):
        self.close()

    def login(self):
        try:
            self.sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        except OSError as exc:
            raise DvripError(f"нет связи с {self.host}:{self.port}: {exc}") from exc
        self.sock.settimeout(self.timeout)
        reply = self._send(MSG_LOGIN, {
            "EncryptType": "MD5", "LoginType": "DVRIP-Web",
            "PassWord": sofia_hash(self.password), "UserName": self.username,
        })
        try:
            self._check(reply, "вход")
        except DvripError as exc:
            exc.auth = reply.get("Ret") in AUTH_CODES  # отказ во входе, а не обрыв связи
            raise
        if reply.get("SessionID"):
            self.session = int(str(reply["SessionID"]), 16)

    def close(self):
        if self.sock is None:
            return
        try:
            self._send(MSG_LOGOUT, {"Name": "", "SessionID": self._sid()})
        except DvripError:
            pass
        try:
            self.sock.close()
        finally:
            self.sock = None

    def _sid(self) -> str:
        return "0x%08X" % self.session

    # --- запросы
    def get(self, name: str, msg_id: int = MSG_CONFIG_GET):
        reply = self._check(self._send(msg_id, {"Name": name, "SessionID": self._sid()}), f"чтение {name}")
        return reply.get(name)

    def set(self, name: str, value, msg_id: int = MSG_CONFIG_SET):
        return self._check(
            self._send(msg_id, {"Name": name, "SessionID": self._sid(), name: value}), f"запись {name}",
        )

    def system_info(self) -> dict:
        return self.get("SystemInfo", MSG_SYSINFO) or {}

    def network(self) -> dict:
        """Сетевые настройки: ip, mask, gateway, dhcp (bool), mac, hostname."""
        common = self.get("NetWork.NetCommon") or {}
        dhcp = self.get("NetWork.NetDHCP") or []
        eth = next((d for d in dhcp if d.get("Interface") == "eth0"), dhcp[0] if dhcp else {})
        return {
            "ip": hex_to_ip(common["HostIP"]) if common.get("HostIP") else None,
            "mask": hex_to_ip(common["Submask"]) if common.get("Submask") else None,
            "gateway": hex_to_ip(common["GateWay"]) if common.get("GateWay") else None,
            "mac": common.get("MAC"), "hostname": common.get("HostName"),
            "dhcp": bool(eth.get("Enable")), "_common": common, "_dhcp": dhcp,
        }

    def set_network(self, dhcp: bool, ip: str | None = None, mask: str | None = None, gateway: str | None = None):
        """Статический адрес пишется до включения/выключения DHCP: если DHCP
        не выдаст адрес, камера останется на прежнем статическом."""
        current = self.network()
        if ip:
            common = dict(current["_common"])
            common["HostIP"] = ip_to_hex(ip)
            if mask:
                common["Submask"] = ip_to_hex(mask)
            if gateway:
                common["GateWay"] = ip_to_hex(gateway)
            self.set("NetWork.NetCommon", common)
        entries = [dict(d) for d in current["_dhcp"]] or [{"Interface": "eth0", "Enable": dhcp}]
        for entry in entries:
            if entry.get("Interface") == "eth0" or len(entries) == 1:
                entry["Enable"] = dhcp
        self.set("NetWork.NetDHCP", entries)

    def set_time(self, when: dt.datetime | None = None):
        """Без when — текущее время в часовом поясе самого устройства
        (System.TimeZone), а не сервера: у сервера пояс может быть другим."""
        if when is None:
            offset = self.tz_offset_minutes()
            when = (dt.datetime.now(dt.UTC).replace(tzinfo=None) + dt.timedelta(minutes=offset)
                    if offset is not None else dt.datetime.now())
        self.set("OPTimeSetting", when.strftime("%Y-%m-%d %H:%M:%S"), MSG_OP)

    def reboot(self):
        self.set("OPMachine", {"Action": "Reboot"}, MSG_OP)

    # --- сервисные настройки (формат сверен с регистратором NBD88X09S-KL
    # и камерой IPC_GK7205V200 Восхода 14.12.2026, только чтением)
    def _get_or_none(self, name: str, msg_id: int = MSG_CONFIG_GET):
        """Настройка, которой у этой прошивки может не быть (код 607 и т.п.)."""
        try:
            return self.get(name, msg_id)
        except DvripError:
            return None

    def tz_offset_minutes(self) -> int | None:
        """Смещение от UTC в минутах (+180 — Москва). Прошивка хранит его
        с обратным знаком: System.TimeZone.timeMin = -180."""
        tz = self._get_or_none("System.TimeZone")
        if isinstance(tz, dict) and isinstance(tz.get("timeMin"), int):
            return -tz["timeMin"]
        return None

    def device_time(self) -> dt.datetime | None:
        value = self._get_or_none("OPTimeQuery", MSG_TIME_QUERY)
        try:
            return dt.datetime.strptime(value, TIME_FORMAT)
        except (TypeError, ValueError):
            return None

    def settings(self) -> dict:
        """Сервисные настройки для карточки устройства; то, чего прошивка не
        отдаёт, — None (раздел в карточке не показывается)."""
        common = self._get_or_none("NetWork.NetCommon") or {}
        ntp = self._get_or_none("NetWork.NetNTP")
        widgets = self._get_or_none("AVEnc.VideoWidget")
        widgets = widgets if isinstance(widgets, list) else []
        location = self._get_or_none("General.Location")
        maintain = self._get_or_none("General.AutoMaintain")
        titles = self._get_or_none("ChannelTitle", MSG_CHANNEL_TITLE_GET)
        if not isinstance(titles, list):
            titles = [(w.get("ChannelTitle") or {}).get("Name", "") for w in widgets] or None

        def overlay(key):
            attrs = [w.get(key) for w in widgets if isinstance(w.get(key), dict)]
            return any(a.get("EncodeBlend") or a.get("PreviewBlend") for a in attrs) if attrs else None

        return {
            "hostname": common.get("HostName"),
            "titles": titles,
            "time": self.device_time(),
            "tz_offset": self.tz_offset_minutes(),
            "ntp": {
                "enable": bool(ntp.get("Enable")),
                "server": (ntp.get("Server") or {}).get("Name") or "",
                "period": ntp.get("UpdatePeriod"),
            } if isinstance(ntp, dict) else None,
            "osd_time": overlay("TimeTitleAttribute"),
            "osd_title": overlay("ChannelTitleAttribute"),
            "date_format": location.get("DateFormat") if isinstance(location, dict) else None,
            "time_format": location.get("TimeFormat") if isinstance(location, dict) else None,
            "auto_reboot": {
                "day": maintain.get("AutoRebootDay"), "hour": maintain.get("AutoRebootHour"),
            } if isinstance(maintain, dict) else None,
        }

    def set_hostname(self, name: str):
        common = dict(self.get("NetWork.NetCommon") or {})
        common["HostName"] = name
        self.set("NetWork.NetCommon", common)

    def set_titles(self, titles: list[str]):
        """Названия каналов: у камеры — надпись на видео, у регистратора —
        подписи каналов. Пишутся и в AVEnc.VideoWidget (надпись), и
        командой ChannelTitle (её читает приложение XMEye); прошивке без
        одного из способов хватает другого."""
        widgets = self._get_or_none("AVEnc.VideoWidget")
        written = False
        if isinstance(widgets, list) and widgets:
            widgets = [dict(w) for w in widgets]
            for w, title in zip(widgets, titles):
                w["ChannelTitle"] = dict(w.get("ChannelTitle") or {}, Name=title)
            self.set("AVEnc.VideoWidget", widgets)
            written = True
        reply = self._send(MSG_CHANNEL_TITLE_SET, {"Name": "ChannelTitle", "SessionID": self._sid(),
                                                   "ChannelTitle": list(titles)})
        if reply.get("Ret") not in OK_CODES and not written:
            self._check(reply, "запись названий каналов")

    def set_timezone(self, offset_minutes: int):
        tz = dict(self.get("System.TimeZone") or {})
        tz["timeMin"] = -offset_minutes
        self.set("System.TimeZone", tz)

    def set_ntp(self, enable: bool, server: str, period_minutes: int | None = None):
        ntp = dict(self.get("NetWork.NetNTP") or {})
        ntp["Enable"] = enable
        if server:
            ntp["Server"] = dict(ntp.get("Server") or {}, Name=server, Address="0x00000000")
            if isinstance(ntp.get("NtpServerList"), list) and ntp["NtpServerList"]:
                first = dict(ntp["NtpServerList"][0], Server=server)
                ntp["NtpServerList"] = [first] + [s for s in ntp["NtpServerList"][1:] if s.get("Server") != server]
        if period_minutes:
            ntp["UpdatePeriod"] = period_minutes
        self.set("NetWork.NetNTP", ntp)

    def set_overlay(self, show_time: bool, show_title: bool):
        """Надписи на видео (и в записи, и в живом просмотре): время и название."""
        widgets = [dict(w) for w in (self.get("AVEnc.VideoWidget") or [])]
        for w in widgets:
            for key, on in (("TimeTitleAttribute", show_time), ("ChannelTitleAttribute", show_title)):
                if isinstance(w.get(key), dict):
                    w[key] = dict(w[key], EncodeBlend=on, PreviewBlend=on)
        self.set("AVEnc.VideoWidget", widgets)

    def set_date_format(self, date_format: str, time_format: str):
        location = dict(self.get("General.Location") or {})
        location["DateFormat"], location["TimeFormat"] = date_format, time_format
        self.set("General.Location", location)

    def set_auto_reboot(self, day: str, hour: int):
        maintain = dict(self.get("General.AutoMaintain") or {})
        maintain["AutoRebootDay"], maintain["AutoRebootHour"] = day, hour
        self.set("General.AutoMaintain", maintain)

    def change_password(self, new_password: str):
        reply = self._send(MSG_PASSWORD, {
            "EncryptType": "MD5", "NewPassWord": sofia_hash(new_password), "PassWord": sofia_hash(self.password),
            "SessionID": self._sid(), "UserName": self.username,
        })
        self._check(reply, "смена пароля")
        self.password = new_password

    def keepalive(self):
        self._check(self._send(MSG_KEEPALIVE, {"Name": "KeepAlive", "SessionID": self._sid()}), "проверка связи")

    # --- архив (проверено на NBD88X09S-KL Восхода 12.12.2026)
    def query_files(self, channel: int, begin: dt.datetime, end: dt.datetime) -> list[dict]:
        """Записи канала (с 0: «Камера 1» регистратора — канал 0) за интервал:
        [{"begin", "end", "name", "size_kb"}]. Записи по ~часу на канал;
        прошивка отдаёт не больше 64 за раз — дальше с конца последней."""
        files: list[dict] = []
        start = begin
        while start < end:
            reply = self._send(MSG_FILE_QUERY, {"Name": "OPFileQuery", "SessionID": self._sid(), "OPFileQuery": {
                "BeginTime": start.strftime(TIME_FORMAT), "EndTime": end.strftime(TIME_FORMAT),
                "Channel": channel, "DriverTypeMask": "0x0000FFFF", "Event": "*", "Type": "h264",
                "StreamType": "0x00000000",
            }})
            if reply.get("Ret") == 119:  # записей нет
                break
            self._check(reply, "поиск записей")
            page = reply.get("OPFileQuery") or []
            for item in page:
                files.append({
                    "begin": dt.datetime.strptime(item["BeginTime"], TIME_FORMAT),
                    "end": dt.datetime.strptime(item["EndTime"], TIME_FORMAT),
                    "name": item["FileName"], "size_kb": int(str(item.get("FileLength", "0")), 16),
                })
            if len(page) < FILE_QUERY_PAGE:
                break
            last_end = files[-1]["end"]
            if last_end <= start:
                break
            start = last_end
        return files

    def download(self, channel: int, begin: dt.datetime, end: dt.datetime, out, *,
                 file_name: str | None = None, deadline: float | None = None, progress=None) -> int:
        """Пишет в out (бинарный файл) поток архива за интервал и возвращает
        число байт. Без file_name — по времени (ByTime): прошивка отдаёт блоки
        диска с запасом и не с начала кадра — лишнее отрезает
        dvr_video.extract. С file_name — файл записи целиком (ByName).
        Формат — собственный Xiongmai (см. dvr_video). deadline — time.monotonic(),
        после которого выгрузка прерывается (DvripError); progress(байт) — по ходу.

        Пока идут данные, по управляющему соединению раз в KEEPALIVE_SECONDS
        уходит KeepAlive: без него регистратор Восхода через ~40 с (два
        интервала AliveInterval=20 из ответа на вход) закрывает сессию вместе
        с каналом данных — выгрузка обрывалась на середине (12.12.2026)."""
        if file_name:
            params = {"PlayMode": "ByName", "FileName": file_name}
        else:
            params = {"PlayMode": "ByTime", "FileName": "", "Channel": channel}
        params.update({"StreamType": 0, "Value": 0, "TransMode": "TCP", "IntelligentPlayBack": False})
        request = {"Action": "", "Parameter": params,
                   "StartTime": begin.strftime(TIME_FORMAT), "EndTime": end.strftime(TIME_FORMAT)}

        data = DvripClient(self.host, self.port, self.username, self.password, self.timeout)
        try:
            data.sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
            data.sock.settimeout(self.timeout)
        except OSError as exc:
            raise DvripError(f"нет связи с {self.host}:{self.port}: {exc}") from exc
        data.session = self.session
        try:
            self._check(data._send(MSG_PLAYBACK_CLAIM, {
                "Name": "OPPlayBack", "SessionID": self._sid(), "OPPlayBack": dict(request, Action="Claim"),
            }), "выгрузка записи")
            self._check(self._send(MSG_PLAYBACK, {
                "Name": "OPPlayBack", "SessionID": self._sid(), "OPPlayBack": dict(request, Action="DownloadStart"),
            }), "выгрузка записи")
            total = 0
            next_keepalive = time.monotonic() + KEEPALIVE_SECONDS
            while True:
                now = time.monotonic()
                if deadline is not None and now > deadline:
                    raise DvripError("выгрузка записи не уложилась во время")
                if now >= next_keepalive:
                    self.keepalive()
                    next_keepalive = now + KEEPALIVE_SECONDS
                try:
                    _h, _v, _s, _seq, msg_id, length = HEADER.unpack(data._recv_exact(HEADER.size))
                    body = data._recv_exact(length) if length else b""
                except (OSError, struct.error) as exc:
                    raise DvripError(f"обрыв выгрузки записи: {exc}") from exc
                if msg_id != MSG_PLAYBACK_DATA:
                    continue
                if not body:
                    return total
                out.write(body)
                total += len(body)
                if progress:
                    progress(total)
        finally:
            try:
                data.sock.close()
            except OSError:
                pass
