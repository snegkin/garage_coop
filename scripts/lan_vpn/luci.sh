#!/bin/bash
# Открыть LuCI (веб-настройки OpenWrt) любого роутера кооператива на своём
# компьютере: ssh-туннель через сервер сайта, дальше по WireGuard.
#
# Запускать на своём компьютере (нужен ssh-ключ к серверу):
#   scripts/lan_vpn/luci.sh              выбрать роутер из списка
#   scripts/lan_vpn/luci.sh link1        по части имени (регистр не важен)
#   scripts/lan_vpn/luci.sh 192.168.2.1  по адресу
#   scripts/lan_vpn/luci.sh --list       только список
# Ctrl+C закрывает туннель.
#
# Список — роутеры с VPN (/etc/wireguard/wg-coop.conf на сервере) и Wi-Fi
# устройства со схем территории всех кооперативов. Устройства вне подсетей
# VPN (мосты и репитер в сети председателя) открываются через роутер с VPN
# своего кооператива — нужен ещё ssh-ключ (или пароль root) к нему.
#
# Переменные (необязательные):
#   SERVER=root@85.198.64.56   сервер сайта (по умолчанию — ansible_host из deployment/ansible/inventory.ini)
#   NO_BROWSER=1               не открывать браузер, только показать адрес
#
# Ничего не меняет ни на сервере, ни на роутерах.
set -u
cd "$(dirname "$0")/../.."

if [ -z "${SERVER:-}" ]; then
    h=$(sed -n 's/.*ansible_host=\([^ ]*\).*/\1/p' deployment/ansible/inventory.ini 2>/dev/null | head -1)
    SERVER="root@${h:-85.198.64.56}"
fi
SSH_OPTS=(-o ConnectTimeout=15 -o LogLevel=ERROR -o StrictHostKeyChecking=accept-new)

die() { echo "$*" >&2; exit 1; }

case "${1:-}" in
    -h|--help) sed -n '2,/^set -u/{/^set -u/d;s/^# \{0,1\}//;p}' "scripts/lan_vpn/$(basename "$0")"; exit 0;;
esac

# Строки «адрес|через|название|кооператив»; «через» — адрес роутера с VPN,
# если с сервера устройство напрямую не видно, иначе «-».
LIST=$(ssh "${SSH_OPTS[@]}" "$SERVER" python3 - <<'PY'
import glob, ipaddress, re, sqlite3, sys

peers = []  # (адрес в туннеле, подсети, имя, кооператив)
try:
    conf = open("/etc/wireguard/wg-coop.conf", encoding="utf-8").read()
except OSError as e:
    sys.exit(f"Нет настроек VPN на сервере: {e}")
for block in conf.split("[Peer]")[1:]:
    m = re.search(r"^AllowedIPs\s*=\s*(.+)$", block, re.M)
    if not m:
        continue
    nets = [ipaddress.ip_network(n.strip(), strict=False) for n in m[1].split(",")]
    own = [n for n in nets if n.prefixlen == 32]
    if not own:
        continue
    title = re.search(r"^#\s*(.+)$", block, re.M)
    name, _, coop = (title[1] if title else "роутер").partition(" — ")
    peers.append((str(own[0].network_address), [n for n in nets if n.prefixlen < 32], name.strip(), coop.strip()))

def peer_for(ip):
    return next((p for p in peers if any(ip in n for n in p[1])), None)

rows, on_map = [], set()
for db in sorted(set(glob.glob("/home/*/instance/coop.db") + glob.glob("/home/*/*/instance/coop.db"))):
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        found = con.execute("select kind, coalesce(nullif(title,''), hostname, ''), coalesce(hostname,''), ip_address"
                            " from garage_map_object where coalesce(ip_address,'') <> '' order by id").fetchall()
        con.close()
    except sqlite3.Error as e:
        print(f"{db}: {e}", file=sys.stderr)
        continue
    devices = []
    for kind, title, host, addr in found:
        try:
            devices.append((kind, title, host, ipaddress.ip_interface(addr.strip()).ip))
        except ValueError:
            pass
    # Роутер с VPN этого кооператива — тот, за которым стоит что-то со схемы.
    gate = next((p for p in map(peer_for, (d[3] for d in devices)) if p), None)
    for kind, title, host, ip in devices:
        if kind != "wifi":
            continue
        peer = peer_for(ip)
        if not peer and not gate:
            continue
        name = title if not host or host == title else f"{title} ({host})"
        rows.append((str(ip), "-" if peer else gate[0], name, db.split("/")[2]))
        on_map.add(ip)
for addr, nets, name, coop in peers:
    # шлюз подсети уже есть на схеме — это тот же роутер
    if not any(n.network_address + 1 in on_map for n in nets):
        rows.append((addr, "-", name, coop or "coop"))
for row in rows:
    print("|".join(re.sub(r"[|\s]+", " ", c) for c in row))
PY
) || die "Не удалось получить список роутеров с $SERVER."
[ -n "$LIST" ] || die "На сервере нет ни роутеров с VPN, ни Wi-Fi устройств на схемах."
mapfile -t ROWS <<<"$LIST"

show() {
    local i=0 ip via name coop
    for r in "$@"; do
        i=$((i+1)); IFS='|' read -r ip via name coop <<<"$r"
        [ "$via" = - ] && via="" || via="  через $via"
        printf '%3d) %-15s %s  [%s]%s\n' "$i" "$ip" "$name" "$coop" "$via"
    done
}

if [ "${1:-}" = --list ]; then show "${ROWS[@]}"; exit 0; fi

if [ -n "${1:-}" ]; then
    MATCH=()
    for r in "${ROWS[@]}"; do   # точный адрес важнее совпадения по части
        [ "${r%%|*}" = "$1" ] && MATCH+=("$r")
    done
    if [ ${#MATCH[@]} -eq 0 ]; then
        q="${1,,}"
        for r in "${ROWS[@]}"; do [[ "${r,,}" == *"$q"* ]] && MATCH+=("$r"); done
    fi
    [ ${#MATCH[@]} -gt 0 ] || { show "${ROWS[@]}" >&2; die "Не найдено: $1"; }
    ROWS=("${MATCH[@]}")
fi

if [ ${#ROWS[@]} -eq 1 ]; then
    ROW="${ROWS[0]}"
else
    show "${ROWS[@]}"
    read -rp "Номер роутера: " n || exit 1
    [[ "$n" =~ ^[0-9]{1,4}$ ]] && ((10#$n >= 1 && 10#$n <= ${#ROWS[@]})) || die "Нет такого номера."
    ROW="${ROWS[$((10#$n-1))]}"
fi
IFS='|' read -r IP VIA NAME COOP <<<"$ROW"

# У каждого роутера свой адрес 127.77.x.y: куки браузер различает по адресу,
# но не по порту, и на общем 127.0.0.1 вход на один роутер выбивал бы другой.
LOCAL="127.77.${IP#*.*.}"
if [ "$VIA" = - ]; then HOP=("$SERVER"); else HOP=(-J "$SERVER" "root@$VIA"); fi

echo "$NAME, $IP: открываю туннель…"
ssh "${SSH_OPTS[@]}" -N -o ExitOnForwardFailure=yes -o ServerAliveInterval=20 -o ServerAliveCountMax=6 \
    -L "$LOCAL:8080:$IP:80" -L "$LOCAL:8443:$IP:443" "${HOP[@]}" &
SSH_PID=$!
trap 'kill "$SSH_PID" 2>/dev/null' EXIT
trap 'echo; exit 0' INT TERM

until (exec 3<>"/dev/tcp/$LOCAL/8080") 2>/dev/null; do
    kill -0 "$SSH_PID" 2>/dev/null || die "Туннель не открылся (возможно, этот роутер уже открыт в другом окне)."
    sleep 0.3
done
# порт мог слушать туннель из другого окна, а наш ssh — ещё только завершаться
sleep 0.5
kill -0 "$SSH_PID" 2>/dev/null || die "Туннель не открылся (возможно, этот роутер уже открыт в другом окне)."

# LuCI без входа отвечает 403 со страницей входа. HTTP внутри туннеля
# достаточно; HTTPS — если роутер на него перенаправляет.
URL=
for base in "http://$LOCAL:8080" "https://$LOCAL:8443"; do
    code=$(curl -sk --noproxy '*' -m 15 -o /dev/null -w '%{http_code}' "$base/cgi-bin/luci/")
    case "$code" in 200|403) URL="$base/cgi-bin/luci/"; break;; esac
done
[ -n "$URL" ] || die "$IP не отвечает или на нём нет LuCI (последний код ответа: $code)."

echo "LuCI: $URL"
case "$URL" in https:*) echo "Браузер предупредит о сертификате — он самоподписанный.";; esac
echo "Закрыть туннель — Ctrl+C."
if [ -z "${NO_BROWSER:-}" ] && command -v xdg-open >/dev/null; then
    xdg-open "$URL" >/dev/null 2>&1 &
fi
wait "$SSH_PID"
echo "Туннель закрылся."
