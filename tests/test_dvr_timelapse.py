"""Суточные ролики по камерам (app/dvr_timelapse.py): отбор кадров, сборка,
подчистка, доступ."""
import datetime as dt
import os
import shutil
import subprocess

import pytest

from app import dvr_timelapse as tl
from app.models import RoleEnum
from tests.conftest import login, make_person, make_user
from tests.test_surveillance import make_camera, make_recorder

TODAY = dt.date(2026, 12, 21)
needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="нет ffmpeg")


@pytest.fixture(autouse=True)
def folder(app, monkeypatch, tmp_path):
    monkeypatch.setitem(app.config, "DVR_SNAPSHOT_FOLDER", str(tmp_path))


@pytest.fixture()
def ctx(app):
    with app.app_context():
        yield


def put(dir_path, local, data=b"x"):
    """Кадр с местным временем local (имя — UTC)."""
    os.makedirs(dir_path, exist_ok=True)
    path = os.path.join(dir_path, local.astimezone(dt.UTC).strftime(tl.FRAME_FORMAT))
    with open(path, "wb") as f:
        f.write(data)
    return path


def at(day, hour, minute=0):
    return dt.datetime.combine(day, dt.time(hour, minute))


def days_ago(n):
    return TODAY - dt.timedelta(days=n)


@pytest.fixture()
def built(monkeypatch):
    calls = {}

    def fake(paths, out_path, last):
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        open(out_path, "wb").close()
        os.utime(out_path, (last.timestamp(), last.timestamp()))
        calls[os.path.basename(out_path)] = paths

    monkeypatch.setattr(tl, "build", fake)
    return calls


def fill_yesterday():
    for hour in range(24):
        put(tl.history_dir(1, 5), at(days_ago(1), hour))


def test_yesterday_local(ctx, built):
    fill_yesterday()
    put(tl.history_dir(1, 5), at(TODAY, 0, 0))
    put(tl.history_dir(1, 5), at(days_ago(2), 23, 55))
    put(tl.history_dir(1, 6), at(days_ago(1), 12))  # другая камера
    assert tl.update(1, 5, TODAY) == 1
    assert len(built["20261220.mp4"]) == 24
    assert tl.update(1, 5, TODAY) == 0  # повторный запуск не пересобирает


def test_today_grows_and_is_finished_after_midnight(ctx, built):
    folder = tl.history_dir(1, 5)
    for minute in range(0, 55, 5):
        put(folder, at(TODAY, 0, minute))
    assert tl.update(1, 5, TODAY) == 0  # меньше MIN_FRAMES
    put(folder, at(TODAY, 0, 55))
    assert tl.update(1, 5, TODAY) == 1 and len(built["20261221.mp4"]) == 12
    late = put(folder, at(TODAY, 23, 55))
    assert tl.update(1, 5, TODAY + dt.timedelta(days=1)) == 1
    assert built["20261221.mp4"] == [late]  # только новый кадр
    assert tl.update(1, 5, TODAY + dt.timedelta(days=1)) == 0


def test_old_videos_removed_even_if_disk_is_full(ctx, built, monkeypatch):
    fill_yesterday()
    folder = tl.video_dir(1, 5)
    os.makedirs(os.path.join(folder, ".build-abc"))
    for n in (7, 8):
        open(os.path.join(folder, f"{days_ago(n):%Y%m%d}.mp4"), "wb").close()
    monkeypatch.setattr(tl.shutil, "disk_usage", lambda path: shutil._ntuple_diskusage(10, 9, 1))
    with pytest.raises(RuntimeError, match="свободно"):
        tl.update(1, 5, TODAY)
    assert os.listdir(folder) == ["20261214.mp4"]


def test_cleanup_removed_cameras_and_combined_videos(ctx):
    root = os.path.dirname(tl.video_dir(1, 5))
    for camera_id in (5, 6):
        os.makedirs(tl.video_dir(1, camera_id))
    open(os.path.join(root, "day_20261221_20261221.mp4"), "wb").close()
    tl.cleanup(1, {5})
    assert os.listdir(root) == ["camera_5"]


def _jpeg(path, size):
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", f"testsrc=size={size}",
                    "-frames:v", "1", path], check=True)
    with open(path, "rb") as f:
        return f.read()


@needs_ffmpeg
def test_build_with_changed_size(app, tmp_path):
    """Камеру переключили на другой поток — ролик целый, размер последнего кадра."""
    small, big = str(tmp_path / "a.jpg"), str(tmp_path / "b.jpg")
    _jpeg(small, "640x361")
    _jpeg(big, "1728x972")
    out = str(tmp_path / "v" / "out.mp4")
    tl.build([small] * 6 + [big] * 6, out, at(TODAY, 1))
    probe = subprocess.run(["ffprobe", "-v", "error", "-count_frames", "-show_entries",
                            "stream=width,height,r_frame_rate,nb_read_frames", "-of", "csv=p=0", out],
                           capture_output=True, text=True, check=True)
    assert probe.stdout.strip() == "1280,720,4/1,12"
    assert os.listdir(tmp_path / "v") == ["out.mp4"]
    assert os.path.getmtime(out) == at(TODAY, 1).timestamp()

    # Дописывание: кадры ровно через 1/4 с — на этом держится покадровый шаг.
    tl.build([small] * 12, out, at(TODAY, 2))
    tl.build([big], out, at(TODAY, 3))
    probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "frame=pts_time", "-of", "csv=p=0", out],
                           capture_output=True, text=True, check=True)
    times = [float(line.strip(",")) for line in probe.stdout.split()]
    assert times == [i / 4 for i in range(25)]
    duration = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", out],
                              capture_output=True, text=True, check=True).stdout
    assert float(duration) == 25 / 4
    assert os.listdir(tmp_path / "v") == ["out.mp4"]


def test_camera_gallery_shows_only_last_day(app, db, client):
    """На диске кадры камеры лежат 27 часов, в галерее — сутки."""
    camera = make_camera(db, make_recorder(db))
    db.commit()
    with app.app_context():
        folder = tl.history_dir(camera.recorder_id, camera.id)
    now = dt.datetime.now()
    fresh = os.path.basename(put(folder, now))
    old = os.path.basename(put(folder, now - dt.timedelta(hours=25)))
    html = client.get(f"/surveillance/cameras/{camera.id}/history").get_data(as_text=True)
    assert fresh in html and old not in html


def test_pages_only_for_logged_in(app, db, client):
    camera = make_camera(db, make_recorder(db))
    make_user(db, "member", "pw12345", role=RoleEnum.MEMBER, person=make_person(db))
    db.commit()
    with app.app_context():
        folder = tl.video_dir(camera.recorder_id, camera.id)
    os.makedirs(folder)
    for name in ("20261219.mp4", "20261220.mp4"):
        with open(os.path.join(folder, name), "wb") as f:
            f.write(b"0123456789")
    page = f"/surveillance/cameras/{camera.id}/timelapse"

    assert client.get(page).status_code in (302, 401)
    assert client.get(f"{page}/20261220.mp4").status_code in (302, 401)
    assert page not in client.get("/surveillance/").get_data(as_text=True)

    login(client, "member", "pw12345")
    assert page in client.get("/surveillance/").get_data(as_text=True)
    html = client.get(page).get_data(as_text=True)
    assert html.index(f'data-src="{page}/20261219.mp4?v=') < html.index(f'data-src="{page}/20261220.mp4?v=')
    assert f'data-fps="4" src="{page}/20261220.mp4?v=' in html
    assert 'data-day="2026-12-20"' in html
    resp = client.get(f"{page}/20261220.mp4", headers={"Range": "bytes=2-4"})  # iPhone без Range видео не играет
    assert resp.status_code == 206 and resp.data == b"234"
    assert "private" in resp.headers["Cache-Control"] and "public" not in resp.headers["Cache-Control"]
    assert client.get(f"{page}/..%2Fsnapshot.jpg").status_code == 404
    assert client.get(f"{page}/20200101.mp4").status_code == 404
