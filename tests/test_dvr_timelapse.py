"""Ролики из общих снимков регистратора (app/dvr_timelapse.py): отбор
кадров, сборка, склейка недели и месяца, подчистка, доступ."""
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
    monkeypatch.setattr(tl, "join", fake)
    return calls


def test_day_takes_only_yesterday_local(ctx, built):
    for hour in range(24):
        put(tl.history_dir(1), at(days_ago(1), hour))
    put(tl.history_dir(1), at(TODAY, 0, 0))
    put(tl.history_dir(1), at(days_ago(2), 23, 55))
    assert tl.update(1, TODAY) == (["day_20261220_20261220.mp4"], [])
    assert len(built["day_20261220_20261220.mp4"]) == 24
    assert tl.update(1, TODAY) == ([], [])  # повторный запуск ничего не пересобирает


def put_days(*numbers):
    os.makedirs(tl.video_dir(1), exist_ok=True)
    for n in numbers:
        open(os.path.join(tl.video_dir(1), f"day_{days_ago(n):%Y%m%d}_{days_ago(n):%Y%m%d}.mp4"), "wb").close()


def test_week_and_month_join_all_days(ctx, built):
    put_days(*range(1, 33))
    tl.update(1, TODAY)
    week = built["week_20261214_20261220.mp4"]
    assert [os.path.basename(p)[4:12] for p in week] == [f"{days_ago(n):%Y%m%d}" for n in range(7, 0, -1)]
    assert len(built["month_20261121_20261220.mp4"]) == 30


def test_short_archive_does_not_repeat_shorter_video(ctx, built):
    put_days(1)
    assert tl.update(1, TODAY) == ([], [])
    put_days(2)
    assert tl.update(1, TODAY)[0] == ["week_20261219_20261220.mp4"]


def test_old_videos_removed_and_failure_keeps_previous(ctx, built, monkeypatch):
    put_days(1, 2, 30, 31)
    for name in ("week_20261212_20261218.mp4", "week_20261213_20261219.mp4"):
        open(os.path.join(tl.video_dir(1), name), "wb").close()
    os.makedirs(os.path.join(tl.video_dir(1), ".build-abc"))

    def broken(paths, out_path):
        raise RuntimeError("нет места")

    monkeypatch.setattr(tl, "join", broken)
    done, errors = tl.update(1, TODAY)
    assert done == [] and "нет места" in errors[0]
    assert sorted(os.listdir(tl.video_dir(1))) == [
        "day_20261121_20261121.mp4", "day_20261219_20261219.mp4", "day_20261220_20261220.mp4",
        "week_20261213_20261219.mp4"]


def _jpeg(path, size):
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", f"testsrc=size={size}",
                    "-frames:v", "1", path], check=True)
    with open(path, "rb") as f:
        return f.read()


@needs_ffmpeg
def test_build_with_changed_grid(app, tmp_path):
    """Камеру добавили — кадры другого размера; ролик целый, размер последнего."""
    small, big = str(tmp_path / "a.jpg"), str(tmp_path / "b.jpg")
    _jpeg(small, "640x361")
    _jpeg(big, "2000x751")
    out = str(tmp_path / "v" / "out.mp4")
    tl.build([small] * 6 + [big] * 6, out)
    assert _probe(out) == "1920,720,12"
    assert os.listdir(tmp_path / "v") == ["out.mp4"]


def _probe(path):
    return subprocess.run(["ffprobe", "-v", "error", "-count_frames", "-show_entries",
                           "stream=width,height,nb_read_frames", "-of", "csv=p=0", path],
                          capture_output=True, text=True, check=True).stdout.strip()


@needs_ffmpeg
def test_join_keeps_every_frame_even_if_grid_changed(app, tmp_path):
    small, big = str(tmp_path / "a.jpg"), str(tmp_path / "b.jpg")
    _jpeg(small, "640x360")
    _jpeg(big, "1200x450")
    parts = [str(tmp_path / "v" / f"{n}.mp4") for n in "123"]
    for part, frame in zip(parts, (small, big, big)):
        tl.build([frame] * 13, part)
    out = str(tmp_path / "v" / "out.mp4")
    tl.join(parts, out)
    assert _probe(out) == "1200,450,39"


def test_combined_gallery_shows_only_last_day(app, db, client):
    """На диске общие кадры лежат 27 часов, в галерее — сутки."""
    recorder = make_recorder(db)
    db.commit()
    folder = os.path.join(app.config["DVR_SNAPSHOT_FOLDER"], str(recorder.id), "combined", "history")
    now = dt.datetime.now()
    fresh = os.path.basename(put(folder, now))
    old = os.path.basename(put(folder, now - dt.timedelta(hours=25)))
    html = client.get(f"/surveillance/recorders/{recorder.id}/combined/history").get_data(as_text=True)
    assert fresh in html and old not in html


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
    assert 'data-fps="12"' in html and "frame_step.js" in html
    assert "day_20261219_20261219.mp4" in client.get(f"{page}?day=2026-12-19").get_data(as_text=True)
    resp = client.get(video, headers={"Range": "bytes=2-4"})  # iPhone без Range видео не играет
    assert resp.status_code == 206 and resp.data == b"234"
    assert "private" in resp.headers["Cache-Control"] and "public" not in resp.headers["Cache-Control"]
    assert client.get(f"{page}/..%2Fsnapshot.jpg").status_code == 404
    assert client.get(f"{page}/day_20200101_20200101.mp4").status_code == 404
