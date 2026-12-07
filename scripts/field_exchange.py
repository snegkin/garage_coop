#!/usr/bin/env python3
"""
Записи правления из поля — для запуска по cron КАЖДУЮ МИНУТУ
(scripts/field_exchange.sh, docs/deployment.md, раздел «Автоматизация»):

  1. обмен через Яндекс Диск (app/disk_exchange.py:poll): файлы режима
     белых списков, которые телефоны положили на Диск, когда сайт не
     открывался, — вносятся, на Диск кладётся ответ со свежими данными.
     Без токена в настройках — ничего не делает.
  2. распознавание фото показаний без числа (app/offline_sync.py:
     recognize_queued) — в том числе только что пришедших с Диска.

Одним скриптом, чтобы приложение (~120 МБ) поднималось раз в минуту, а не
дважды. Заменил recognize_field_photos.py.

Запуск вручную:
    cd /path/to/project && python3 scripts/field_exchange.py
"""
import datetime as dt
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app
from app.disk_exchange import poll
from app.offline_sync import recognize_queued


def main() -> int:
    app = create_app()
    with app.app_context():
        stamp = dt.datetime.now().isoformat(timespec="seconds")
        files = poll()
        if files:  # раз в минуту — в лог только когда что-то было
            print(f"[{stamp}] Принято файлов с Диска: {files}.")
        done = recognize_queued()
        if done:
            print(f"[{stamp}] Распознано фото показаний: {done}.")
        return 0


if __name__ == "__main__":
    sys.exit(main())
