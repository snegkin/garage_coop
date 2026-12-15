#!/bin/sh
# Гостевая сеть Wi-Fi на хотспоте OpenWrt кооператива: членам кооператива —
# только интернет, без доступа к сети территории (регистратор, камеры,
# датчики, роутер) и к соседям по Wi-Fi.
# Запускать на хотспоте от root:
#   sh openwrt_guest.sh <SSID> <пароль> <подсеть /24 без последнего числа>
#   sh openwrt_guest.sh GM-Voshod 'пароль' 192.168.11
# Подсеть у каждого хотспота своя (Router-N — 192.168.(10+N)): свой DHCP и
# NAT в сеть кооператива, Link1 не нагружается. При переходе между
# хотспотами телефон получает новый адрес.
# Основную сеть (lan, её SSID для камер и датчиков) не трогает. Повторный
# запуск меняет SSID и пароль. Копии конфигов: /etc/config/*.bak-guest-<дата>.
set -eu
SSID="${1:?SSID}"; KEY="${2:?пароль}"; NET="${3:?подсеть, например 192.168.11}"
[ ${#KEY} -ge 8 ] || { echo "пароль — не короче 8 символов" >&2; exit 1; }
STAMP=$(date +%F-%H%M)
for c in network wireless dhcp firewall; do cp /etc/config/$c /etc/config/$c.bak-guest-$STAMP; done

# сеть: пустой мост br-guest, в него — гостевые SSID
if ! uci -q get network.guest >/dev/null; then
    d=$(uci add network device)
    uci set network.$d.name=br-guest
    uci set network.$d.type=bridge
    uci set network.$d.bridge_empty=1
    uci set network.guest=interface
    uci set network.guest.proto=static
    uci set network.guest.device=br-guest
fi
uci set network.guest.ipaddr="$NET.1"
uci set network.guest.netmask=255.255.255.0

# Wi-Fi: на каждом радио, изоляция клиентов
for radio in $(uci show wireless | sed -n "s/^wireless\.\([^.=]*\)=wifi-device$/\1/p"); do
    i=guest_$radio
    uci set wireless.$i=wifi-iface
    uci set wireless.$i.device=$radio
    uci set wireless.$i.network=guest
    uci set wireless.$i.mode=ap
    uci set wireless.$i.ssid="$SSID"
    uci set wireless.$i.encryption=sae-mixed
    uci set wireless.$i.key="$KEY"
    uci set wireless.$i.isolate=1
    uci set wireless.$i.disabled=0
done

# DHCP и DNS для гостей — сам хотспот; DNS он спрашивает у шлюза сети (Link1)
uci set dhcp.guest=dhcp
uci set dhcp.guest.interface=guest
uci set dhcp.guest.start=100
uci set dhcp.guest.limit=150
uci set dhcp.guest.leasetime=2h
GW=$(uci -q get network.lan.gateway || true)
if [ -n "$GW" ] && [ -z "$(uci -q get network.lan.dns)" ] && ! uci -q get dhcp.@dnsmasq[0].server | grep -qw "$GW"; then
    uci add_list dhcp.@dnsmasq[0].server="$GW"
fi

# файрвол: гостям — DHCP, DNS и интернет через сеть кооператива; частные сети закрыты
if ! uci show firewall | grep -q "name='guest'"; then
    z=$(uci add firewall zone)
    uci set firewall.$z.name=guest
    uci set firewall.$z.network=guest
    uci set firewall.$z.input=REJECT
    uci set firewall.$z.output=ACCEPT
    uci set firewall.$z.forward=REJECT
    f=$(uci add firewall forwarding)
    uci set firewall.$f.src=guest
    uci set firewall.$f.dest=lan
    r=$(uci add firewall rule)
    uci set firewall.$r.name=Guest-DHCP-DNS
    uci set firewall.$r.src=guest
    uci set firewall.$r.proto='tcp udp'
    uci add_list firewall.$r.dest_port=53
    uci add_list firewall.$r.dest_port=67
    uci set firewall.$r.target=ACCEPT
    r=$(uci add firewall rule)
    uci set firewall.$r.name=Guest-Block-Private
    uci set firewall.$r.src=guest
    uci set firewall.$r.dest=lan
    uci add_list firewall.$r.dest_ip=192.168.0.0/16
    uci add_list firewall.$r.dest_ip=172.16.0.0/12
    uci add_list firewall.$r.dest_ip=10.0.0.0/8
    uci set firewall.$r.proto=all
    uci set firewall.$r.target=REJECT
    n=$(uci add firewall nat)
    uci set firewall.$n.name=Guest-NAT
    uci set firewall.$n.src=lan
    uci set firewall.$n.target=MASQUERADE
    uci set firewall.$n.proto=all
fi
uci set firewall.$(uci show firewall | sed -n "s/^firewall\.\([^.]*\)\.name='Guest-NAT'$/\1/p").src_ip="$NET.0/24"

uci commit
/etc/init.d/network reload
wifi reload
/etc/init.d/firewall reload
/etc/init.d/dnsmasq restart
logger -t coop-guest "гостевая сеть $SSID, $NET.0/24"
echo "Гостевая сеть $SSID: $NET.0/24, шлюз и DNS $NET.1"
