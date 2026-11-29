#!/usr/bin/env python3
"""
Назначить или снять администратора сайта (User.is_admin) с сервера — на
случай, когда через сайт это сделать некому: первый админ нового
кооператива, потерян доступ единственного админа, снять последнего админа
(сайт этого не даёт, см. persons.toggle_admin).

Использование (с env кооператива, как другие скрипты):
    python3 scripts/set_admin.py              # список админов
    python3 scripts/set_admin.py LOGIN        # назначить
    python3 scripts/set_admin.py LOGIN --off  # снять
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app, database, audit  # noqa: E402
from app.models import User  # noqa: E402


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Администратор сайта")
    parser.add_argument("username", nargs="?", help="логин учётной записи")
    parser.add_argument("--off", action="store_true", help="снять отметку администратора")
    args = parser.parse_args(argv)

    app = create_app()
    with app.app_context():
        s = database.db_session
        if not args.username:
            admins = s.query(User).filter(User.is_admin.is_(True)).order_by(User.username).all()
            for u in admins:
                print(f"{u.username}{'' if u.is_active else ' (доступ отключён)'}")
            if not admins:
                print("Администраторов нет.")
            return 0
        user = s.query(User).filter_by(username=args.username).first()
        if user is None:
            print(f"Учётная запись «{args.username}» не найдена.", file=sys.stderr)
            return 1
        want = not args.off
        if user.is_admin == want:
            print(f"«{user.username}» уже {'администратор' if want else 'не администратор'}.")
            return 0
        user.is_admin = want
        audit.record(
            "account.admin", entity_type="user", entity_id=user.id, actor=None,
            summary=f"«{user.username}» " + ("назначен администратором сайта" if want else "больше не администратор сайта")
                    + " (командой на сервере)",
        )
        s.commit()
        print(f"«{user.username}»: {'назначен администратором' if want else 'отметка администратора снята'}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
