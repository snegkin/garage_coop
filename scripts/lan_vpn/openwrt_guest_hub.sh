#!/bin/sh
# Общий гостевой шлюз кооператива на OpenWrt: одна гостевая подсеть на все
# хотспоты, адрес телефона при переходе между ними не меняется.
# Хотспоты подключаются туннелями VXLAN внутри основной сети: метки VLAN на
# коммутаторах не нужны (на MT7628 метка ставится на весь порт и роняет сеть).
# Запускать на шлюзе от root:
#   sh openwrt_guest_hub.sh <подсеть /24 без последнего числа> <DNS> <IP хотспота>...
#   sh openwrt_guest_hub.sh 192.168.20 192.168.2.1 192.168.2.150 192.168.2.152
# Нужны пакеты vxlan и kmod-vxlan. Wi-Fi и адрес lan скрипт не трогает.
# Номер туннеля (vid) — последнее число адреса хотспота. Повторный запуск
# переписывает список хотспотов. Копии: /etc/config/*.bak-hub-<дата>.
set -eu
NET="${1:?подсеть, например 192.168.20}"; DNS="${2:?адрес DNS}"; shift 2
[ $# -gt 0 ] || { echo "нужен хотя бы один хотспот" >&2; exit 1; }
[ -f /lib/netifd/proto/vxlan.sh ] || { echo "нет пакета vxlan" >&2; exit 1; }
STAMP=$(date +%F-%H%M)
for c in network dhcp firewall; do cp /etc/config/$c /etc/config/$c.bak-hub-$STAMP; done

# прежние туннели — убрать, список пишется заново
for s in $(uci show network | sed -n "s/^network\.\(gv[0-9_a-z]*\)=.*/\1/p"); do uci delete network.$s; done

uci set network.guest_br=device
uci set network.guest_br.name=br-guest
uci set network.guest_br.type=bridge
uci set network.guest_br.bridge_empty=1
uci -q delete network.guest_br.ports || true
uci set network.guest=interface
uci set network.guest.proto=static
uci set network.guest.device=br-guest
uci set network.guest.ipaddr="$NET.1"
uci set network.guest.netmask=255.255.255.0
for ip in "$@"; do
    n=${ip##*.}; i=gv$n
    uci set network.$i=interface
    uci set network.$i.proto=vxlan
    uci set network.$i.peeraddr="$ip"
    uci set network.$i.tunlink=lan
    uci set network.$i.port=4789
    uci set network.$i.vid="$n"
    uci set network.$i.mtu=1450
    uci add_list network.guest_br.ports=$i
done

uci set dhcp.guest=dhcp
uci set dhcp.guest.interface=guest
uci set dhcp.guest.start=50
uci set dhcp.guest.limit=200
uci set dhcp.guest.leasetime=2h
uci -q delete dhcp.guest.dhcp_option || true
uci add_list dhcp.guest.dhcp_option=26,1450
uci -q get dhcp.@dnsmasq[0].server | grep -qw "$DNS" || uci add_list dhcp.@dnsmasq[0].server="$DNS"

uci set firewall.guest=zone
uci set firewall.guest.name=guest
uci set firewall.guest.network=guest
uci set firewall.guest.input=REJECT
uci set firewall.guest.output=ACCEPT
uci set firewall.guest.forward=REJECT
uci set firewall.guest.mtu_fix=1
uci set firewall.guest_out=forwarding
uci set firewall.guest_out.src=guest
uci set firewall.guest_out.dest=lan
uci set firewall.guest_dns=rule
uci set firewall.guest_dns.name=Guest-DHCP-DNS
uci set firewall.guest_dns.src=guest
uci set firewall.guest_dns.proto='tcp udp'
uci set firewall.guest_dns.dest_port='53 67'
uci set firewall.guest_dns.target=ACCEPT
uci set firewall.guest_priv=rule
uci set firewall.guest_priv.name=Guest-Block-Private
uci set firewall.guest_priv.src=guest
uci set firewall.guest_priv.dest=lan
uci set firewall.guest_priv.dest_ip='192.168.0.0/16 172.16.0.0/12 10.0.0.0/8'
uci set firewall.guest_priv.proto=all
uci set firewall.guest_priv.target=REJECT
uci set firewall.guest_nat=nat
uci set firewall.guest_nat.name=Guest-NAT
uci set firewall.guest_nat.src=lan
uci set firewall.guest_nat.src_ip="$NET.0/24"
uci set firewall.guest_nat.proto=all
uci set firewall.guest_nat.target=MASQUERADE

# гости разных хотспотов друг друга не видят; option isolate netifd к туннелям
# не применяет, поэтому — при подъёме каждого
cat > /etc/hotplug.d/iface/90-coop-guest-isolate <<'H'
[ "$ACTION" = ifup ] || exit 0
case "$INTERFACE" in guest|gv[0-9]*) ;; *) exit 0 ;; esac
for t in 1 2 3 4 5; do
    ok=1
    for d in /sys/class/net/gv[0-9]*; do
        [ -e "$d/brport/isolated" ] && echo 1 > "$d/brport/isolated" || ok=0
    done
    [ $ok = 1 ] && break
    sleep 1
done
H
grep -q 90-coop-guest-isolate /etc/sysupgrade.conf || echo /etc/hotplug.d/iface/90-coop-guest-isolate >> /etc/sysupgrade.conf

uci commit
# новый протокол (vxlan) netifd видит только после полного перезапуска
if ubus call network get_proto_handlers | grep -q '"vxlan"'; then /etc/init.d/network reload
else /etc/init.d/network restart; fi
/etc/init.d/firewall reload
/etc/init.d/dnsmasq restart
echo "Гостевой шлюз $NET.1, хотспоты: $*"
