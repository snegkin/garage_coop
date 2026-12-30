"""
Суточные ролики из снимков каждой камеры (app/dvr_timelapse.py). По cron раз в час через
scripts/dvr_timelapse.sh: к ролику за сегодня дописываются новые кадры, первый
запуск после полуночи дописывает вчерашний.

Запуск вручную: python3 scripts/dvr_timelapse.py
"""
import datetime as dt
import os
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app, database, dvr_timelapse  # noqa: E402
from app.models import DvrRecorder  # noqa: E402


def _stamp() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def main() -> int:
    os.nice(19)  # ffmpeg наследует: сайт важнее роликов
    app = create_app()
    with app.app_context():
        if shutil.which("ffmpeg") is None:
            print(f"[{_stamp()}] ffmpeg не найден — ролики не собрать.", file=sys.stderr)
            return 1
        failed = False
        for recorder in database.db_session.query(DvrRecorder).order_by(DvrRecorder.id).all():
            dvr_timelapse.cleanup(recorder.id, {camera.id for camera in recorder.cameras})
            built = 0
            for camera in recorder.cameras:
                try:
                    built += dvr_timelapse.update(recorder.id, camera.id)
                except Exception as exc:  # сбой одной камеры не мешает остальным
                    failed = True
                    print(f"[{_stamp()}] {recorder.name} / {camera.label}: не удалось собрать ролик: {exc}",
                          file=sys.stderr)
            print(f"[{_stamp()}] {recorder.name}: собрано или дополнено роликов: {built}.")
        return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
