#!/bin/sh
# WireGuard роутера кооператива (openwrt.sh) — внутри HTTPS к сайту кооператива.
# Для LTE с белыми списками: UDP до сервера оператор не пропускает, а сайт по
# 443 открывается. На роутере от root, после openwrt.sh:
#   sh openwrt_https.sh <домен сайта> <путь> <https_id>  — включить
#   sh openwrt_https.sh off                              — вернуть WireGuard напрямую
# Домен — тот, что пропускает оператор (в Punycode); путь — lan_vpn_https_path,
# https_id — из lan_vpn_peers (deployment/ansible).
# Ставит xray и свою службу coop-tunnel (от подписок RF5G Toolbox не зависит):
# WireGuard шлёт пакеты на 127.0.0.1:51821, xray — по WebSocket на сервер.
# Адреса, ключи и файрвол туннеля прежние.
# Ставит и coop-time: время — из заголовка Date сайта. NTP (UDP) белые списки не
# пропускают, батарейки у часов роутера нет, а WireGuard отвергает подключение,
# если часы ушли назад. Роутер раздаёт время камерам по NTP (адрес — сам роутер).
set -eu
DIR=/etc/coop-tunnel; PORT=51821; WG_PORT=51820
uci -q get network.wgserver >/dev/null || { echo "Сначала openwrt.sh: нет network.wgserver" >&2; exit 1; }

if [ "${1:-}" = off ]; then
    [ -s $DIR/direct_host ] || { echo "Прежний адрес сервера неизвестен ($DIR/direct_host)" >&2; exit 1; }
    uci set network.wgserver.endpoint_host="$(cat $DIR/direct_host)"
    uci set network.wgserver.endpoint_port=$WG_PORT
    uci -q delete network.wgcoop.nohostroute || true
    uci commit network
    /etc/init.d/coop-tunnel disable; /etc/init.d/coop-tunnel stop
    ifdown wgcoop; ifup wgcoop
    echo "WireGuard снова напрямую: $(cat $DIR/direct_host):$WG_PORT"
    exit 0
fi

DOMAIN="${1:?домен сайта}"; WSPATH="${2:?путь}"; ID="${3:?https_id}"
if ! command -v xray >/dev/null; then
    if command -v apk >/dev/null; then apk update; apk add xray-core; else opkg update; opkg install xray-core; fi
    # своя служба пакета не нужна
    /etc/init.d/xray disable 2>/dev/null || true
    /etc/init.d/xray stop 2>/dev/null || true
fi

command -v curl >/dev/null || { if command -v apk >/dev/null; then apk add curl; else opkg update; opkg install curl; fi; }

mkdir -p $DIR; chmod 700 $DIR
cur="$(uci get network.wgserver.endpoint_host)"
[ "$cur" = 127.0.0.1 ] || echo "$cur" > $DIR/direct_host

# tcpUserTimeout и keepalive: LTE обрывает связь молча, без них соединение
# висело бы минутами. COOP_TUNNEL_IFACE — только через этот интерфейс (проверка LTE).
umask 077
cat > $DIR/config.json <<EOF
{
  "log": {"loglevel": "warning", "access": "none"},
  "inbounds": [{
    "tag": "wg", "listen": "127.0.0.1", "port": $PORT, "protocol": "dokodemo-door",
    "settings": {"address": "127.0.0.1", "port": $WG_PORT, "network": "udp"}
  }],
  "outbounds": [{
    "tag": "server", "protocol": "vless",
    "settings": {"vnext": [{"address": "$DOMAIN", "port": 443,
      "users": [{"id": "$ID", "encryption": "none"}]}]},
    "streamSettings": {
      "network": "ws", "security": "tls",
      "tlsSettings": {"serverName": "$DOMAIN"},
      "wsSettings": {"path": "$WSPATH", "host": "$DOMAIN"},
      "sockopt": {${COOP_TUNNEL_IFACE:+"\"interface\": \"$COOP_TUNNEL_IFACE\", "}"tcpKeepAliveIdle": 15, "tcpKeepAliveInterval": 5, "tcpUserTimeout": 20000}
    }
  }]
}
EOF
xray run -test -c $DIR/config.json >/dev/null || { echo "xray не принял настройки:" >&2; xray run -test -c $DIR/config.json >&2; exit 1; }

cat > /etc/init.d/coop-tunnel <<'EOF'
#!/bin/sh /etc/rc.common
# WireGuard внутри HTTPS (garage_coop, scripts/lan_vpn/openwrt_https.sh)
USE_PROCD=1
START=98
start_service() {
	procd_open_instance
	procd_set_param command /usr/bin/xray run -c /etc/coop-tunnel/config.json
	procd_set_param respawn 3600 5 0
	procd_set_param stdout 1
	procd_set_param stderr 1
	procd_close_instance
}
EOF
chmod 755 /etc/init.d/coop-tunnel
for f in $DIR/ /etc/init.d/coop-tunnel /usr/bin/coop-time /etc/hotplug.d/iface/91-coop-time; do grep -qx "$f" /etc/sysupgrade.conf || echo "$f" >> /etc/sysupgrade.conf; done
/etc/init.d/coop-tunnel enable; /etc/init.d/coop-tunnel restart

echo "$DOMAIN" > $DIR/domain
cat > /usr/bin/coop-time <<'EOF'
#!/bin/sh
# Время из заголовка Date сайта кооператива (openwrt_https.sh). -k: при сбитых
# часах сертификат не проверить. Соединения проходят не с первого раза — повторы.
exec 9>/var/lock/coop-time; flock -n 9 || exit 0
D=$(cat /etc/coop-tunnel/domain) || exit 1
n=0
while [ $n -lt 15 ]; do
	n=$((n + 1))
	h=$(curl -s -k -m 8 -o /dev/null -D - "https://$D/" | tr -d '\r' | sed -n 's/^[Dd]ate: //p' | head -1)
	t=$(date -u -D '%a, %d %b %Y %H:%M:%S GMT' -d "$h" +%s 2>/dev/null)
	if [ -n "$h" ] && [ -n "$t" ]; then
		d=$((t - $(date +%s)))
		[ $d -ge -2 ] && [ $d -le 2 ] && exit 0
		date -u -s "@$t" >/dev/null && logger -t coop-time "часы поправлены на $d с"
		exit 0
	fi
	sleep 3
done
logger -t coop-time "сайт не ответил — время не проверено"
exit 1
EOF
chmod 755 /usr/bin/coop-time
cat > /etc/hotplug.d/iface/91-coop-time <<'EOF'
[ "$ACTION" = ifup ] || exit 0
case "$INTERFACE" in loopback|lan|wgcoop) ;; *) (sleep 3; /usr/bin/coop-time) </dev/null >/dev/null 2>&1 & ;; esac
EOF
crontab -l 2>/dev/null | grep -q coop-time || { crontab -l 2>/dev/null; echo '*/10 * * * * /usr/bin/coop-time'; } | crontab -
/etc/init.d/cron restart
# без списка серверов ntpd раздаёт часы роутера (с серверами, но без ответа от
# них — помечал бы время как неточное, и камеры его не взяли бы)
uci set system.ntp.enabled=1
uci set system.ntp.enable_server=1
uci set system.ntp.use_dhcp=0
uci set system.ntp.interface=lan
uci -q delete system.ntp.server || true
uci commit system
/etc/init.d/sysntpd restart

uci set network.wgserver.endpoint_host=127.0.0.1
uci set network.wgserver.endpoint_port=$PORT
uci set network.wgcoop.nohostroute=1       # маршрут до 127.0.0.1 через аплинк не нужен
uci commit network
ifdown wgcoop; ifup wgcoop

SRV="$(uci get network.wgserver.allowed_ips | sed 's,/.*,,')"
for i in 1 2 3 4 5 6 7 8 9 10; do
    sleep 3
    ping -c 1 -W 3 "$SRV" >/dev/null 2>&1 && { echo "Работает: $SRV отвечает через https://$DOMAIN"; exit 0; }
done
echo "За 30 с $SRV не ответил. Журнал: logread | grep xray; вернуть напрямую: sh openwrt_https.sh off" >&2
exit 1
