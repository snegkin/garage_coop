"""
RTSP-проверка камер для scripts/lan_vpn/diagnose.sh: запускается на сервере
в venv сайта (diagnose.sh передаёт этот файл по ssh на stdin, деплой не
нужен), пароль регистратора расшифровывает сам сайт и в вывод не попадает.

Проверяются камеры с устаревшим кадром (старше STALE_MINUTES) или с
ошибкой съёмки; RTSP_ALL=1 — все. Для каждой: основной поток так же, как
его снимает scripts/dvr_snapshot.py, при сбое — дополнительный (stream=1),
и время конца последней записи архива канала по DVRIP: архив пишется —
камера отдаёт поток регистратору, и виновата раздача RTSP самого
регистратора; не пишется — камера или её связь с регистратором. Если камера привязана к
объекту схемы с IP и сама не отвечает на ping, виновата она, что бы ни
показывал архив (последний кусок записи мог закончиться только что).

Вывод: строки для человека ("  ...") и машинные строки RTSP_VERDICT=...
для раздела «Вывод» diagnose.sh. Только читает, ничего не меняет.
"""
import datetime as dt
import os
import shutil
import subprocess
import sys

STALE_MINUTES = 30
PROBE_TIMEOUT = 15
ARCHIVE_FRESH = dt.timedelta(minutes=15)


def classify(returncode: int | None, stderr: str) -> str:
    """Итог одной попытки ffmpeg по его отладочному выводу (-loglevel debug).
    returncode=None — ffmpeg убит по таймауту."""
    if returncode == 0:
        return "ok"
    if "401 Unauthorized" in stderr:
        return "auth"
    if "404 Not Found" in stderr or "454 Session Not Found" in stderr:
        return "notfound"
    if "Connection refused" in stderr:
        return "refused"
    if "No route to host" in stderr or "Connection timed out" in stderr:
        return "unreachable"
    if "m=video" in stderr:
        # DESCRIBE отработал (SDP получен), а кадра нет: зависшая раздача.
        return "no_video"
    if returncode is None:
        return "no_describe"
    return "error"


LABELS = {
    "ok": "кадр есть",
    "auth": "регистратор не принял логин/пароль (401)",
    "notfound": "нет такого канала/потока (404)",
    "refused": "RTSP-порт закрыт (connection refused)",
    "unreachable": "адрес недоступен",
    "no_video": "описание потока есть, видео нет",
    "no_describe": "нет ответа на RTSP-запрос",
    "error": "ошибка ffmpeg",
}


def probe(url: str) -> tuple[str, float]:
    start = dt.datetime.now()
    try:
        r = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "debug", "-rtsp_transport", "tcp",
             "-i", url, "-frames:v", "1", "-f", "null", "-"],
            capture_output=True, stdin=subprocess.DEVNULL, timeout=PROBE_TIMEOUT,
        )
        code, err = r.returncode, r.stderr
    except subprocess.TimeoutExpired as exc:
        code, err = None, exc.stderr or b""
    seconds = (dt.datetime.now() - start).total_seconds()
    return classify(code, err.decode("utf-8", errors="replace")), seconds


def describe(status: str, seconds: float) -> str:
    if status == "ok":
        return f"кадр есть ({seconds:.1f} с)"
    if status in ("no_video", "no_describe"):
        return f"{LABELS[status]} (ждали {seconds:.0f} с)"
    return LABELS[status]


def archive_end(recorder, password: str, channels: list[int]) -> dict[int, dt.datetime | None] | str:
    """Конец последней записи архива по каналам (RTSP-нумерация, с 1).
    Строка — ошибка DVRIP (у регистратора может и не быть этого протокола)."""
    from app.dvrip import DvripClient, DEFAULT_PORT
    now = dt.datetime.now()
    result: dict[int, dt.datetime | None] = {}
    try:
        with DvripClient(recorder.host, DEFAULT_PORT, recorder.username or "admin", password, timeout=10) as client:
            for ch in channels:
                files = client.query_files(ch - 1, now - dt.timedelta(hours=3), now + dt.timedelta(hours=1))
                result[ch] = max((f["end"] for f in files), default=None)
    except Exception as exc:  # диагностика не должна падать из-за архива
        return str(exc) or exc.__class__.__name__
    return result


def dead_ip(camera) -> str | None:
    """IP камеры со схемы территории, если сайт её видит, а она не отвечает."""
    from app import database
    from app.garage_map_devices import _ping, reachable_ip
    from app.models import GarageMapObject
    obj = database.db_session.query(GarageMapObject).filter(GarageMapObject.dvr_camera_id == camera.id).first()
    ip = reachable_ip(obj) if obj is not None else None
    return ip if ip and not (_ping(ip) or _ping(ip)) else None


def main() -> int:
    from app import create_app, database
    from app.bank_api import crypto
    from app.models import DvrCamera
    from app.surveillance import rtsp_url

    probe_all = os.environ.get("RTSP_ALL") == "1"
    app = create_app()
    with app.app_context():
        if shutil.which("ffmpeg") is None:
            print("  ffmpeg на сервере не найден — RTSP не проверить")
            print("RTSP_VERDICT=На сервере нет ffmpeg — кадры с камер не снимаются (apt install ffmpeg).")
            return 0
        cutoff = dt.datetime.now(dt.UTC).replace(tzinfo=None) - dt.timedelta(minutes=STALE_MINUTES)
        cameras = database.db_session.query(DvrCamera).order_by(DvrCamera.recorder_id, DvrCamera.sort_order, DvrCamera.id).all()
        stale = {c.id for c in cameras if c.last_error or not c.last_snapshot_at or c.last_snapshot_at < cutoff}
        if not probe_all:
            cameras = [c for c in cameras if c.id in stale]
        if not cameras:
            print("  кадры свежие — RTSP не проверялся (RTSP_ALL=1 — проверить все камеры)")
            return 0

        by_recorder: dict[int, list] = {}
        for c in cameras:
            by_recorder.setdefault(c.recorder_id, []).append(c)

        for cams in by_recorder.values():
            rec = cams[0].recorder
            password = crypto.decrypt(rec.password_encrypted) or ""
            print(f"  регистратор «{rec.name}» {rec.host}:{rec.port}")
            results = {}
            for c in cams:
                main_st, main_s = probe(rtsp_url(rec, c))
                line = f"    {c.label:<10} основной поток: {describe(main_st, main_s)}"
                sub_st = None
                if main_st != "ok" and c.stream != 1:
                    orig = c.stream
                    c.stream = 1  # только для URL, в БД не пишется (rollback ниже)
                    sub_st, sub_s = probe(rtsp_url(rec, c))
                    c.stream = orig
                    line += f"; дополнительный: {describe(sub_st, sub_s)}"
                print(line)
                results[c] = (main_st, sub_st)
            database.db_session.rollback()

            failed = {c: r for c, r in results.items() if r[0] != "ok"}
            recovered = [c for c, r in results.items() if r[0] == "ok" and c.id in stale]
            if recovered:
                print("RTSP_VERDICT=RTSP регистратора «%s» сейчас отдаёт кадры (%s), а на сайте кадр устарел — сбой "
                      "прошёл; если кадр не обновится за 5 мин, смотреть cron и instance/logs/dvr_snapshot.log."
                      % (rec.name, ", ".join(c.label for c in recovered)))
            if not failed:
                continue

            statuses = {r[0] for r in failed.values()}
            names = ", ".join(c.label for c in failed)
            if statuses & {"auth"}:
                print(f"RTSP_VERDICT=Регистратор «{rec.name}» не принимает логин/пароль сайта — пароль на регистраторе "
                      f"сменили? Обновить в настройках видеонаблюдения на сайте.")
            if statuses & {"refused", "unreachable"}:
                print(f"RTSP_VERDICT=RTSP-порт {rec.host}:{rec.port} регистратора «{rec.name}» не отвечает — "
                      f"RTSP выключен в настройках регистратора или он завис (перезагрузить).")
            if statuses & {"notfound"}:
                print(f"RTSP_VERDICT=Регистратор «{rec.name}» не знает канал/поток у {names} — проверить номера каналов на сайте.")
            if statuses & {"no_describe"}:
                print(f"RTSP_VERDICT=Регистратор «{rec.name}» открывает RTSP-порт, но не отвечает на запросы ({names}) — "
                      f"завис, перезагрузить.")

            hung = [c for c, r in failed.items() if r[0] == "no_video"]
            for c in list(hung):
                ip = dead_ip(c)
                if ip:
                    hung.remove(c)
                    print(f"RTSP_VERDICT={c.label}: сама камера {ip} не отвечает — её питание или Wi-Fi/кабель, "
                          f"регистратор ни при чём.")
            if hung:
                arch = archive_end(rec, password, [c.channel for c in hung])
                if isinstance(arch, str):
                    print(f"    архив по DVRIP не прочитать: {arch}")
                    writing, silent = [], []
                else:
                    now = dt.datetime.now()
                    writing = [c for c in hung if arch.get(c.channel) and now - arch[c.channel] < ARCHIVE_FRESH]
                    silent = [c for c in hung if c not in writing]
                    for c in hung:
                        end = arch.get(c.channel)
                        print(f"    {c.label:<10} архив: " + (f"последняя запись до {end:%d.%m %H:%M}" if end else "записей за 3 ч нет"))
                sub_ok = [c for c in hung if failed[c][1] == "ok"]
                if writing:
                    print(f"RTSP_VERDICT=Регистратор «{rec.name}»: по {', '.join(c.label for c in writing)} описание "
                          f"потока есть, видео нет, а архив пишется — зависла RTSP-раздача регистратора, "
                          f"перезагрузить регистратор." + (" Дополнительный поток при этом идёт — поэтому в приложении видно."
                                                         if set(sub_ok) & set(writing) else ""))
                if silent:
                    print(f"RTSP_VERDICT=Регистратор «{rec.name}»: {', '.join(c.label for c in silent)} — видео нет и архив "
                          f"не пишется: камера не отдаёт поток регистратору (питание/кабель/зависание камеры).")
                if not writing and not silent:
                    print(f"RTSP_VERDICT=Регистратор «{rec.name}»: по {names} описание потока есть, видео нет — "
                          f"вероятно, зависла RTSP-раздача, перезагрузить регистратор.")
            if statuses == {"error"}:
                print(f"RTSP_VERDICT=ffmpeg не снял кадр с {names} по непонятной причине — запустить scripts/dvr_snapshot.py вручную.")
    return 0


if __name__ == "__main__":
    sys.path.insert(0, os.getcwd())
    sys.exit(main())
