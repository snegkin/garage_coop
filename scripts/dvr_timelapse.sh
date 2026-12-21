#!/bin/sh
# Обёртка для запуска dvr_timelapse.py (ролики из общих снимков) по cron.
#
# Пример строки в crontab (раз в сутки, сразу после полуночи):
#   2 0 * * * /path/to/project/scripts/dvr_timelapse.sh
#
# Лог — <INSTANCE_DIR>/logs/dvr_timelapse.log.

set -eu

. "$(dirname "$0")/_common.sh"

run_locked dvr_timelapse
