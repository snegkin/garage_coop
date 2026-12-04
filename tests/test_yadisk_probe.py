"""Проверка связи с территории: страница, приём логов, просмотр админом (app/yadisk_probe.py)."""
import json
import os

from app.models import RoleEnum
from tests.conftest import login, make_user


def _run(run_id="abc123def4", **extra):
    run = {"id": run_id, "started_at": "2026-12-05T10:15:00", "where": "у ворот", "operator": "МТС",
           "env": {"userAgent": "TestPhone"}, "steps": [
               {"group": "Наш сайт", "title": "сайт отвечает", "ok": False, "error": "тайм-аут 8 с (запрос висит)"},
               {"group": "Яндекс Диск", "title": "API с токеном", "ok": True, "status": 200,
                "detail": "Authorization: OAuth y0_AgAAAABsecretsecret"}]}
    run.update(extra)
    return run


def test_page_is_public_and_cached_by_worker(client):
    resp = client.get("/offline/yadisk-test")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert "yadisk_test.js" in html and "Проверить" in html
    sw = client.get("/service-worker.js").get_data(as_text=True)
    assert "/offline/yadisk-test" in sw and "offline/yadisk_test.js" in sw and "CACHED_PAGES" in sw


def test_log_upload_rights_and_dedupe(app, client, db):
    assert client.post("/offline/yadisk-test/log", json=_run()).status_code == 401
    make_user(db, "member", "pw", RoleEnum.MEMBER)
    make_user(db, "board", "pw", RoleEnum.BOARD)
    db.commit()
    login(client, "member", "pw")
    assert client.post("/offline/yadisk-test/log", json=_run()).status_code == 403
    client.get("/auth/logout")
    login(client, "board", "pw")
    resp = client.post("/offline/yadisk-test/log", json=_run())
    assert resp.status_code == 200
    name = resp.get_json()["saved"]
    assert name == "20261205101500-board-abc123def4.json"
    again = client.post("/offline/yadisk-test/log", json=_run())
    assert again.get_json()["saved"] == name
    folder = app.config["YADISK_PROBE_FOLDER"]
    assert os.listdir(folder) == [name]
    text = open(os.path.join(folder, name), encoding="utf-8").read()
    assert "secretsecret" not in text and "OAuth ***" in text  # токен в лог не попадает
    saved = json.loads(text)
    assert saved["received_from"] == "board" and saved["where"] == "у ворот"
    assert client.post("/offline/yadisk-test/log", data="not json", content_type="application/json").status_code == 400
    assert client.post("/offline/yadisk-test/log", json=_run(run_id="../../x")).status_code == 400


def test_logs_page_admin_only(app, client, db):
    make_user(db, "board", "pw", RoleEnum.BOARD)
    make_user(db, "admin", "pw", RoleEnum.BOARD, is_admin=True)
    db.commit()
    login(client, "board", "pw")
    client.post("/offline/yadisk-test/log", json=_run())
    assert client.get("/offline/yadisk-test/logs").status_code == 403
    client.get("/auth/logout")
    login(client, "admin", "pw")
    html = client.get("/offline/yadisk-test/logs").get_data(as_text=True)
    assert "2026-12-05 10:15" in html and "1 / 2" in html and "сайт отвечает" in html
    resp = client.get("/offline/yadisk-test/logs/20261205101500-board-abc123def4.json")
    assert resp.status_code == 200 and resp.get_json()["operator"] == "МТС"
    assert client.get("/offline/yadisk-test/logs/..%2Fcoop.db").status_code == 404
