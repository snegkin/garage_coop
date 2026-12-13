"""
Очередь запросов видео из архива регистратора (app/dvr_video_requests.py):
удалить видео с истёкшей ссылкой, выгрузить запросы по очереди. По cron
раз в минуту через scripts/dvr_video.sh (своя блокировка: следующий запуск
не начнётся, пока идёт выгрузка).
"""
import datetime as dt
import os
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app, dvr_video_requests  # noqa: E402


def main() -> int:
    app = create_app()
    with app.app_context():
        stamp = dt.datetime.now().isoformat(timespec="seconds")
        if shutil.which("ffmpeg") is None:
            print(f"[{stamp}] ffmpeg не найден — видео не собрать.", file=sys.stderr)
            return 1
        done = dvr_video_requests.run_queue()  # сначала удаляет видео с истёкшей ссылкой
        if done:
            print(f"[{dt.datetime.now().isoformat(timespec='seconds')}] Выгружено запросов: {done}.")
        return 0


if __name__ == "__main__":
    sys.exit(main())
