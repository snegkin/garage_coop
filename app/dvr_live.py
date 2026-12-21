"""
Живое видео с камер на странице «Видеонаблюдение» — через go2rtc на этом же
сервере (deployment/ansible/tasks/go2rtc.yml), без облака ICSee/XMEye.

Браузер открывает WebSocket /surveillance/live/<id камеры>. nginx сначала
спрашивает сайт (auth_request → surveillance.live_auth): смотреть может только
вошедший. В ответе — имя потока в go2rtc, его nginx и подставляет в запрос;
адреса и пароля регистратора браузер не видит и выбрать чужой поток не может.

Номер потока — в настройках камеры (DvrCamera.live_stream), по умолчанию
дополнительный (1, обычно 640×360): он лёгкий для канала территории и телефона. Звук не берём — только видео. К регистратору go2rtc
подключается, пока кто-то смотрит, и одним соединением на всех зрителей.
"""
import hashlib

import requests
from flask import current_app

from .models import DvrCamera

TIMEOUT = 3


class LiveError(Exception):
    pass


def enabled() -> bool:
    return bool(current_app.config.get("GO2RTC_URL"))


def stream_name(source: str) -> str:
    """Имя потока — из его адреса: у кооперативов на одном сервере (go2rtc
    общий) имена не пересекутся, а смена адреса или пароля даст новый поток."""
    return "cam-" + hashlib.sha256(source.encode()).hexdigest()[:32]


def ensure_stream(camera: DvrCamera) -> str:
    """Заводит поток камеры в go2rtc, если его ещё нет (после перезапуска
    go2rtc список пуст), и возвращает имя."""
    from .surveillance import rtsp_url

    source = rtsp_url(camera.recorder, camera, stream=camera.live_stream) + "#media=video"
    name = stream_name(source)
    url = current_app.config["GO2RTC_URL"].rstrip("/") + "/api/streams"
    try:
        found = requests.get(url, params={"src": name}, timeout=TIMEOUT)
        if found.status_code == 404:
            # PATCH, а не PUT: PUT записал бы поток с паролем в файл настроек.
            found = requests.patch(url, params={"name": name, "src": source}, timeout=TIMEOUT)
        ok = found.ok
    except requests.RequestException:
        # Без текста исключения: в нём адрес запроса, то есть пароль регистратора.
        raise LiveError("go2rtc не отвечает") from None
    if not ok:
        raise LiveError(f"go2rtc не принял поток: {found.status_code}")
    return name
