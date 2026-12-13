#!/bin/sh
# Обёртка для запуска dvr_video.py (очередь запросов видео из архива
# регистратора) по cron раз в минуту.
#
# Лог — <INSTANCE_DIR>/logs/dvr_video.log. Блокировка — только своя
# (flock на dvr_video.lock), без общей серверной COOP_CRON_LOCK: выгрузка
# часа видео идёт 10–20 минут, под общей блокировкой остальные скрипты
# (банк, eWeLink, почта) ждали бы её и пропускали запуски.
#
# Приложение поднимается (~120 МБ) только когда есть работа: в очереди
# есть запрос или пора удалить видео с истёкшей ссылкой — проверка
# sqlite3 по файлу БД. Нет sqlite3 или таблицы — запускаем как обычно.

set -eu

. "$(dirname "$0")/_common.sh"

db="$INSTANCE_DIR/coop.db"
case "${DATABASE_URL:-}" in sqlite:///*) db="${DATABASE_URL#sqlite:///}";; esac
if command -v sqlite3 >/dev/null 2>&1 && [ -f "$db" ]; then
    work=$(sqlite3 "file:$db?mode=ro" "SELECT count(*) FROM dvr_video_request
        WHERE status IN ('queued', 'running') OR (status = 'ready' AND expires_at <= datetime('now'))" 2>/dev/null || echo 1)
    [ "$work" = 0 ] && exit 0
fi

unset COOP_CRON_LOCK
run_locked dvr_video
