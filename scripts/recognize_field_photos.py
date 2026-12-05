#!/usr/bin/env python3
"""
Распознавание фото счётчиков, присланных со страницы «Без сети» без числа
показаний, — для запуска по cron КАЖДУЮ МИНУТУ (scripts/recognize_field_photos.sh,
docs/deployment.md, раздел «Автоматизация»).

Сама логика — app/offline_sync.py:recognize_queued: записи со статусом
queued распознаются (OCR — несколько секунд на фото, поэтому не в запросе
приёма), уверенный результат вносится, сомнительный уходит на страницу
«Записи без сети» с фото и вариантами.

Запуск вручную:
    cd /path/to/project && python3 scripts/recognize_field_photos.py
"""
import datetime as dt
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app
from app.offline_sync import recognize_queued


def main() -> int:
    app = create_app()
    with app.app_context():
        done = recognize_queued()
        if done:  # раз в минуту — в лог только когда было что распознавать
            print(f"[{dt.datetime.now().isoformat(timespec='seconds')}] Распознано фото показаний: {done}.")
        return 0


if __name__ == "__main__":
    sys.exit(main())
