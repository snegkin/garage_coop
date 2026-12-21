"""Ролики из общих снимков регистратора (app/dvr_timelapse.py): часовой
архив, отбор кадров по периодам, сборка, подчистка, доступ."""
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

    def fake(paths, out_path):
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        open(out_path, "wb").close()
        calls[os.path.basename(out_path)] = paths

    monkeypatch.setattr(tl, "build", fake)
    return calls


def test_day_takes_only_yesterday_local(ctx, built):
    for hour in range(24):
        put(tl.history_dir(1), at(days_ago(1), hour))
    put(tl.history_dir(1), at(TODAY, 0, 0))
    put(tl.history_dir(1), at(days_ago(2), 23, 55))
    assert tl.update(1, TODAY) == (["day_20261220_20261220.mp4"], [])
    assert len(built["day_20261220_20261220.mp4"]) == 24
    assert tl.update(1, TODAY) == ([], [])  # повторный запуск ничего не пересобирает


def test_week_and_month_from_hourly(ctx, built):
    for n in range(0, 33):
        for hour in range(24):
            put(tl.hourly_dir(1), at(days_ago(n), hour))
    tl.update(1, TODAY)
    assert len(built["week_20261214_20261220.mp4"]) == 7 * 24
    assert len(built["month_20261121_20261220.mp4"]) == 30 * len(tl.DAYLIGHT_HOURS)


def test_short_archive_does_not_repeat_shorter_video(ctx, built):
    for hour in range(24):
        put(tl.hourly_dir(1), at(days_ago(1), hour))
    assert tl.update(1, TODAY) == ([], [])
    for hour in range(24):
        put(tl.hourly_dir(1), at(days_ago(2), hour))
    assert tl.update(1, TODAY)[0] == ["week_20261219_20261220.mp4"]


def test_old_videos_removed_and_failure_keeps_previous(ctx, built, monkeypatch):
    os.makedirs(tl.video_dir(1))
    for name in ("day_20261120_20261120.mp4", "day_20261121_20261121.mp4",
                 "week_20261212_20261218.mp4", "week_20261213_20261219.mp4"):
        open(os.path.join(tl.video_dir(1), name), "wb").close()
    os.makedirs(os.path.join(tl.video_dir(1), ".build-abc"))
    for n in (1, 2):
        for hour in range(24):
            put(tl.hourly_dir(1), at(days_ago(n), hour))

    def broken(paths, out_path):
        raise RuntimeError("нет места")

    monkeypatch.setattr(tl, "build", broken)
    done, errors = tl.update(1, TODAY)
    assert done == [] and "нет места" in errors[0]
    assert sorted(os.listdir(tl.video_dir(1))) == ["day_20261121_20261121.mp4", "week_20261213_20261219.mp4"]


def _jpeg(path, size):
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", f"testsrc=size={size}",
                    "-frames:v", "1", path], check=True)
    with open(path, "rb") as f:
        return f.read()


@needs_ffmpeg
def test_archive_hourly_one_small_frame_per_hour(ctx, tmp_path):
    good = _jpeg(str(tmp_path / "src.jpg"), "2400x900")
    day = days_ago(1)
    put(tl.history_dir(1), at(day, 10, 0), b"broken")  # битый — берётся следующий кадр часа
    put(tl.history_dir(1), at(day, 10, 5), good)
    put(tl.history_dir(1), at(day, 10, 10), good)
    put(tl.history_dir(1), at(day, 11, 0), good)
    old = put(tl.hourly_dir(1), at(days_ago(40), 10))
    now = at(TODAY, 0).astimezone()
    assert tl.archive_hourly(1, now) == 2
    assert not os.path.exists(old)
    frames = tl._frames(tl.hourly_dir(1))
    assert [(ts.hour, ts.minute) for ts, _p in frames] == [(10, 5), (11, 0)]
    assert tl._frame_size(frames[0][1]) == (1920, 720)
    assert tl.archive_hourly(1, now) == 0


@needs_ffmpeg
def test_build_with_changed_grid(app, tmp_path):
    """Камеру добавили — кадры другого размера; ролик целый, размер последнего."""
    small, big = str(tmp_path / "a.jpg"), str(tmp_path / "b.jpg")
    _jpeg(small, "640x361")
    _jpeg(big, "2000x751")
    out = str(tmp_path / "v" / "out.mp4")
    tl.build([small] * 6 + [big] * 6, out)
    probe = subprocess.run(["ffprobe", "-v", "error", "-count_frames", "-show_entries",
                            "stream=width,height,nb_read_frames", "-of", "csv=p=0", out],
                           capture_output=True, text=True, check=True)
    assert probe.stdout.strip() == "1920,720,12"
    assert os.listdir(tmp_path / "v") == ["out.mp4"]


def test_pages_only_for_logged_in(app, db, client):
    recorder = make_recorder(db)
    make_camera(db, recorder)
    person = make_person(db)
    make_user(db, "member", "pw12345", role=RoleEnum.MEMBER, person=person)
    db.commit()
    folder = os.path.join(app.config["DVR_SNAPSHOT_FOLDER"], str(recorder.id), "timelapse")
    os.makedirs(folder)
    for name in ("day_20261220_20261220.mp4", "day_20261219_20261219.mp4", "week_20261214_20261220.mp4"):
        with open(os.path.join(folder, name), "wb") as f:
            f.write(b"0123456789")
    page = f"/surveillance/recorders/{recorder.id}/timelapse"
    video = f"{page}/day_20261220_20261220.mp4"

    assert client.get(page).status_code in (302, 401)
    assert client.get(video).status_code in (302, 401)
    assert page not in client.get("/surveillance/").get_data(as_text=True)

    login(client, "member", "pw12345")
    assert page in client.get("/surveillance/").get_data(as_text=True)
    html = client.get(page).get_data(as_text=True)
    assert video in html and "week_20261214_20261220.mp4" in html
    assert f"{page}?day=2026-12-19" in html
    assert "day_20261219_20261219.mp4" in client.get(f"{page}?day=2026-12-19").get_data(as_text=True)
    resp = client.get(video, headers={"Range": "bytes=2-4"})  # iPhone без Range видео не играет
    assert resp.status_code == 206 and resp.data == b"234"
    assert "private" in resp.headers["Cache-Control"] and "public" not in resp.headers["Cache-Control"]
    assert client.get(f"{page}/..%2Fsnapshot.jpg").status_code == 404
    assert client.get(f"{page}/day_20200101_20200101.mp4").status_code == 404
