#!/usr/bin/env python3
"""
Подсчёт непрочитанных писем в почте правления и уведомление правлению о
новых — для запуска по cron (см. scripts/poll_mailbox.sh и
docs/deployment.md, раздел «Автоматизация»).

Сама логика — в app/mailbox.py:refresh_unread_counts (та же схема, что и у
app/notifications.py:run_board_chat_digest + scripts/board_chat_digest.py):
отдельный cron-скрипт, а не поход на IMAP/POP3 при каждом заходе на сайт —
подробности (почему нельзя считать на каждый HTTP-запрос, как эмулируется
статус для POP3, бутстрап истории) см. в докстринге той функции.

Запуск вручную:
    cd /path/to/project && python3 scripts/poll_mailbox.py
    python3 scripts/poll_mailbox.py --days 120   # счета из писем за 120 дней (разовый догон)
"""
import argparse
import datetime as dt
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app
from app.mailbox import refresh_unread_counts
from app.mail_invoices import import_mail_invoices


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--days", type=int, default=None, help="за сколько дней разбирать письма со счетами")
    args = parser.parse_args()
    app = create_app()
    with app.app_context():
        message = refresh_unread_counts()
        print(f"[{dt.datetime.now().isoformat(timespec='seconds')}] {message}")
        if message.startswith("Ошибка подключения"):
            return 1
        # Счета из писем (Озон, ТНС, Бегет) — app/mail_invoices.py.
        result = import_mail_invoices(args.days) if args.days else import_mail_invoices()
        print(f"[{dt.datetime.now().isoformat(timespec='seconds')}] {result}")
        return 0


if __name__ == "__main__":
    sys.exit(main())
