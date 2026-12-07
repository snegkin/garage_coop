#!/bin/sh
# Обёртка для запуска field_exchange.py по cron (каждую минуту):
#   * * * * * /path/to/project/scripts/field_exchange.sh
# Логи — в <INSTANCE_DIR>/logs/field_exchange.log.

set -eu

. "$(dirname "$0")/_common.sh"

run_locked field_exchange
