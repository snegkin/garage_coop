#!/bin/sh
# Самолечение порта на роутере OpenWrt (Link1): если линк порта падает чаще
# LIMIT раз за 10 минут, сначала переподнять порт, а если и после этого
# мигает — перезагрузить роутер. Каждое действие — в журнал
# (тег coop-eth-watchdog), он уходит на сервер сайта.
# Зачем: у Link1 eth0 время от времени начинает мигать (раз в секунды),
# сеть территории пропадает, а лечит перезагрузка.
# Запускать на роутере от root:
#   sh openwrt_eth_watchdog.sh [порт] [падений за 10 мин]
#   sh openwrt_eth_watchdog.sh eth0 5
# Ставит /usr/sbin/coop-eth-watchdog, строку в crontab (раз в минуту) и
# сохранение обоих при перепрошивке (/etc/sysupgrade.conf). Повторный запуск
# обновляет. Удалить: строку coop-eth-watchdog из crontab -e.
# Не перезагружает чаще раза в 30 минут работы: после загрузки сначала
# только переподнимает порт.
set -eu
IF="${1:-eth0}"; LIMIT="${2:-5}"
[ -e "/sys/class/net/$IF/carrier_down_count" ] || { echo "нет счётчика падений у $IF" >&2; exit 1; }

cat > /usr/sbin/coop-eth-watchdog <<'EOF'
#!/bin/sh
# Самолечение порта (scripts/lan_vpn/openwrt_eth_watchdog.sh). Раз в минуту из cron.
IF="${1:-eth0}"; LIMIT="${2:-5}"
S=/tmp/coop-eth-watchdog; mkdir -p $S
now=$(cut -d. -f1 /proc/uptime)
cnt=$(cat /sys/class/net/$IF/carrier_down_count) || exit 0
echo "$now $cnt" >> $S/samples
awk -v n="$now" '$1 >= n - 660' $S/samples > $S/samples.tmp && mv $S/samples.tmp $S/samples
old=$(awk -v n="$now" '$1 >= n - 600 { print $2; exit }' $S/samples)
downs=$((cnt - ${old:-$cnt}))
[ "$downs" -gt "$LIMIT" ] || exit 0

bounced=$(cat $S/bounced 2>/dev/null || echo -100000)
log() { logger -t coop-eth-watchdog "$*"; }
if [ $((now - bounced)) -gt 1200 ]; then
    log "$IF: $downs падений линка за 10 мин — переподнимаю порт"
    ip link set "$IF" down; sleep 3; ip link set "$IF" up
    echo "$now" > $S/bounced
elif [ "$now" -ge 1800 ]; then
    log "$IF: $downs падений линка за 10 мин и после переподъёма порта — перезагрузка"
    sleep 2; reboot; exit 0
else
    log "$IF: $downs падений линка за 10 мин, порт уже переподнимал, перезагрузку не делаю: работает меньше 30 мин"
fi
# отсчёт заново: падения от самого переподъёма не считать
echo "$now $(cat /sys/class/net/$IF/carrier_down_count)" > $S/samples
EOF
chmod 755 /usr/sbin/coop-eth-watchdog

touch /etc/crontabs/root
sed -i '/coop-eth-watchdog/d' /etc/crontabs/root
echo "* * * * * /usr/sbin/coop-eth-watchdog $IF $LIMIT" >> /etc/crontabs/root
grep -qx /usr/sbin/coop-eth-watchdog /etc/sysupgrade.conf || echo /usr/sbin/coop-eth-watchdog >> /etc/sysupgrade.conf
# cron не пишет в журнал каждый запуск задачи (по умолчанию — строка в минуту)
uci set system.@system[0].cronloglevel=9
uci commit system
/etc/init.d/cron enable
/etc/init.d/cron restart
logger -t coop-eth-watchdog "самолечение $IF включено: больше $LIMIT падений за 10 мин"
echo "Самолечение $IF: больше $LIMIT падений линка за 10 мин — переподнять порт, не помогло — перезагрузка"
