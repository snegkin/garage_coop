"""
Выгрузка видео из архива регистратора в .mp4 вручную (и проверка цепочки,
которой потом будет пользоваться очередь запросов видео):

    venv/bin/python scripts/dvr_video_fetch.py --camera 1 \\
        --from "2026-12-12 22:46" --to "2026-12-12 22:48" --out /tmp/video.mp4
    venv/bin/python scripts/dvr_video_fetch.py --camera 1 --from … --to … --list   # только записи

--camera — id камеры (DvrCamera) из «Видеонаблюдения». Канал DVRIP = канал
камеры − 1 (в RTSP регистратор считает с 1, в архиве с 0). Время — местное
время регистратора. Регистратор — по адресу из настроек, порт DVRIP 34567 (по
VPN, см. scripts/lan_vpn). Сырая выгрузка кладётся рядом с --out и удаляется.
"""
import argparse
import datetime as dt
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app, database, dvr_video  # noqa: E402
from app.bank_api import crypto  # noqa: E402
from app.dvrip import DEFAULT_PORT, DvripClient, DvripError  # noqa: E402
from app.models import DvrCamera  # noqa: E402


def parse_time(value: str) -> dt.datetime:
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return dt.datetime.strptime(value, fmt)
        except ValueError:
            pass
    raise argparse.ArgumentTypeError(f"время в виде «ГГГГ-ММ-ДД ЧЧ:ММ»: {value}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Видео из архива регистратора в .mp4")
    parser.add_argument("--camera", type=int, required=True, help="id камеры (DvrCamera)")
    parser.add_argument("--from", dest="begin", type=parse_time, required=True)
    parser.add_argument("--to", dest="end", type=parse_time, required=True)
    parser.add_argument("--out", help="куда сохранить .mp4")
    parser.add_argument("--list", action="store_true", help="только показать записи за интервал")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args()
    if args.end <= args.begin:
        parser.error("--to должно быть позже --from")
    if not args.list and not args.out:
        parser.error("нужен --out или --list")

    app = create_app()
    with app.app_context():
        camera = database.db_session.get(DvrCamera, args.camera)
        if camera is None:
            print(f"Камеры id={args.camera} нет", file=sys.stderr)
            return 2
        recorder = camera.recorder
        host, user = recorder.host, recorder.username or "admin"
        password = crypto.decrypt(recorder.password_encrypted) or ""
        channel, label = camera.channel - 1, camera.label

    try:
        with DvripClient(host, args.port, user, password, timeout=20) as client:
            files = client.query_files(channel, args.begin, args.end)
            print(f"{label} (канал {channel}): записей {len(files)}")
            for f in files:
                print(f"  {f['begin']:%d.%m %H:%M:%S} – {f['end']:%H:%M:%S}  {f['size_kb'] / 1024:.0f} МБ")
            if args.list or not files:
                return 0 if files or args.list else 1
            raw = args.out + ".raw"
            started = time.monotonic()
            with open(raw, "wb") as out:
                size = client.download(channel, args.begin, args.end, out,
                                       deadline=started + 3 * 3600)
            took = time.monotonic() - started
            print(f"Выгружено {size / 1048576:.1f} МБ за {took:.0f} с ({size / 1048576 / max(took, 0.1):.2f} МБ/с)")
    except DvripError as exc:
        print(f"Регистратор: {exc}", file=sys.stderr)
        return 1

    try:
        info = dvr_video.to_mp4(raw, args.begin, args.end, args.out)
    except (ValueError, RuntimeError) as exc:
        print(f"Сборка .mp4: {exc}", file=sys.stderr)
        return 1
    finally:
        os.remove(raw)
    print(f"Готово: {args.out}, {os.path.getsize(args.out) / 1048576:.1f} МБ, "
          f"{info.video_codec} {info.fps} к/с, звук: {info.audio_codec or 'нет'}")
    for b, e in info.segments:
        print(f"  запись {b:%H:%M:%S} – {e:%H:%M:%S}")
    print(f"Записано {info.recorded_seconds // 60} мин {info.recorded_seconds % 60} с "
          f"из {int((args.end - args.begin).total_seconds()) // 60} мин")
    return 0


if __name__ == "__main__":
    sys.exit(main())
