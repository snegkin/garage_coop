#!/bin/sh
# Роутер кооператива (OpenWrt) — клиент VPN до сервера сайта.
# Запускать на роутере от root:
#   sh openwrt.sh <ключ сервера> <IP или домен сервера> [адрес в туннеле, по умолчанию 10.77.0.2]
# Адрес в туннеле у каждого роутера свой (10.77.0.2, .3, …) — тот же, что
# в lan_vpn_peers (deployment/ansible) или в server.sh peer.
# Ничего существующего не меняет: добавляет интерфейс wgcoop, зону coop_site с
# доступом в lan и подмену адреса (устройства видят запросы сервера как от
# роутера — так ответ дойдёт даже у камер со странным шлюзом).
# Журнал роутера отправляет на сервер (адрес .1 в туннеле, UDP 514) и
# пересылает туда журналы остальных OpenWrt кооператива (openwrt_log.sh).
# Если в зоне wan есть LTE-модем (хоть и резервом к Wi-Fi), она смотрит прямо
# в интернет: журналы соседних устройств принимаются только из lan. Определяется
# само; задать вручную — LOG_RELAY_ZONES="lan wan" sh openwrt.sh …
# Копии настроек: /etc/config/{network,firewall}.bak-<дата>.
set -eu
SERVER_KEY="${1:?ключ сервера}"; SERVER_IP="${2:?IP сервера}"; ADDR="${3:-10.77.0.2}"; PORT=51820

# Есть ли в зоне wan интерфейс сотового модема
wan_has_modem() {
    local sec net
    sec=$(uci show firewall | sed -n "s/^firewall\.\(.*\)\.name='wan'$/\1/p" | head -n1)
    [ -n "$sec" ] || return 1
    for net in $(uci -q get "firewall.$sec.network"); do
        case "$(uci -q get "network.$net.proto")" in
            modemmanager|qmi|mbim|ncm|xmm|3g|wwan) return 0 ;;
        esac
    done
    return 1
}
if [ -z "${LOG_RELAY_ZONES:-}" ]; then
    if wan_has_modem; then LOG_RELAY_ZONES=lan; else LOG_RELAY_ZONES="lan wan"; fi
fi

if ! command -v wg >/dev/null; then
    if command -v apk >/dev/null; then      # OpenWrt 25.12 и новее
        apk update
        apk add kmod-wireguard wireguard-tools
    else
        opkg update
        opkg install kmod-wireguard wireguard-tools
    fi
    NEW_PROTO=1
fi
STAMP=$(date +%F-%H%M)
cp /etc/config/network /etc/config/network.bak-$STAMP
cp /etc/config/firewall /etc/config/firewall.bak-$STAMP

if ! uci -q get network.wgcoop >/dev/null; then
    PRIV=$(wg genkey)
    uci set network.wgcoop=interface
    uci set network.wgcoop.proto=wireguard
    uci set network.wgcoop.private_key="$PRIV"
    uci add_list network.wgcoop.addresses=$ADDR/24
    uci set network.wgserver=wireguard_wgcoop
    uci set network.wgserver.description=site-server
    uci set network.wgserver.public_key="$SERVER_KEY"
    uci set network.wgserver.endpoint_host="$SERVER_IP"
    uci set network.wgserver.endpoint_port=$PORT
    uci set network.wgserver.persistent_keepalive=25
    uci set network.wgserver.route_allowed_ips=1
    uci add_list network.wgserver.allowed_ips=10.77.0.1/32
    uci commit network

    z=$(uci add firewall zone)
    uci set firewall.$z.name=coop_site
    uci set firewall.$z.input=ACCEPT
    uci set firewall.$z.output=ACCEPT
    uci set firewall.$z.forward=REJECT
    uci add_list firewall.$z.network=wgcoop
    f=$(uci add firewall forwarding)
    uci set firewall.$f.src=coop_site
    uci set firewall.$f.dest=lan
    n=$(uci add firewall nat)
    uci set firewall.$n.name=CoopSite-to-LAN
    uci set firewall.$n.src=lan
    uci set firewall.$n.src_ip=10.77.0.0/24
    uci set firewall.$n.target=MASQUERADE
    uci set firewall.$n.proto=all
    uci commit firewall
fi
ifup wgcoop
/etc/init.d/firewall reload

# Журнал роутера — на сервер по туннелю (здесь он только в памяти и
# пропадает при перезагрузке): /var/log/coop-routers/<адрес>.log на сервере.
SERVER_TUN="${ADDR%.*}.1"
if [ "$(uci -q get system.@system[0].log_ip)" != "$SERVER_TUN" ]; then
    uci set system.@system[0].log_ip="$SERVER_TUN"
    uci set system.@system[0].log_port=514
    uci set system.@system[0].log_proto=udp
    uci commit system
    /etc/init.d/log restart
fi
# После перезагрузки logread -r стартует раньше VPN и привязывает сокет к
# адресу аплинка — сервер такие пакеты отбрасывает (13.12.2026 журнал не
# приходил двое суток). При каждом подъёме wgcoop — перезапуск отправки.
cat > /etc/hotplug.d/iface/90-coop-log <<'HOOK'
[ "$ACTION" = ifup ] && [ "$INTERFACE" = wgcoop ] && /etc/init.d/log restart
HOOK

# Пересылка журналов остальных OpenWrt кооператива (точки доступа, мосты —
# openwrt_log.sh <адрес этого роутера>): UDP 514 на роутер → сервер по туннелю
# с адреса роутера (иного источника сервер не примет). Файл на сервере — по
# имени узла, поэтому имена узлам нужны разные.
if ! uci show firewall | grep -q "name='Coop-Log-Relay"; then
    for zone in $LOG_RELAY_ZONES; do
        r=$(uci add firewall redirect)
        uci set firewall.$r.name=Coop-Log-Relay-$zone
        uci set firewall.$r.src=$zone
        uci set firewall.$r.proto=udp
        uci set firewall.$r.src_dport=514
        uci set firewall.$r.dest=coop_site
        uci set firewall.$r.dest_ip="$SERVER_TUN"
        uci set firewall.$r.dest_port=514
        uci set firewall.$r.reflection=0
        uci set firewall.$r.target=DNAT
        # из lan — только адресованное самому роутеру (а не чужим серверам журналов)
        # (адрес бывает с маской: 192.168.10.1/24)
        if [ $zone = lan ]; then
            lan_ip="$(uci get network.lan.ipaddr)"; lan_ip="${lan_ip%% *}"
            uci set firewall.$r.src_dip="${lan_ip%%/*}"
        fi
    done
    n=$(uci add firewall nat)
    uci set firewall.$n.name=Coop-Log-Relay-SNAT
    uci set firewall.$n.src=coop_site
    uci set firewall.$n.proto=udp
    uci set firewall.$n.dest_ip="$SERVER_TUN"
    uci set firewall.$n.dest_port=514
    uci set firewall.$n.target=SNAT
    uci set firewall.$n.snat_ip="$ADDR"
    uci commit firewall
    /etc/init.d/firewall reload
fi
# Новый протокол netifd видит только после перезапуска сети (reload мало).
# Связь рвётся на несколько секунд, поэтому — отдельным процессом и в конце.
if [ -n "${NEW_PROTO:-}" ]; then
    echo "Перезапуск сети через 3 с — связь с роутером ненадолго прервётся"
    (trap '' HUP; sleep 3; /etc/init.d/network restart) </dev/null >/dev/null 2>&1 &
fi
echo "Ключ роутера: $(uci get network.wgcoop.private_key | wg pubkey)"
