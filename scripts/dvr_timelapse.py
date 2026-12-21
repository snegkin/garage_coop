"""
Ролики «сутки / неделя / месяц» из общих снимков регистраторов
(app/dvr_timelapse.py). По cron раз в сутки, сразу после полуночи, через
scripts/dvr_timelapse.sh: история общих снимков живёт 27 часов, позже
03:00 начало вчерашнего дня уже удалено.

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
            built, errors = dvr_timelapse.update(recorder.id)
            print(f"[{_stamp()}] {recorder.name}: собрано роликов: {len(built)}"
                  + (f" ({', '.join(built)})." if built else "."))
            for error in errors:
                failed = True
                print(f"[{_stamp()}] {recorder.name}: не удалось собрать ролик {error}", file=sys.stderr)
        return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
