#!/bin/sh
# Сторож на устройстве OpenWrt: перезагрузка, если адрес не отвечает на ping.
# Запускать на устройстве от root (или с компьютера: ssh root@<адрес> sh -s < watchcat.sh):
#   sh watchcat.sh [адрес, по умолчанию 192.168.1.1] [срок, по умолчанию 5m]
# Параметры — как на репитере Восхода 192.168.1.7: ping раз в минуту, без
# ответа «срок» — перезагрузка (forcedelay 30 с — жёсткая, если мягкая зависла).
# Повторный запуск ничего не дублирует: правило одно, переписывается целиком.
set -eu
HOST="${1:-192.168.1.1}"; PERIOD="${2:-5m}"

if [ ! -x /etc/init.d/watchcat ]; then
    if command -v apk >/dev/null; then apk update && apk add watchcat
    else opkg update && opkg install watchcat; fi
fi
[ -f /etc/config/watchcat ] && cp /etc/config/watchcat /etc/config/watchcat.bak-$(date +%F-%H%M)
while uci -q delete watchcat.@watchcat[0]; do :; done
s=$(uci add watchcat watchcat)
uci set watchcat.$s.mode=ping_reboot
uci set watchcat.$s.pinghosts="$HOST"
uci set watchcat.$s.period="$PERIOD"
uci set watchcat.$s.pingperiod=1m
uci set watchcat.$s.forcedelay=30
uci set watchcat.$s.addressfamily=any
uci set watchcat.$s.pingsize=standard
uci commit watchcat
/etc/init.d/watchcat enable
/etc/init.d/watchcat restart
ping -c1 -W2 "$HOST" >/dev/null && echo "watchcat: $HOST отвечает, перезагрузка после $PERIOD без ответа" \
    || echo "ВНИМАНИЕ: $HOST сейчас не отвечает — устройство перезагрузится через $PERIOD"
