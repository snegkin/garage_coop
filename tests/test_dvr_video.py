"""Видео из архива регистратора: поиск и выгрузка по DVRIP (app/dvrip.py)
против поддельного регистратора, разбор потока Xiongmai (app/dvr_video.py)."""
import datetime as dt
import io
import json
import socket
import struct
import threading

import pytest

from app import dvr_video, dvrip

HEADER = struct.Struct("<BB2xII2xHI")
T0 = dt.datetime(2026, 12, 12, 22, 45, 0)


# --- поток Xiongmai --------------------------------------------------------

def i_frame(when, payload, codec=0x13, fps=20):
    return (b"\x00\x00\x01\xfc" + bytes([codec, fps]) + b"\x00\x00"
            + struct.pack("<II", dvr_video.encode_time(when), len(payload)) + payload)


def p_frame(payload):
    return b"\x00\x00\x01\xfd" + struct.pack("<I", len(payload)) + payload


def audio(payload, codec=0x0E):
    return b"\x00\x00\x01\xfa" + bytes([codec, 0x02]) + struct.pack("<H", len(payload)) + payload


def gop(when, tag):
    """I-кадр, два P-кадра и звук; tag — метка в данных, чтобы видеть, какие GOP попали."""
    return i_frame(when, b"I" + tag) + p_frame(b"P1" + tag) + audio(b"A" + tag) + p_frame(b"P2" + tag)


def stream(start, count, step=4, tag_from=0):
    return b"".join(gop(start + dt.timedelta(seconds=k * step), b"%03d" % (tag_from + k)) for k in range(count))


def write(tmp_path, data, name="dl.h264"):
    path = tmp_path / name
    path.write_bytes(data)
    return str(path)


def run_extract(path, begin, end):
    v, a = io.BytesIO(), io.BytesIO()
    info = dvr_video.extract(path, begin, end, v, a)
    return info, v.getvalue(), a.getvalue()


def test_time_roundtrip():
    when = dt.datetime(2026, 12, 12, 22, 45, 4)
    assert dvr_video.encode_time(when) == 1796827972  # значение из настоящего файла Восхода
    assert dvr_video.decode_time(1796827972) == when
    assert dvr_video.decode_time(0) is None  # месяц 0 — не время


def test_extract_cuts_by_time_from_keyframe_before_begin(tmp_path):
    path = write(tmp_path, stream(T0, 30))  # 22:45:00 … 22:46:56, I-кадр каждые 4 с
    info, video, sound = run_extract(path, T0 + dt.timedelta(seconds=10), T0 + dt.timedelta(seconds=30))
    # С I-кадра 22:45:08 (последний не позже 22:45:10) по 22:45:28 (следующий — 22:45:32 > конца).
    assert video.startswith(b"I002") and b"I007" in video and b"I008" not in video
    assert b"I001" not in video
    assert sound == b"".join(b"A%03d" % k for k in range(2, 8))
    assert info.video_codec == "hevc" and info.fps == 20 and info.audio_codec == "alaw"
    assert info.segments == [(T0 + dt.timedelta(seconds=10), T0 + dt.timedelta(seconds=28))]


def test_extract_resyncs_after_garbage_and_drops_torn_tail(tmp_path):
    data = b"\x93\x0f\x00\x00\x01\xfd\xff\xff" * 50 + stream(T0, 5)
    data += i_frame(T0 + dt.timedelta(seconds=20), b"I-torn")[:-3]  # блок диска оборвался посреди кадра
    info, video, _ = run_extract(write(tmp_path, data), T0, T0 + dt.timedelta(minutes=5))
    assert video.startswith(b"I000") and b"I004" in video and b"torn" not in video
    assert info.segments == [(T0, T0 + dt.timedelta(seconds=16))]


def test_extract_reports_gap_in_recording(tmp_path):
    # Запись до 22:45:16, потом регистратор выключен до 22:50:00.
    data = stream(T0, 5) + stream(T0 + dt.timedelta(minutes=5), 5, tag_from=100)
    info, video, _ = run_extract(write(tmp_path, data), T0, T0 + dt.timedelta(minutes=6))
    assert b"I004" in video and b"I100" in video
    assert info.segments == [
        (T0, T0 + dt.timedelta(seconds=16)),
        (T0 + dt.timedelta(minutes=5), T0 + dt.timedelta(minutes=5, seconds=16)),
    ]
    assert info.recorded_seconds == 32


def test_extract_nothing_in_range(tmp_path):
    info, video, _ = run_extract(write(tmp_path, stream(T0, 3)), T0 + dt.timedelta(hours=1), T0 + dt.timedelta(hours=2))
    # Все I-кадры раньше начала — последний GOP перед началом не считается записанным временем.
    assert info.recorded_seconds == 0
    empty = write(tmp_path, b"", "empty.h264")
    assert run_extract(empty, T0, T0 + dt.timedelta(hours=1))[0].video_bytes == 0


def test_mp4_command_hevc_with_audio():
    info = dvr_video.Extracted(video_codec="hevc", fps=20, audio_codec="alaw", video_bytes=10, audio_bytes=5)
    cmd = dvr_video.mp4_command(info, "v", "a", "out.mp4")
    assert cmd[cmd.index("-framerate") + 1] == "20"
    assert ["-f", "hevc", "-i", "v"] == cmd[cmd.index("-f"):cmd.index("-f") + 4]
    assert "-tag:v" in cmd and "hvc1" in cmd and "aac" in cmd and cmd[-1] == "out.mp4"
    no_audio = dvr_video.mp4_command(dvr_video.Extracted(video_codec="h264", fps=25, video_bytes=1), "v", "a", "o.mp4")
    assert "alaw" not in no_audio and "hvc1" not in no_audio and "-map" not in no_audio


def test_to_mp4_without_frames_raises_and_cleans_up(tmp_path):
    src = write(tmp_path, b"\x00" * 100)
    with pytest.raises(ValueError):
        dvr_video.to_mp4(src, T0, T0 + dt.timedelta(hours=1), str(tmp_path / "out.mp4"))
    assert sorted(p.name for p in tmp_path.iterdir()) == ["dl.h264"]


# --- поддельный регистратор ------------------------------------------------

class FakeRecorder:
    """Вход, OPFileQuery (по 64 записи за раз), выгрузка: второе соединение
    Claim-ом становится каналом данных, DownloadStart по управляющему
    отправляет в него пакеты 1426 и пустой в конце."""

    def __init__(self, files, payload=b"", chunk=1000):
        self.files, self.payload, self.chunk = files, payload, chunk
        self.queries, self.download_requests, self.keepalives = [], [], 0
        self.data_conn = None
        self.claimed = threading.Event()
        self.server = socket.socket()
        self.server.bind(("127.0.0.1", 0))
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

    @staticmethod
    def _recv(conn, n):
        buf = b""
        while len(buf) < n:
            chunk = conn.recv(n - len(buf))
            if not chunk:
                return None
            buf += chunk
        return buf

    @staticmethod
    def _send(conn, msg, reply, seq=0):
        body = json.dumps(reply).encode() + b"\x0a\x00"
        conn.sendall(HEADER.pack(0xFF, 1, 0x1234, seq, msg, len(body)) + body)

    def _handle(self, conn):
        while True:
            head = self._recv(conn, HEADER.size)
            if head is None:
                return
            _h, _v, _sess, seq, msg, length = HEADER.unpack(head)
            req = json.loads(self._recv(conn, length)[:-2])
            if msg == dvrip.MSG_LOGIN:
                self._send(conn, msg + 1, {"Ret": 100, "SessionID": "0x00001234"}, seq)
            elif msg == dvrip.MSG_LOGOUT:
                self._send(conn, msg + 1, {"Ret": 100}, seq)
            elif msg == dvrip.MSG_KEEPALIVE:
                self.keepalives += 1
                self._send(conn, msg + 1, {"Ret": 100}, seq)
            elif msg == dvrip.MSG_FILE_QUERY:
                q = req["OPFileQuery"]
                self.queries.append(q)
                begin = dt.datetime.strptime(q["BeginTime"], dvrip.TIME_FORMAT)
                found = [f for f in self.files if f["EndTime"] > q["BeginTime"] and f["BeginTime"] < q["EndTime"]]
                found = [f for f in found if dt.datetime.strptime(f["EndTime"], dvrip.TIME_FORMAT) > begin]
                page = found[:dvrip.FILE_QUERY_PAGE]
                self._send(conn, msg + 1, {"Ret": 100, "OPFileQuery": page} if page else {"Ret": 119}, seq)
            elif msg == dvrip.MSG_PLAYBACK_CLAIM:
                self.data_conn = conn
                self._send(conn, msg + 1, {"Ret": 100}, seq)
                self.claimed.set()
                return  # дальше это соединение только для данных
            elif msg == dvrip.MSG_PLAYBACK:
                self.download_requests.append(req["OPPlayBack"])
                self._send(conn, msg + 1, {"Ret": 100}, seq)
                self.claimed.wait(5)
                try:
                    for k in range(0, len(self.payload), self.chunk):
                        part = self.payload[k:k + self.chunk]
                        self.data_conn.sendall(HEADER.pack(0xFF, 1, 0x1234, 0, dvrip.MSG_PLAYBACK_DATA, len(part)) + part)
                    self.data_conn.sendall(HEADER.pack(0xFF, 1, 0x1234, 0, dvrip.MSG_PLAYBACK_DATA, 0))
                except OSError:
                    pass  # клиент закрыл соединение раньше (тест дедлайна) — ожидаемо

    def close(self):
        self.server.close()


def record(begin, minutes, kb=100):
    end = begin + dt.timedelta(minutes=minutes)
    return {"BeginTime": begin.strftime(dvrip.TIME_FORMAT), "EndTime": end.strftime(dvrip.TIME_FORMAT),
            "FileLength": "0x%08X" % kb, "FileName": f"/idea0/{begin:%Y-%m-%d}/001/{begin:%H.%M.%S}.h264"}


def test_query_files_pages_through_long_period():
    files = [record(T0 + dt.timedelta(hours=k), 60) for k in range(100)]
    rec = FakeRecorder(files)
    try:
        with dvrip.DvripClient("127.0.0.1", rec.port) as c:
            found = c.query_files(0, T0, T0 + dt.timedelta(hours=100))
    finally:
        rec.close()
    assert len(found) == 100 and len(rec.queries) == 2
    assert found[0] == {"begin": T0, "end": T0 + dt.timedelta(hours=1), "size_kb": 100,
                        "name": "/idea0/2026-12-12/001/22.45.00.h264"}
    assert rec.queries[0]["Channel"] == 0


def test_query_files_empty():
    rec = FakeRecorder([])
    try:
        with dvrip.DvripClient("127.0.0.1", rec.port) as c:
            assert c.query_files(2, T0, T0 + dt.timedelta(hours=1)) == []
    finally:
        rec.close()


def test_download_by_time_writes_stream():
    payload = stream(T0, 20)
    rec = FakeRecorder([], payload=payload)
    out, seen = io.BytesIO(), []
    try:
        with dvrip.DvripClient("127.0.0.1", rec.port) as c:
            total = c.download(3, T0, T0 + dt.timedelta(minutes=2), out, progress=seen.append)
    finally:
        rec.close()
    assert total == len(payload) and out.getvalue() == payload and seen[-1] == total
    req = rec.download_requests[0]
    assert req["Action"] == "DownloadStart" and req["Parameter"]["PlayMode"] == "ByTime"
    assert req["Parameter"]["Channel"] == 3 and req["StartTime"] == "2026-12-12 22:45:00"


def test_download_sends_keepalive_while_streaming(monkeypatch):
    # Без KeepAlive регистратор Восхода рвал выгрузку через ~40 с.
    monkeypatch.setattr(dvrip, "KEEPALIVE_SECONDS", 0)
    rec = FakeRecorder([], payload=b"x" * 3000, chunk=1000)
    try:
        with dvrip.DvripClient("127.0.0.1", rec.port) as c:
            assert c.download(0, T0, T0 + dt.timedelta(minutes=1), io.BytesIO()) == 3000
    finally:
        rec.close()
    assert rec.keepalives >= 1


def test_download_deadline():
    rec = FakeRecorder([], payload=b"x" * 5000)
    try:
        with dvrip.DvripClient("127.0.0.1", rec.port) as c:
            with pytest.raises(dvrip.DvripError, match="не уложилась"):
                c.download(0, T0, T0 + dt.timedelta(minutes=1), io.BytesIO(), deadline=0)
    finally:
        rec.close()
