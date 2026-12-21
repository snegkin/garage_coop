"""Живое видео с камер (app/dvr_live.py, surveillance.live_auth): кто может
смотреть, какой поток заводится в go2rtc, пароль регистратора не утекает."""
import logging

import pytest
import requests

from app import dvr_live
from app.models import DvrCamera
from tests.conftest import login, make_person, make_user
from tests.test_surveillance import make_camera, make_recorder


class Resp:
    def __init__(self, status_code):
        self.status_code = status_code
        self.ok = status_code < 400


@pytest.fixture
def live(app, db, monkeypatch):
    monkeypatch.setitem(app.config, "GO2RTC_URL", "http://127.0.0.1:1984")
    camera = make_camera(db, make_recorder(db), channel=3, stream=0)
    make_user(db, "ivanov", "pw", person=make_person(db, "Иванов Иван Иванович"))
    db.commit()
    streams = {}

    def get(url, params, timeout):
        return Resp(200 if params["src"] in streams else 404)

    def patch(url, params, timeout):
        streams[params["name"]] = params["src"]
        return Resp(200)
    monkeypatch.setattr(dvr_live.requests, "get", get)
    monkeypatch.setattr(dvr_live.requests, "patch", patch)
    return {"url": f"/surveillance/cameras/{camera.id}/live-auth", "streams": streams}


def test_anonymous_is_refused(live, client):
    assert client.get(live["url"]).status_code == 401
    assert live["streams"] == {}
    assert "js-live-toggle" not in client.get("/surveillance/").get_data(as_text=True)


def test_member_gets_substream(live, client):
    login(client, "ivanov", "pw")
    for _ in range(2):
        resp = client.get(live["url"])
        assert resp.status_code == 204
    assert live["streams"] == {
        resp.headers["X-Live-Stream"]: "rtsp://admin:secret@192.168.1.20:554/channel=3_stream=1.sdp#media=video"}
    page = client.get("/surveillance/").get_data(as_text=True)
    assert "js-live-toggle" in page and "secret" not in page


def test_stream_from_camera_settings(live, client, db):
    db.query(DvrCamera).one().live_stream = 0
    db.commit()
    login(client, "ivanov", "pw")
    assert client.get(live["url"]).status_code == 204
    assert [s.split("/")[-1] for s in live["streams"].values()] == ["channel=3_stream=0.sdp#media=video"]


def test_unknown_camera(live, client):
    login(client, "ivanov", "pw")
    assert client.get("/surveillance/cameras/999/live-auth").status_code == 403


def test_not_configured(app, live, client, monkeypatch):
    monkeypatch.setitem(app.config, "GO2RTC_URL", "")
    login(client, "ivanov", "pw")
    assert client.get(live["url"]).status_code == 403
    assert "js-live-toggle" not in client.get("/surveillance/").get_data(as_text=True)


def test_go2rtc_down_does_not_log_password(live, client, monkeypatch, caplog):
    def fail(url, params, timeout):
        raise requests.ConnectionError("http://127.0.0.1:1984/?src=rtsp://admin:secret@192.168.1.20")
    monkeypatch.setattr(dvr_live.requests, "patch", fail)
    login(client, "ivanov", "pw")
    with caplog.at_level(logging.WARNING):
        assert client.get(live["url"]).status_code == 403
    assert "secret" not in caplog.text
