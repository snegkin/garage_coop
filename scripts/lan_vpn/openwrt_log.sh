#!/bin/sh
# Журнал узла OpenWrt кооператива (точка доступа, мост, репитер) — на сервер
# сайта через роутер с VPN (openwrt.sh пересылает UDP 514 по туннелю).
# Запускать на узле от root:
#   sh openwrt_log.sh <адрес роутера с VPN, видимый узлу>
# На сервере: /var/log/coop-routers/<адрес роутера в туннеле>-<имя узла>.log —
# имя узла (Система → Имя хоста) должно отличаться от остальных.
set -eu
RELAY="${1:?адрес роутера с VPN}"
NAME=$(uci -q get system.@system[0].hostname || echo OpenWrt)
[ "$NAME" = OpenWrt ] && echo "Внимание: имя узла OpenWrt — журналы одноимённых узлов сольются в один файл" >&2
uci set system.@system[0].log_ip="$RELAY"
uci set system.@system[0].log_port=514
uci set system.@system[0].log_proto=udp
uci commit system
/etc/init.d/log restart
logger -t coop-log "журнал $NAME → $RELAY"
echo "$NAME: журнал отправляется на $RELAY"
