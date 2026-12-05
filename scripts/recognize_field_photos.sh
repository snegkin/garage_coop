#!/bin/sh
# Обёртка для запуска recognize_field_photos.py по cron (каждую минуту):
#   * * * * * /path/to/project/scripts/recognize_field_photos.sh
# Логи — в <INSTANCE_DIR>/logs/recognize_field_photos.log.

set -eu

. "$(dirname "$0")/_common.sh"

run_locked recognize_field_photos
