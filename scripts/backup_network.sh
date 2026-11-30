#!/bin/sh
# Обёртка для запуска backup_network.py по cron (раз в сутки ночью).
#
# Пример строки в crontab:
#   30 2 * * * /path/to/project/scripts/backup_network.sh
#
# Лог — <INSTANCE_DIR>/logs/backup_network.log (ротация — rotate_log в _common.sh).

set -eu

. "$(dirname "$0")/_common.sh"

run_locked backup_network
