#!/usr/bin/env python3
"""
Копии настроек сетевого оборудования на OpenWrt — для запуска по cron раз
в сутки (scripts/backup_network.sh), до backup_offsite: свежие копии сразу
попадают во внешние бэкапы вместе с uploads/.

Копируются устройства схемы территории, подключённые в карточке
(«Снимать копии автоматически», GarageMapObject.net_backup). Новая версия
сохраняется, только если настройки изменились (app/net_backup.py). Ошибка
одного устройства не мешает остальным; если копия не снимается больше
трёх дней, администратор видит предупреждение на панели.

Запуск вручную:
    cd /path/to/project && python3 scripts/backup_network.py
"""
import datetime as dt
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app, net_backup  # noqa: E402
from app.garage_map_devices import lan_subnets  # noqa: E402


def main() -> int:
    app = create_app()
    with app.app_context():
        stamp = dt.datetime.now().isoformat(timespec="seconds")
        if not lan_subnets():
            print(f"[{stamp}] Сайт не видит локальную сеть территории (GARAGE_MAP_LAN_SUBNETS) — пропуск.")
            return 0
        done, changed, errors = net_backup.run_all()
        print(f"[{stamp}] Снято копий: {done}, изменились: {changed}, ошибок: {len(errors)}")
        for line in errors:
            print(f"  {line}")
        return 1 if errors and not done else 0


if __name__ == "__main__":
    sys.exit(main())
