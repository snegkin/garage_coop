"""
scripts/lan_vpn/rtsp_probe.py — RTSP-проверка камер для diagnose.sh:
разбор вывода ffmpeg и выводы по регистратору. 13.12.2026 камеры 4 и 5
не снимались: регистратор отдавал SDP основного потока, но не видео, а
архив при этом писался — помогла перезагрузка регистратора.
"""
import datetime as dt
import importlib.util
import os

import pytest

from app.models import DvrRecorder, DvrCamera
from app.bank_api import crypto

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture()
def probe_module():
    spec = importlib.util.spec_from_file_location("rtsp_probe", os.path.join(ROOT, "scripts", "lan_vpn", "rtsp_probe.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SDP_ONLY = "Opening an input file: rtsp://...\nm=video 0 RTP/AVP 96\na=rtpmap:96 H264/90000\nm=audio 0 RTP/AVP 8\n"


@pytest.mark.parametrize("code, stderr, expected", [
    (0, "Input #0, rtsp", "ok"),
    (None, SDP_ONLY, "no_video"),
    (None, "Opening an input file: rtsp://...", "no_describe"),
    (1, "method DESCRIBE failed: 401 Unauthorized", "auth"),
    (1, "method DESCRIBE failed: 404 Not Found", "notfound"),
    (1, "Connection to tcp://192.168.2.50:554 failed: Connection refused", "refused"),
    (1, "Connection to tcp://192.168.2.50:554 failed: No route to host", "unreachable"),
    (1, "Invalid data found when processing input", "error"),
])
def test_classify(probe_module, code, stderr, expected):
    assert probe_module.classify(code, stderr) == expected


def _setup(db):
    rec = DvrRecorder(name="Регистратор", host="192.168.2.50", port=554, username="admin",
                      password_encrypted=crypto.encrypt("secret"))
    db.add(rec)
    db.flush()
    old = dt.datetime.now(dt.UTC).replace(tzinfo=None) - dt.timedelta(hours=10)
    fresh = dt.datetime.now(dt.UTC).replace(tzinfo=None)
    cams = [
        DvrCamera(recorder_id=rec.id, label="Камера 3", channel=3, stream=0, last_snapshot_at=fresh),
        DvrCamera(recorder_id=rec.id, label="Камера 4", channel=4, stream=0, last_snapshot_at=old, last_error="таймаут ffmpeg (20 сек)"),
        DvrCamera(recorder_id=rec.id, label="Камера 5", channel=5, stream=0, last_snapshot_at=old, last_error="таймаут ffmpeg (20 сек)"),
    ]
    db.add_all(cams)
    db.commit()  # main() делает rollback после проверки — без commit записи пропали бы


def _run(probe_module, app, monkeypatch, capsys, probe_results, archive, probe_all=False):
    import app as app_pkg
    monkeypatch.setattr(app_pkg, "create_app", lambda: app)
    monkeypatch.setattr(probe_module.shutil, "which", lambda name: "/usr/bin/ffmpeg")
    calls = []

    def fake_probe(url):
        calls.append(url)
        for key, result in probe_results.items():
            if key in url:
                return result
        return ("ok", 1.0)

    monkeypatch.setattr(probe_module, "probe", fake_probe)
    monkeypatch.setattr(probe_module, "archive_end", lambda rec, pw, channels: archive)
    if probe_all:
        monkeypatch.setenv("RTSP_ALL", "1")
    else:
        monkeypatch.delenv("RTSP_ALL", raising=False)
    assert probe_module.main() == 0
    out = capsys.readouterr().out
    verdicts = [line[len("RTSP_VERDICT="):] for line in out.splitlines() if line.startswith("RTSP_VERDICT=")]
    return out, verdicts, calls


def test_hung_rtsp_with_archive_writing_says_reboot_recorder(probe_module, app, db, monkeypatch, capsys):
    _setup(db)
    now = dt.datetime.now()
    out, verdicts, calls = _run(probe_module, app, monkeypatch, capsys, {
        "channel=4_stream=0": ("no_video", 15.0), "channel=5_stream=0": ("no_video", 15.0),
    }, {4: now - dt.timedelta(minutes=2), 5: now - dt.timedelta(minutes=1)})
    assert not any("channel=3_" in u for u in calls), "свежую камеру без RTSP_ALL не проверяем"
    assert any("channel=4_stream=1" in u for u in calls), "при сбое основного — пробуем дополнительный"
    assert "secret" not in out
    assert len(verdicts) == 1
    assert "Камера 4, Камера 5" in verdicts[0] and "архив пишется" in verdicts[0]
    assert "перезагрузить регистратор" in verdicts[0] and "в приложении видно" in verdicts[0]


def test_hung_rtsp_and_archive_silent_blames_camera(probe_module, app, db, monkeypatch, capsys):
    _setup(db)
    now = dt.datetime.now()
    _, verdicts, _ = _run(probe_module, app, monkeypatch, capsys, {
        "channel=4_stream=0": ("no_video", 15.0), "channel=4_stream=1": ("no_video", 15.0),
    }, {4: now - dt.timedelta(hours=2)})
    assert len(verdicts) == 2  # Камера 5 «ok» сейчас — сбой прошёл
    assert any("Камера 4" in v and "камера не отдаёт поток" in v for v in verdicts)
    assert any("Камера 5" in v and "сбой прошёл" in v for v in verdicts)


def test_probe_all_does_not_report_recovery_for_fresh_camera(probe_module, app, db, monkeypatch, capsys):
    _setup(db)
    _, verdicts, calls = _run(probe_module, app, monkeypatch, capsys, {}, {}, probe_all=True)
    assert any("channel=3_" in u for u in calls)
    assert len(verdicts) == 1 and "Камера 3" not in verdicts[0] and "Камера 4, Камера 5" in verdicts[0]


def test_auth_failure(probe_module, app, db, monkeypatch, capsys):
    _setup(db)
    _, verdicts, _ = _run(probe_module, app, monkeypatch, capsys, {
        "stream=0": ("auth", 0.5), "stream=1": ("auth", 0.5),
    }, {})
    assert len(verdicts) == 1 and "логин/пароль" in verdicts[0]


def test_dead_camera_is_blamed_even_if_archive_looks_fresh(probe_module, app, db, monkeypatch, capsys):
    """Камера только что пропала: последний кусок архива ещё свежий, но регистратор ни при чём."""
    from app import garage_map_devices
    from app.models import DvrCamera, GarageMapObject
    _setup(db)
    cam = db.query(DvrCamera).filter_by(label="Камера 4").one()
    db.add(GarageMapObject(kind="camera", x=0, y=0, title="cam", ip_address="192.168.2.72/24", dvr_camera_id=cam.id))
    db.commit()
    monkeypatch.setitem(app.config, "GARAGE_MAP_LAN_SUBNETS", "192.168.2.0/24")
    monkeypatch.setattr(garage_map_devices, "_ping", lambda ip: False)
    _, verdicts, _ = _run(probe_module, app, monkeypatch, capsys, {
        "channel=4_stream=0": ("no_video", 15.0), "channel=4_stream=1": ("no_video", 15.0),
    }, {4: dt.datetime.now() - dt.timedelta(minutes=2)})
    assert any("192.168.2.72 не отвечает" in v for v in verdicts)
    assert not any("перезагрузить регистратор" in v for v in verdicts)
