#!/bin/bash
# Диагностика связи сайта с сетью кооператива: почему не идут кадры камер
# и показания датчиков мощности (POWCT).
#
# Запускать на своём компьютере (нужен ssh-ключ к серверу и к роутеру):
#   scripts/lan_vpn/diagnose.sh
# Переменные (необязательные):
#   SERVER=root@85.198.64.56   сервер сайта (по умолчанию — ansible_host из deployment/ansible/inventory.ini)
#   ROUTER=root@10.77.0.2      роутер кооператива; заходим через сервер (ssh -J), из домашней сети
#                              председателя можно ROUTER=root@192.168.1.9 DIRECT=1
#   COOP_DIR=/home/coop/garage_coop   каталог кооператива на сервере (instance/coop.db, logs)
#   VPN_IP=10.77.0.2           адрес роутера кооператива в туннеле (по нему — рукопожатие и журналы узлов)
#   AP_PATTERN='router'        имена хотспотов в DHCP роутера: на каждый заходим через роутер (свой ssh-ключ)
#   CODE_DIR=/home/coop/garage_coop   код сайта и venv на сервере (для RTSP-проверки)
#   RTSP_ALL=1                 проверить RTSP всех камер, а не только с устаревшим кадром
#   CAM_PATTERN='cam|rec|nvr|dvr|ipc'  имена устройств в DHCP роутера, которым слать RTSP OPTIONS
#
# Только читает: ничего не перезапускает и не меняет.
set -u
cd "$(dirname "$0")/../.."

if [ -z "${SERVER:-}" ]; then
    h=$(sed -n 's/.*ansible_host=\([^ ]*\).*/\1/p' deployment/ansible/inventory.ini 2>/dev/null | head -1)
    SERVER="root@${h:-85.198.64.56}"
fi
ROUTER="${ROUTER:-root@10.77.0.2}"
COOP_DIR="${COOP_DIR:-/home/coop/garage_coop}"
VPN_IP="${VPN_IP:-10.77.0.2}"
AP_PATTERN="${AP_PATTERN:-router}"
CODE_DIR="${CODE_DIR:-/home/coop/garage_coop}"
RTSP_ALL="${RTSP_ALL:-}"
CAM_PATTERN="${CAM_PATTERN:-cam|rec|nvr|dvr|ipc}"
SSH_OPTS=(-o ConnectTimeout=10 -o BatchMode=yes -o LogLevel=ERROR -o StrictHostKeyChecking=accept-new)
QUIET='post-quantum|store now|openssh.com/pq|server may need'

hr() { printf '\n== %s ==\n' "$1"; }
VERDICT=()
RTSP_VERDICT=()
LINK_BAD=

# ---------- сервер ----------
hr "Сервер $SERVER"
SRV=$(ssh "${SSH_OPTS[@]}" "$SERVER" COOP_DIR="$COOP_DIR" VPN_IP="$VPN_IP" bash -s 2>&1 <<'EOF' | grep -vE "$QUIET"
db="file:$COOP_DIR/instance/coop.db?mode=ro"
now=$(date +%s)
# на сервере туннели нескольких кооперативов — нужен узел с адресом VPN_IP
peer=$(wg show wg-coop allowed-ips 2>/dev/null | awk -v ip="$VPN_IP/32" '{for (i=2;i<=NF;i++) if ($i==ip) print $1}')
hs=$(wg show wg-coop latest-handshakes 2>/dev/null | awk -v p="$peer" '$1==p{print $2}')
if [ -z "$hs" ]; then echo "WG=нет узла $VPN_IP в wg-coop"
elif [ "$hs" = 0 ]; then echo "WG=рукопожатий не было"
else echo "WG=$((now-hs))"; fi
wg show wg-coop endpoints 2>/dev/null | awk -v p="$peer" '$1==p{print "ENDPOINT="$2}'
ping -c2 -W2 "$VPN_IP" >/dev/null 2>&1 && echo "TUNNEL=ok" || echo "TUNNEL=fail"
echo "---- последние живые показания фаз (местное время)"
sqlite3 "$db" "select d.label, datetime(max(r.ts),'localtime'), cast((julianday('now')-julianday(max(r.ts)))*1440 as int)
  from power_phase_reading r join power_phase_device d on d.id=r.device_id where r.is_online=1 and d.is_active=1 group by d.id order by d.sort_order, d.id;" 2>&1 |
  awk -F'|' '{printf "  %-10s %s  (%s мин назад)\n",$1,$2,$3; if ($3>15) print "PHASE_STALE=1"}'
echo "---- опрос eWeLink"
tail -n 2 "$COOP_DIR/instance/logs/poll_ewelink.log" 2>/dev/null | sed 's/^/  /'
echo "---- камеры: последний кадр / ошибка"
sqlite3 "$db" "select label, datetime(last_snapshot_at,'localtime'), cast((julianday('now')-julianday(last_snapshot_at))*1440 as int), coalesce(substr(last_error,1,90),'')
  from dvr_camera order by sort_order, id;" 2>&1 |
  awk -F'|' '{printf "  %-10s %s  (%s мин назад) %s\n",$1,$2,$3,$4; if ($3>30 || $4 != "") print "CAM_STALE=1"}'
# Журналы узлов (tasks/lan_vpn.yml), <кооператив>/<адрес>-<узел>.log; не
# обновлявшиеся две недели (узел снят) пропускаются. Начало загрузки ядро
# пишет до запуска сети, на сервер оно не попадает — перезагрузку видно по
# метке времени ядра, которая пошла заново.
echo "---- перезагрузки узлов по журналам на сервере"
for f in $(find /var/log/coop-routers -maxdepth 2 -name "$VPN_IP-*.log" -mtime -14 2>/dev/null | sort); do
    name=$(basename "$f" .log); name=${name#"$VPN_IP"-}
    cat "$f.1" "$f" 2>/dev/null | awk -v name="$name" '
        { line[NR % 400] = $0 }
        / Logread connected to / { start = NR }
        / procd: - shutdown -/ { down = NR }
        match($0, /kernel: \[ *[0-9]+\./) {
            t = substr($0, RSTART + 9, RLENGTH - 10); gsub(/[^0-9]/, "", t); t += 0
            if (seen && t < prev) {
                b = (start > last) ? start : NR
                when = substr($0, 1, 16); clean = (down > boot); boot = b; n = 0
                for (i = b - 6; i < b; i++) if (i > 0 && (b - i) < 400) tail[++n] = substr(line[i % 400], 1, 150)
                found = 1
            }
            seen = 1; prev = t; last = NR
        }
        END {
            if (!found) { print "  " name ": не было"; exit }
            sub("T", " ", when)
            print "  " name ": последняя " when (clean ? ", штатная (командой или сторожем)" : ", БЕЗ штатного завершения: питание или зависание")
            if (!clean) for (i = 1; i <= n; i++) print "      " tail[i]
        }'
done
EOF
)
echo "$SRV" | grep -vE '^(WG|ENDPOINT|TUNNEL|PHASE_STALE|CAM_STALE)='
wg=$(echo "$SRV" | sed -n 's/^WG=//p'); tun=$(echo "$SRV" | sed -n 's/^TUNNEL=//p')
echo "  WireGuard: рукопожатие ${wg:-?} с назад, адрес роутера $(echo "$SRV" | sed -n 's/^ENDPOINT=//p')"
echo "  ping $VPN_IP: ${tun:-?}"
if [ -z "$SRV" ]; then
    VERDICT+=("Сервер $SERVER не отвечает по ssh — сначала разобраться с ним.")
elif [ "$tun" != ok ]; then
    if [[ "$wg" =~ ^[0-9]+$ ]] && [ "$wg" -lt 180 ]; then
        VERDICT+=("Туннель есть, но $VPN_IP не пингуется — смотреть wg/файрвол на роутере.")
    else
        VERDICT+=("Нет VPN до роутера кооператива (рукопожатие: ${wg:-нет}). Кооператив без интернета: радиомост Link0↔Link1, роутер председателя или питание Link1.")
    fi
fi

# RTSP через регистратор так же, как снимает сайт (scripts/lan_vpn/rtsp_probe.py
# уходит на stdin python в venv сайта: деплой не нужен, пароль расшифровывает
# сам сайт). Только камеры с устаревшим кадром, RTSP_ALL=1 — все.
if [ -n "$SRV" ] && { [ "$tun" = ok ] || [ -n "$RTSP_ALL" ]; } && { echo "$SRV" | grep -q '^CAM_STALE=1' || [ -n "$RTSP_ALL" ]; }; then
    echo "---- RTSP камер через регистратор (до 30 с на камеру)"
    RTSP=$(ssh "${SSH_OPTS[@]}" "$SERVER" "cd '$CODE_DIR' && u=\$(stat -c %U '$COOP_DIR/instance/coop.db') && e='$COOP_DIR/coop.env' && { [ -f \"\$e\" ] || e='$COOP_DIR/.env'; } && sudo -u \"\$u\" bash -c \"set -a; . '\$e'; set +a; RTSP_ALL='$RTSP_ALL' '$CODE_DIR/venv/bin/python' -\"" \
        < scripts/lan_vpn/rtsp_probe.py 2>&1 | grep -vE "$QUIET")
    echo "$RTSP" | grep -v '^RTSP_VERDICT='
    # в «Вывод» — после проверки роутера: при мигающем линке выводы по RTSP недостоверны
    while IFS= read -r v; do RTSP_VERDICT+=("$v"); done < <(echo "$RTSP" | sed -n 's/^RTSP_VERDICT=//p')
fi

# ---------- роутер ----------
if [ -n "${DIRECT:-}" ]; then JUMP=(); VIA="$ROUTER"; else JUMP=(-J "$SERVER"); VIA="$SERVER,$ROUTER"; fi
hr "Роутер $ROUTER"
RT=$(ssh "${SSH_OPTS[@]}" "${JUMP[@]}" "$ROUTER" CAM_PATTERN="'$CAM_PATTERN'" sh -s 2>&1 <<'EOF' | grep -vE "$QUIET"
up=$(cut -d. -f1 /proc/uptime); echo "UPTIME=$up"
echo "  работает $((up/3600)) ч $((up%3600/60)) мин; сейчас $(date '+%F %T')"
for p in $(ls /sys/class/net/br-lan/brif 2>/dev/null); do
    case "$p" in phy*|wlan*) continue;; esac
    c=$(cat /sys/class/net/$p/carrier 2>/dev/null || echo 0)
    downs=$(logread | grep -c "$p: link down")
    last=$(logread | grep "$p: link " | tail -1 | cut -c5-19)
    # падения за 10 мин — по метке ядра [секунды с загрузки], date в busybox журнал не разберёт
    recent=$(logread | grep "kernel: .*$p: link down" | sed 's/.*\[ *\([0-9]*\)\..*/\1/' | awk -v t="$up" '$1 > t - 600' | wc -l)
    echo "PORT=$p carrier=$c recent=$recent"
    if [ "$recent" -ge 3 ]; then st="МИГАЕТ: $recent падений за 10 мин, сейчас $( [ "$c" = 1 ] && echo 'есть' || echo 'нет')"
    else st=$( [ "$c" = 1 ] && echo 'кабель есть' || echo 'НЕТ КАБЕЛЯ/линка'); fi
    echo "  порт $p: $st; падений в журнале: $downs; последнее событие: ${last:-нет}"
done
# самолечение порта (scripts/lan_vpn/openwrt_eth_watchdog.sh): последние действия
if [ -x /usr/sbin/coop-eth-watchdog ]; then
    echo "WATCHDOG=1"
    logread | grep 'coop-eth-watchdog:' | tail -3 | sed 's/^... \(.\{15\}\) [0-9]* [^:]*: /  самолечение \1: /'
fi
# Журнал на сервер: logread -r должен слать с адреса в туннеле. Запущенный
# до подъёма VPN (после перезагрузки) он держит сокет с другого адреса —
# сервер такие пакеты отбрасывает, журнал не доходит.
src=$(netstat -unp 2>/dev/null | awk '/logread/ && $5 ~ /:514$/ {split($4, a, ":"); print a[1]; exit}')
tun=$(ip -4 -o addr show wgcoop 2>/dev/null | awk '{split($4, a, "/"); print a[1]}')
echo "LOGSRC=${src:-нет} ${tun:-нет}"
for w in $(ls /sys/class/net | grep -E 'sta|wan'); do
    ip -4 -br a show "$w" 2>/dev/null | awk '{print "  аплинк "$1": "$2" "$3}'
done
echo "---- устройства (статические адреса DHCP)"
i=0
while uci -q get dhcp.@host[$i] >/dev/null; do
    name=$(uci -q get dhcp.@host[$i].name); mac=$(uci -q get dhcp.@host[$i].mac | tr A-F a-f)
    ip=$(uci -q get dhcp.@host[$i].ip)
    [ -z "$ip" ] && ip=$(awk -v m="$mac" 'tolower($2)==m{print $3}' /tmp/dhcp.leases | head -1)
    [ -z "$ip" ] && ip=$(ip -4 neigh | awk -v m="$mac" 'tolower($5)==m{print $1}' | head -1)
    if [ -z "$ip" ]; then st="нет адреса"; res=DOWN
    elif ping -c1 -W1 "$ip" >/dev/null 2>&1 || ping -c1 -W2 "$ip" >/dev/null 2>&1; then st="ok"; res=UP
    else st="не отвечает ($(ip neigh show "$ip" | awk '{print $NF}'))"; res=DOWN; fi
    printf "  %-18s %-15s %s\n" "${name:-?}" "${ip:--}" "$st"
    echo "HOST=$res $ip $mac ${name:-?}"
    [ "$res" = UP ] && echo "$name" | grep -qiE "$CAM_PATTERN" && rtsp_hosts="$rtsp_hosts $name=$ip"
    i=$((i+1))
done
# RTSP OPTIONS на 554 всем камерам/регистратору сразу (у busybox nc нет -w:
# nc в фоне, ответ в файл, через 3 с — снять).
if [ -n "${rtsp_hosts:-}" ]; then
    echo "---- RTSP (порт 554) напрямую с роутера"
    for h in $rtsp_hosts; do
        ip=${h#*=}
        (printf 'OPTIONS rtsp://%s:554/ RTSP/1.0\r\nCSeq: 1\r\n\r\n' "$ip"; sleep 2) | nc "$ip" 554 >"/tmp/diag_rtsp.$ip" 2>/dev/null &
    done
    sleep 3
    for h in $rtsp_hosts; do
        name=${h%%=*}; ip=${h#*=}
        r=$(head -1 "/tmp/diag_rtsp.$ip" 2>/dev/null | tr -d '\r'); rm -f "/tmp/diag_rtsp.$ip"
        case "$r" in
            RTSP/*" 200"*|RTSP/*" 401"*) st="ok ($r)";;
            "") st="нет ответа"; echo "RTSPDOWN=$name $ip";;
            *) st="странный ответ: $r"; echo "RTSPDOWN=$name $ip";;
        esac
        printf "  %-18s %-15s %s\n" "$name" "$ip" "$st"
    done
    kill $(jobs -p) 2>/dev/null
fi
EOF
)
echo "$RT" | grep -vE '^(UPTIME|PORT|HOST|RTSPDOWN|LOGSRC)='
phases_stale=$(echo "$SRV" | grep -c '^PHASE_STALE=1')

# ---------- хотспоты ----------
# К какому хотспоту подключено каждое Wi-Fi-устройство и с каким сигналом:
# датчик или камера могут зацепиться за дальний хотспот и остаться без связи.
CLIENTS=
APS=$(echo "$RT" | sed -n 's/^HOST=UP //p' | awk -v p="$AP_PATTERN" 'tolower($3) ~ tolower(p) {print $1" "$3}')
if [ -n "$APS" ]; then
    hr "Хотспоты"
    while read -r ip name; do
        AP=$(ssh "${SSH_OPTS[@]}" -J "$VIA" "root@$ip" sh -s 2>&1 <<'EOF' | grep -vE "$QUIET"
up=$(cut -d. -f1 /proc/uptime); echo "UPTIME=$up"
for i in $(ubus call iwinfo devices | jsonfilter -e '@.devices[*]'); do
    m=$(readlink "/sys/class/net/$i/master"); m=${m##*/}
    n=$(iwinfo "$i" assoclist | grep -c 'dBm.*ago')
    [ "$m" = br-guest ] && guests=$((${guests:-0} + n)) && continue
    iwinfo "$i" assoclist | awk '/dBm.*ago/ {print "CLIENT="tolower($1)" "$2}'
done
echo "GUESTS=${guests:-нет гостевой сети}"
[ -d /sys/class/net/br-guest/brif ] && for p in $(ls /sys/class/net/br-guest/brif | grep '^gv'); do
    echo "TUNNEL=$p $(cat "/sys/class/net/$p/statistics/rx_packets") $(cat "/sys/class/net/$p/statistics/tx_packets")"
done
EOF
)
        up=$(echo "$AP" | sed -n 's/^UPTIME=//p')
        if [ -z "$up" ]; then
            echo "  $name ($ip): не зайти по ssh: $(echo "$AP" | tail -1 | cut -c1-120)"
            continue
        fi
        echo "  $name ($ip): работает $((up/3600)) ч $((up%3600/60)) мин; гостей: $(echo "$AP" | sed -n 's/^GUESTS=//p')$(echo "$AP" | sed -n 's/^TUNNEL=\([^ ]*\) \([0-9]*\) \([0-9]*\)$/; туннель \1: принято \2, отправлено \3/p' | tr -d '\n')"
        [ "$up" -lt 21600 ] && VERDICT+=("Хотспот $name перезагружался $((up/60)) мин назад.")
        while read -r mac sig; do
            [ -n "$mac" ] || continue
            who=$(echo "$RT" | sed -n 's/^HOST=//p' | awk -v m="$mac" '$3==m {print $1" "$4; exit}')
            printf "    %-20s %s dBm%s\n" "${who#* }" "$sig" "$( [ -z "$who" ] && echo "  ($mac)")"
            CLIENTS+="$mac $sig $name"$'\n'
        done < <(echo "$AP" | sed -n 's/^CLIENT=//p')
    done <<< "$APS"
fi
if [ -z "$(echo "$RT" | grep '^UPTIME=')" ]; then
    VERDICT+=("Не зайти на роутер $ROUTER (из дома: ROUTER=root@192.168.1.9 DIRECT=1).")
else
    up=$(echo "$RT" | sed -n 's/^UPTIME=//p')
    [ "$up" -lt 21600 ] && VERDICT+=("Роутер перезагружался $((up/60)) мин назад — вероятно, пропадало питание.")
    nup=$(echo "$RT" | grep -c '^HOST=UP'); ndown=$(echo "$RT" | grep -c '^HOST=DOWN')
    down_names=$(echo "$RT" | sed -n 's/^HOST=DOWN //p' | awk '{print $NF" ("(NF>2 ? $1 : "без адреса")")"}' | paste -sd, - | sed 's/,/, /g')
    logsrc=$(echo "$RT" | sed -n 's/^LOGSRC=//p')
    if [ "${logsrc%% *}" = нет ]; then
        VERDICT+=("Журнал роутера не отправляется на сервер (нет logread -r): /etc/init.d/log restart на роутере.")
    elif [ "${logsrc%% *}" != "${logsrc##* }" ]; then
        VERDICT+=("Журнал роутера не доходит до сервера: отправка привязана к ${logsrc%% *}, а не к адресу туннеля ${logsrc##* } (запустилась раньше VPN). На роутере: /etc/init.d/log restart; насовсем — scripts/lan_vpn/openwrt.sh (перезапуск при подъёме wgcoop).")
    fi
    flap=$(echo "$RT" | sed -n 's/^PORT=\([^ ]*\) .*recent=\([0-9]*\)$/\1 \2/p' | awk '$2 >= 3' | head -1)
    if [ -n "$flap" ]; then
        LINK_BAD=1
        VERDICT+=("Порт ${flap%% *} роутера мигает (${flap##* } падений линка за 10 мин): линк до коммутатора то поднимается, то падает — плохой контакт в разъёме/кабеле между PoE-инжектором и коммутатором, порт коммутатора или их питание. Камеры и датчики пропадают вместе с ним. Устройств на связи: $nup из $((nup+ndown)).")
        if echo "$RT" | grep -q '^WATCHDOG=1$'; then
            VERDICT+=("На роутере стоит самолечение порта: при 6 и больше падениях за 10 мин или без линка 5 мин оно переподнимет порт, а если не поможет — перезагрузит роутер (не раньше 30 мин работы). Что оно делало — строки «самолечение» выше.")
        fi
    elif echo "$RT" | grep -q '^PORT=.* carrier=0'; then
        LINK_BAD=1
        VERDICT+=("На роутере нет линка по кабелю к коммутатору: коммутатор без питания/завис, или кабель от PoE-инжектора до коммутатора. Устройств на связи: $nup из $((nup+ndown)).")
    elif [ "$ndown" -gt 0 ] && [ "$nup" -eq 0 ]; then
        VERDICT+=("Кабель есть, но не отвечает ни одно устройство — коммутатор завис (переключить питание).")
    elif [ "$ndown" -gt 0 ]; then
        VERDICT+=("Не отвечают $ndown из $((nup+ndown)): $down_names.")
    fi
    rtsp_down=$(echo "$RT" | sed -n 's/^RTSPDOWN=//p' | awk '{print $1" ("$2")"}' | paste -sd, - | sed 's/,/, /g')
    [ -n "$rtsp_down" ] && VERDICT+=("Пингуются, но не отвечают по RTSP (порт 554): $rtsp_down — RTSP выключен в настройках или устройство зависло (перезагрузить).")
    # не отвечает, хотя к хотспоту подключено — слабый сигнал или нет адреса
    while read -r mac name; do
        [ -n "$mac" ] || continue
        ap=$(echo "$CLIENTS" | awk -v m="$mac" '$1==m {print $3" с сигналом "$2" dBm"; exit}')
        [ -n "$ap" ] && VERDICT+=("$name подключён к $ap, но не отвечает: слабая связь или не получил адрес. Отключить его от этого хотспота, чтобы ушёл на ближний, или переключить питание.")
    done < <(echo "$RT" | sed -n 's/^HOST=DOWN //p' | awk '{print $(NF-1)" "$NF}')
    if [ "$phases_stale" -gt 0 ] && [ -z "$LINK_BAD" ]; then
        ap_down=$(echo "$RT" | sed -n 's/^HOST=DOWN //p' | awk -v p="$AP_PATTERN" 'tolower($NF) ~ tolower(p) {print $NF}' | paste -sd, -)
        if [ -n "$ap_down" ]; then
            VERDICT+=("Датчики фаз офлайн, и не отвечает хотспот $ap_down: датчики ходят в облако eWeLink через Wi-Fi хотспотов (его питание, кабель к коммутатору).")
        else
            VERDICT+=("Хотспоты на связи, а датчики фаз офлайн — их питание у вводного щита, Wi-Fi до хотспота или облако eWeLink.")
        fi
    fi
fi
if echo "$SRV" | grep -q '^PHASE_STALE=1\|^CAM_STALE=1' && [ ${#VERDICT[@]} -eq 0 ]; then
    VERDICT+=("Сеть в порядке, но данные устарели — смотреть логи опроса на сервере (облако eWeLink, ffmpeg).")
fi

if [ ${#RTSP_VERDICT[@]} -gt 0 ]; then
    if [ -n "$LINK_BAD" ]; then
        VERDICT+=("Выводы проверки RTSP не показаны: пока линк до коммутатора нестабилен, камеры и регистратор отвечают урывками.")
    else
        VERDICT=("${RTSP_VERDICT[@]}" "${VERDICT[@]}")
    fi
fi

hr "Вывод"
if [ ${#VERDICT[@]} -eq 0 ]; then echo "  Всё на связи, данные свежие."; else printf '  - %s\n' "${VERDICT[@]}"; fi
