"""
Проверка канала Яндекс Диска на территории ГСК — до того, как строить
обмен оффлайн-страницы через Диск (запасной к боту MAX, app/offline_transfer.py).

Мобильный интернет там только по белым спискам; неизвестно, пропускают ли
они адреса Диска (cloud-api.yandex.net, uploader*.disk.yandex.net,
downloader.disk.yandex.ru, *.storage.yandex.net) и даёт ли Диск запросы
прямо со страницы нашего сайта (CORS). Страница /offline/yadisk-test
(static/offline/yadisk_test.js) по шагам пробует: доступность адресов,
API без токена и с токеном, загрузку маленького и большого файла,
сведения о файле, скачивание, удаление — и пишет лог каждого шага (код,
время, ошибка: сразу или зависло).

Страницу, как и оффлайн-страницу, кеширует service worker (main.py) — она
открывается и без сайта. Токен Диска (OAuth, только «папка приложения»)
вводится на телефоне и хранится только там; в лог не попадает.

Лог прогона хранится на телефоне (localStorage) и уходит на сервер сам,
как только сайт доступен (POST /offline/yadisk-test/log, только правлению),
в YADISK_PROBE_FOLDER (INSTANCE_DIR/yadisk_probe/); его можно и скачать файлом. Смотрит логи
админ: /offline/yadisk-test/logs.
"""
import datetime as dt
import json
import os
import re

from flask import Blueprint, Response, abort, current_app, g, jsonify, render_template, request

from .auth import login_required
from .permissions import is_admin, is_board

bp = Blueprint("yadisk_probe", __name__, url_prefix="/offline/yadisk-test")

MAX_LOG_BYTES = 512 * 1024
LOG_NAME_RE = re.compile(r"^[\w.-]+\.json$")
# Что в логе не должно оказаться ни при каких условиях.
SECRET_RE = re.compile(r"(OAuth\s+|access_token=|token=)[\w.-]{8,}", re.I)


def log_dir() -> str:
    return current_app.config["YADISK_PROBE_FOLDER"]


@bp.route("")
def page():
    """Оболочка без данных — открыта без входа (кешируется worker'ом)."""
    return render_template("offline/yadisk_test.html")


@bp.route("/log", methods=["POST"])
def save_log():
    if g.user is None:
        return jsonify(error="login required"), 401
    if not is_board():
        return jsonify(error="board only"), 403
    raw = request.get_data(cache=False)
    if len(raw) > MAX_LOG_BYTES:
        return jsonify(error="too large"), 413
    try:
        run = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return jsonify(error="bad json"), 400
    run_id = str(run.get("id") or "") if isinstance(run, dict) else ""
    if not re.fullmatch(r"[\w-]{6,40}", run_id):
        return jsonify(error="bad run"), 400
    os.makedirs(log_dir(), exist_ok=True)
    existing = [n for n in os.listdir(log_dir()) if n.endswith(f"-{run_id}.json")]
    if existing:  # тот же прогон второй раз — уже сохранён
        return jsonify(saved=existing[0])
    run["received_at"] = dt.datetime.now().isoformat(timespec="seconds")
    run["received_from"] = g.user.username
    started = re.sub(r"\D", "", str(run.get("started_at") or ""))[:14] or dt.datetime.now().strftime("%Y%m%d%H%M%S")
    name = f"{started}-{re.sub(r'[^\w-]', '_', g.user.username)}-{run_id}.json"
    text = SECRET_RE.sub(r"\1***", json.dumps(run, ensure_ascii=False, indent=1))
    with open(os.path.join(log_dir(), name), "w", encoding="utf-8") as f:
        f.write(text)
    return jsonify(saved=name)


def _summary(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            run = json.load(f)
    except (OSError, ValueError):
        return {"error": "не читается"}
    steps = [s for s in run.get("steps") or [] if s.get("ok") is not None]  # пропущенные не считаем
    return {
        "started_at": run.get("started_at"), "user": run.get("received_from"),
        "ok": sum(1 for s in steps if s.get("ok")), "total": len(steps),
        "failed": [s.get("title") for s in steps if s.get("ok") is False][:6],
        "agent": (run.get("env") or {}).get("userAgent", ""),
    }


@bp.route("/logs")
@login_required
def logs():
    if not is_admin():
        abort(403)
    rows = []
    if os.path.isdir(log_dir()):
        for name in sorted(os.listdir(log_dir()), reverse=True):
            if LOG_NAME_RE.match(name):
                rows.append(dict(name=name, **_summary(os.path.join(log_dir(), name))))
    return render_template("offline/yadisk_logs.html", rows=rows)


@bp.route("/logs/<name>")
@login_required
def log_file(name):
    if not is_admin():
        abort(403)
    if not LOG_NAME_RE.match(name):
        abort(404)
    path = os.path.join(log_dir(), name)
    if not os.path.isfile(path):
        abort(404)
    with open(path, encoding="utf-8") as f:
        body = f.read()
    resp = Response(body, mimetype="application/json")
    resp.headers["Content-Disposition"] = f'inline; filename="{name}"'
    return resp
