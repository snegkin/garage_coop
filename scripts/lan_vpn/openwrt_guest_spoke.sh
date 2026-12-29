#!/bin/sh
# Хотспот OpenWrt отдаёт гостевой Wi-Fi в общий гостевой шлюз
# (openwrt_guest_hub.sh) туннелем VXLAN: адреса, DNS и NAT — на шлюзе,
# телефон при переходе между хотспотами сохраняет адрес (802.11r).
# Запускать на хотспоте от root, адрес lan должен быть уже рабочим:
#   sh openwrt_guest_spoke.sh <IP гостевого шлюза>
# Нужны пакеты vxlan и kmod-vxlan, а в /etc/config/wireless — гостевые
# сети с network=guest. Номер туннеля — последнее число адреса lan. Свои
# DHCP, NAT и правила гостей (openwrt_guest.sh) убирает.
# Копии: /etc/config/*.bak-spoke-<дата>. Сеть не перезапускает: после
# скрипта — перезагрузка (новый протокол netifd видит только с запуска).
set -eu
HUB="${1:?адрес гостевого шлюза}"
[ -f /lib/netifd/proto/vxlan.sh ] || { echo "нет пакета vxlan" >&2; exit 1; }
IP=$(uci get network.lan.ipaddr); IP=${IP%%/*}; VID=${IP##*.}
[ "$IP" != "$HUB" ] || { echo "это сам шлюз" >&2; exit 1; }
STAMP=$(date +%F-%H%M)
for c in network wireless dhcp firewall; do cp /etc/config/$c /etc/config/$c.bak-spoke-$STAMP; done

# ошибка на полпути — незаписанное отменить
trap 'for c in network wireless dhcp firewall; do uci -q revert $c; done; echo "ОШИБКА, ничего не изменено" >&2' EXIT

# мост br-guest: свой безымянный раздел (openwrt_guest.sh) или новый
d=$(uci show network | sed -n "s/^network\.\(.*\)\.name='br-guest'$/\1/p" | head -1)
if [ -z "$d" ]; then
    d=guest_br
    uci set network.$d=device
    uci set network.$d.name=br-guest
    uci set network.$d.type=bridge
fi
uci set network.$d.bridge_empty=1
uci -q delete network.$d.ports || true
uci add_list network.$d.ports=gvhub
uci set network.guest=interface
uci set network.guest.proto=none
uci set network.guest.device=br-guest
uci -q delete network.guest.ipaddr || true
uci -q delete network.guest.netmask || true
uci set network.gvhub=interface
uci set network.gvhub.proto=vxlan
uci set network.gvhub.peeraddr="$HUB"
uci set network.gvhub.tunlink=lan
uci set network.gvhub.port=4789
uci set network.gvhub.vid="$VID"
uci set network.gvhub.mtu=1450

# Wi-Fi гостей: соседей не видно, быстрый переход между хотспотами
for i in $(uci show wireless | sed -n "s/^wireless\.\(.*\)\.network='guest'$/\1/p"); do
    uci set wireless.$i.isolate=1
    uci set wireless.$i.bridge_isolate=1
    uci set wireless.$i.ieee80211r=1
    uci set wireless.$i.mobility_domain=beef
    uci set wireless.$i.ft_over_ds=0
    uci set wireless.$i.ocv=0
done

uci -q delete dhcp.guest || true
# прежние правила гостей — по одному: после удаления номера разделов сдвигаются
guest_rule() {
    uci show firewall | sed -n "s/^firewall\.\([^.]*\)\.\(name='Guest-[A-Za-z-]*'\|src='guest'\)$/\1/p" | head -1
}
while r=$(guest_rule); [ -n "$r" ]; do uci delete "firewall.$r"; done
# гостям хотспот сам не отвечает
if ! uci show firewall | grep -q "\.name='guest'"; then
    uci set firewall.guest=zone
    uci set firewall.guest.name=guest
    uci set firewall.guest.network=guest
    uci set firewall.guest.input=REJECT
    uci set firewall.guest.output=ACCEPT
    uci set firewall.guest.forward=REJECT
fi
uci commit
trap - EXIT
echo "Гости $IP → шлюз $HUB, туннель $VID. Нужна перезагрузка."
