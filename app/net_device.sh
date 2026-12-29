#!/bin/sh
# Поставлено сайтом кооператива (app/net_backup.py, INSTALL_SCRIPT). Ключ сайта
# запускает только этот файл: «status» — состояние устройства для страницы
# «Состояние сети», всё остальное — копия настроек. Только читает.
[ "$SSH_ORIGINAL_COMMAND" = status ] || exec sysupgrade -k -b -
echo "@@board"; ubus call system board
echo "@@info"; ubus call system info
for i in $(ubus call iwinfo devices 2>/dev/null | jsonfilter -e '@.devices[*]'); do
    [ -e "/sys/class/net/$i" ] || continue
    m=$(readlink "/sys/class/net/$i/master" 2>/dev/null)
    echo "@@wifi $i ${m##*/}"; ubus call iwinfo info "{\"device\":\"$i\"}"
    echo "@@assoc $i"; ubus call iwinfo assoclist "{\"device\":\"$i\"}" | grep -E '"(mac|signal|connected_time)":|^	*\{|^	*\}|results|^	*\]'
done
echo "@@arp"; awk 'NR > 1 && $3 != "0x0" { print $1, $4 }' /proc/net/arp
echo "@@leases"; [ ! -f /tmp/dhcp.leases ] || awk '{ print $3, $2, $4 }' /tmp/dhcp.leases
# падения линка за 10 минут — по метке ядра, как в scripts/lan_vpn/diagnose.sh
up=$(cut -d. -f1 /proc/uptime)
echo "@@linkdown"; logread 2>/dev/null | grep 'kernel: .*link down' | sed 's/.*\[ *\([0-9]*\)\..*/\1/' | awk -v t="$up" '$1 > t - 600' | wc -l
echo "@@end"
