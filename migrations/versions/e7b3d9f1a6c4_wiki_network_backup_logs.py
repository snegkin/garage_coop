"""wiki: копии настроек сети — страница в «Администрировании», запасной
RSA-ключ, журналы устройств на сайте

На странице «Копии настроек сетевого оборудования»: подключать можно и со
страницы «Администрирование» → «Копии настроек сети»; сайт ставит два ключа
(ed25519 и RSA — dropbear в прошивках для малой памяти без ed25519, тогда
«Устройство не пустило» при подошедшем пароле); новый раздел «Журналы
устройств» (rsyslog через роутер с VPN, «Логи» → «Сеть кооператива»).

Правка по фрагментам: если правление уже поменяло абзац, он остаётся как
есть. Прежний текст — в историю страницы (wiki_page_revision). Текст из
браузера бывает с CRLF — фрагменты ищутся в обоих вариантах.

Revision ID: e7b3d9f1a6c4
Revises: d5f1a3c9e2b7
Create Date: 2026-12-15 11:00:00.000000

"""
import datetime as dt
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'e7b3d9f1a6c4'
down_revision: Union[str, Sequence[str], None] = 'd5f1a3c9e2b7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


WIKI_SLUG = "kopii-nastroek-setevogo-oborudovaniya"

PAIRS = [
    (
        "1. Схема территории, карточка устройства, раздел «Копии настроек», «Снимать копии автоматически».",
        "1. «Администрирование» → «Копии настроек сети»: там все устройства со схемы сразу. Или схема территории, "
        "карточка устройства, раздел «Копии настроек». У нужного устройства — «Снимать копии автоматически».",
    ),
    (
        "Сайт зайдёт на устройство с этим паролем, допишет свой ключ в `/etc/dropbear/authorized_keys` и сразу снимет первую копию.",
        "Сайт зайдёт на устройство с этим паролем, допишет свои ключи в `/etc/dropbear/authorized_keys` и сразу снимет "
        "первую копию. Ключей два, ed25519 и RSA: в прошивках для устройств с маленькой памятью dropbear бывает собран "
        "без ed25519 и принимает только RSA.",
    ),
    (
        "| Устройство не пустило | устройство сбросили к заводским настройкам, ключа сайта на нём нет: подключите заново |",
        "| Устройство не пустило | устройство сбросили к заводским настройкам, ключа сайта на нём нет: подключите заново. "
        "Если это сразу после подключения, а пароль подошёл, на устройстве dropbear без ed25519 и стоит только ключ "
        "старой версии сайта: подключите заново, сайт добавит ключ RSA |",
    ),
    (
        "| ssh-ключ сайта и отпечатки ключей устройств | `instance/garage_map/`: `net_backup_key`, `known_hosts` |",
        "| ssh-ключи сайта и отпечатки ключей устройств | `instance/garage_map/`: `net_backup_key`, `net_backup_key_rsa`, `known_hosts` |",
    ),
    (
        "### Пароли устройств в вики\n",
        "### Журналы устройств\n\n"
        "Журнал OpenWrt хранится только в памяти устройства и пропадает при перезагрузке. Поэтому устройства "
        "отправляют журнал на сервер сайта, и там видно, что было перед сбоем: пропало питание (запись оборвалась "
        "молча), сбой (сообщения ядра), перезагрузка командой (`reboot`), мигающий порт (`link is down`).\n\n"
        "Журналы видит администратор: «Администрирование» → «Копии настроек сети» → «Логи», раздел «Сеть "
        "кооператива». Файл на каждое устройство, по его имени (Система → Имя хоста), поэтому имена у устройств "
        "должны быть разные. Ошибки и предупреждения подсвечены, есть поиск.\n\n"
        "Роутер с VPN шлёт журнал на сервер сам. Остальные устройства шлют его на роутер, роутер пересылает по VPN. "
        "Включить на устройстве (адрес роутера — тот, который устройству виден):\n\n"
        "```sh\n"
        "uci set system.@system[0].log_ip=АДРЕС_РОУТЕРА\n"
        "uci set system.@system[0].log_port=514\n"
        "uci set system.@system[0].log_proto=udp\n"
        "uci commit system && /etc/init.d/log restart\n"
        "```\n\n"
        "Настройка входит в копию настроек: после восстановления из копии устройство снова шлёт журнал.\n\n"
        "### Пароли устройств в вики\n",
    ),
]


def _apply(pairs, skip_done: bool = True) -> None:
    conn = op.get_bind()
    has_deleted = "deleted_at" in {c["name"] for c in sa.inspect(conn).get_columns("wiki_page")}
    query = "SELECT id, body, title, is_internal, updated_at, updated_by_id, created_at, author_id FROM wiki_page WHERE slug = :s"
    if has_deleted:
        query += " AND deleted_at IS NULL"
    row = conn.execute(sa.text(query), {"s": WIKI_SLUG}).first()
    if row is None or not row[1]:
        return
    body = row[1]
    crlf = "\r\n" in body
    for old, new in pairs:
        old_v, new_v = (old.replace("\n", "\r\n"), new.replace("\n", "\r\n")) if crlf else (old, new)
        if old_v in body and not (skip_done and new_v in body):
            body = body.replace(old_v, new_v, 1)
    if body == row[1]:
        return
    if "wiki_page_revision" in sa.inspect(conn).get_table_names():
        conn.execute(
            sa.text("INSERT INTO wiki_page_revision (page_id, title, body, is_internal, edited_at, edited_by_id, created_at) "
                    "VALUES (:p, :t, :b, :i, :e, :eb, :at)"),
            {"p": row[0], "t": row[2], "b": row[1], "i": bool(row[3]), "e": row[4] or row[6],
             "eb": row[5] if row[4] else row[7], "at": dt.datetime.utcnow()},
        )
    conn.execute(sa.text("UPDATE wiki_page SET body = :b WHERE id = :i"), {"b": body, "i": row[0]})


def upgrade() -> None:
    _apply(PAIRS)


def downgrade() -> None:
    # вставка содержит прежний текст целиком — проверка «уже сделано» тут мешает
    _apply([(new, old) for old, new in reversed(PAIRS)], skip_done=False)
