"""
Копии настроек сетевого оборудования на OpenWrt (точки доступа, мосты,
роутеры) — по ssh, раз в сутки (scripts/backup_network.py) и кнопкой в
карточке объекта схемы.

Как устроено:
  - у кооператива свой ssh-ключ сайта: INSTANCE_DIR/garage_map/net_backup_key
    (создаётся при первом подключении устройства), отпечатки ключей
    устройств — там же, known_hosts (HostKeyAlias = coop-net-<id объекта>:
    смена IP не ломает проверку, подмена устройства — ломает);
  - «Подключить» в карточке: администратор один раз вводит пароль root,
    сайт заходит с ним (через ssh + SSH_ASKPASS, пароль нигде не хранится)
    и дописывает ключ сайта в /etc/dropbear/authorized_keys с ограничением
    command="sh /etc/coop-net.sh" (app/net_device.sh): этим ключом можно
    только снять копию и прочитать состояние устройства для страницы
    «Состояние сети» (app/net_monitor.py), ни войти, ни что-то поменять
    нельзя. У подключённых до 30.12.2026 в ограничении сама команда копии:
    копии идут, состояния нет, пока не подключить заново;
  - устройство вне подсетей, которые видит сайт (GARAGE_MAP_LAN_SUBNETS),
    — например, мост на стороне дома, — копируется через ближайшее по
    схеме Wi-Fi-устройство, которое сайт видит (ssh -W). На этом
    промежуточном в ключе вместо no-port-forwarding — permitopen только к
    устройствам, которые администратор отметил при подключении (поле
    backup_forward; роутеры по умолчанию не отмечены). Чтобы добавить
    устройство, промежуточное подключают заново;
  - копия — архив sysupgrade -k -b, как «Создать архив» в LuCI, плюс список
    пакетов, поставленных сверх прошивки. Сайт дописывает в архив скрипт
    первой загрузки (RESTORE_SCRIPT): восстановили копию на сброшенное
    устройство — оно само доставит пакеты и перезагрузится. Архив каждый
    раз другой (даты внутри), поэтому сравнивается содержимое файлов:
    новая версия сохраняется, только если настройки изменились
    (GarageMapObjectFile.auto=True, content_hash, changes — какие файлы
    поменялись). Хранятся KEEP_AUTO последних версий; загруженные руками
    файлы не удаляются.

В архиве пароли Wi-Fi, хэш пароля root, ключи VPN — поэтому всё про копии
(просмотр, скачивание, подключение) только администратору сайта.
"""
import datetime as dt
import gzip
import hashlib
import io
import ipaddress
import os
import shlex
import shutil
import subprocess
import tarfile
import tempfile
from collections import deque

from flask import current_app, jsonify, render_template, request

from . import audit, database
from .auth import admin_required
from .garage_map import _get_object, bp
from .garage_map_devices import lan_subnets, object_ip, reachable_ip
from .i18n import translate as _
from .models import GarageMapObject, GarageMapObjectFile

BACKUP_KINDS = ("wifi",)  # OpenWrt-устройства на схеме — Wi-Fi (роутеры, хотспоты, мосты, репитеры)
KEY_NAME = "net_backup_key"
# -k — в архив и список пакетов, поставленных сверх прошивки (/etc/backup/installed_packages.txt).
BACKUP_CMD = "sysupgrade -k -b -"
DEVICE_SCRIPT = "/etc/coop-net.sh"  # на устройстве; ограничение ключа запускает только его
STATUS_CMD = "status"
PACKAGES_FILE = "etc/backup/installed_packages.txt"
# Сайт дописывает в сохранённый архив скрипт первой загрузки: после
# восстановления (в том числе на сброшенное устройство) он сам доставит
# пакеты из списка и перезагрузит устройство. В сравнении версий не участвует.
RESTORE_SCRIPT = "etc/uci-defaults/99-coop-restore-packages"
RESTORE_SCRIPT_BODY = r"""#!/bin/sh
# Добавлено сайтом кооператива в копию настроек. Выполняется один раз при
# первой загрузке после восстановления из этой копии: доустанавливает пакеты,
# которые стояли на устройстве сверх прошивки (/etc/backup/installed_packages.txt),
# и перезагружает устройство. Ход — в /tmp/coop-restore-packages.log и logread.
[ -s /etc/backup/installed_packages.txt ] || exit 0
cat > /tmp/coop-restore-packages.sh <<'EOS'
LIST=/etc/backup/installed_packages.txt
LOG=/tmp/coop-restore-packages.log
PKGS=$(awk -F'	' '$2 == "overlay" { print $1 }' "$LIST")
[ -n "$PKGS" ] || exit 0
if command -v apk >/dev/null 2>&1; then PM=apk; else PM=opkg; fi
have() {
    if [ "$PM" = apk ]; then apk info -e "$1" >/dev/null 2>&1
    else [ -n "$(opkg status "$1" 2>/dev/null)" ]; fi
}
need=""
for p in $PKGS; do have "$p" || need="$need $p"; done
[ -n "$need" ] || exit 0
logger -t coop-restore "installing packages:$need"
n=0
until $PM update >>"$LOG" 2>&1; do
    n=$((n + 1))
    if [ $n -ge 60 ]; then logger -t coop-restore "no package repository, see $LOG"; exit 1; fi
    sleep 30
done
failed=""
for p in $need; do
    if [ "$PM" = apk ]; then apk add "$p" >>"$LOG" 2>&1 || failed="$failed $p"
    else opkg install "$p" >>"$LOG" 2>&1 || failed="$failed $p"; fi
done
logger -t coop-restore "packages restored${failed:+, failed:$failed}; rebooting"
sync
reboot
EOS
start-stop-daemon -S -b -x /bin/sh -- /tmp/coop-restore-packages.sh
exit 0
"""
KEY_COMMENT = "garage-coop-backup"
KEEP_AUTO = 20
MAX_ARCHIVE = 20 * 1024 * 1024
SSH_TIMEOUT = 45  # подключение = установка ключа + первая копия, а nginx ждёт ответа 120 с
# Сутки без удачной копии — не повод: устройство могло быть без питания.
STALE_AFTER = dt.timedelta(days=3)


class NetBackupError(Exception):
    pass


# --- ключ сайта -------------------------------------------------------------

def key_dir() -> str:
    path = current_app.config["NET_BACKUP_FOLDER"]
    os.makedirs(path, mode=0o700, exist_ok=True)
    return path


def key_path() -> str:
    return os.path.join(key_dir(), KEY_NAME)


def known_hosts_path() -> str:
    return os.path.join(key_dir(), "known_hosts")


def _write_key(path: str, private: bytes, public: bytes) -> None:
    fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(private)
    with open(path + ".pub", "wb") as fh:
        fh.write(public + f" {KEY_COMMENT}\n".encode())
    os.replace(path + ".tmp", path)


def ensure_key() -> str:
    """Путь к закрытому ключу сайта; создаёт ed25519 при первом вызове."""
    path = key_path()
    if os.path.exists(path):
        return path
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = Ed25519PrivateKey.generate()
    _write_key(path,
               key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH,
                                 serialization.NoEncryption()),
               key.public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH))
    return path


def ensure_rsa_key() -> str:
    """Запасной RSA-ключ: dropbear в прошивках для малой флеш-памяти собран
    без ed25519 (хотспот MiWiFi Nano, OpenWrt 24.10 — 15.12.2026: пароль
    подошёл, ключ записан, а ed25519 устройство не приняло)."""
    path = key_path() + "_rsa"
    if os.path.exists(path):
        return path
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    _write_key(path,
               key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH,
                                 serialization.NoEncryption()),
               key.public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH))
    return path


def public_keys() -> list[str]:
    """Открытые ключи сайта: ed25519 и RSA — на устройство ставятся оба."""
    result = []
    for path in (ensure_key(), ensure_rsa_key()):
        with open(path + ".pub", encoding="ascii") as fh:
            result.append(fh.read().strip())
    return result


def public_key() -> str:
    return public_keys()[0]


def authorized_lines(forward: list[str]) -> list[str]:
    """Строки для /etc/dropbear/authorized_keys: только копия настроек и состояние,
    проброс — только к устройствам за этим (ip:22)."""
    opts = [f'command="sh {DEVICE_SCRIPT}"', "no-pty", "no-agent-forwarding", "no-X11-forwarding"]
    if forward:
        opts += [f'permitopen="{ip}:22"' for ip in forward]
    else:
        opts.append("no-port-forwarding")
    return [",".join(opts) + " " + pub for pub in public_keys()]


def device_script() -> str:
    with open(os.path.join(os.path.dirname(__file__), "net_device.sh"), encoding="utf-8") as fh:
        return fh.read()


def authorized_line(forward: list[str]) -> str:
    return authorized_lines(forward)[0]


# --- маршрут до устройства ----------------------------------------------------

def _neighbors(obj: GarageMapObject) -> list[GarageMapObject]:
    return ([obj.uplink] if obj.uplink else []) + list(obj.downlinks)


def find_jump(obj: GarageMapObject, nets=None) -> GarageMapObject | None:
    """Ближайшее по схеме Wi-Fi-устройство (OpenWrt), которое сайт видит
    напрямую, — через него копируется obj, если сам он вне подсетей сайта."""
    nets = lan_subnets() if nets is None else nets
    seen, queue = {obj.id}, deque(_neighbors(obj))
    while queue:
        cur = queue.popleft()
        if cur.id in seen:
            continue
        seen.add(cur.id)
        if cur.kind in BACKUP_KINDS and reachable_ip(cur, nets):
            return cur
        queue.extend(_neighbors(cur))
    return None


def forward_candidates(host: GarageMapObject, nets=None) -> list[GarageMapObject]:
    """Устройства, которые копировались бы через host (сами вне подсетей
    сайта, host — ближайший видимый сосед). К кому из них ключ на host
    пускает (permitopen), администратор отмечает при подключении host:
    роутер дома председателя, например, незачем открывать серверу."""
    nets = lan_subnets() if nets is None else nets
    found = []
    for obj in database.db_session.query(GarageMapObject).filter(GarageMapObject.kind.in_(BACKUP_KINDS)).all():
        if obj.id == host.id or not object_ip(obj) or reachable_ip(obj, nets):
            continue
        jump = find_jump(obj, nets)
        if jump is not None and jump.id == host.id:
            found.append(obj)
    return sorted(found, key=lambda o: ipaddress.ip_address(object_ip(o)))


def forwarded(host: GarageMapObject) -> list[str]:
    return [ip for ip in (host.backup_forward or "").split(",") if ip]


def route(obj: GarageMapObject) -> tuple[str, GarageMapObject | None]:
    """(IP устройства, промежуточное устройство или None)."""
    ip = object_ip(obj)
    if not ip:
        raise NetBackupError(_("Укажите IP устройства в режиме правки схемы."))
    nets = lan_subnets()
    if not nets:
        raise NetBackupError(_("Сайт не видит локальную сеть территории: нужен VPN от сервера до роутера "
                               "кооператива и подсеть в настройке GARAGE_MAP_LAN_SUBNETS."))
    if reachable_ip(obj, nets):
        return ip, None
    jump = find_jump(obj, nets)
    if jump is None:
        raise NetBackupError(_("Адрес {ip} вне подсетей, которые видит сайт, и рядом на схеме нет "
                               "устройства, через которое до него дойти.", ip=ip))
    return ip, jump


# --- ssh --------------------------------------------------------------------

def _alias(obj: GarageMapObject) -> str:
    return f"coop-net-{obj.id}"


def _common_opts(obj: GarageMapObject) -> list[str]:
    return ["-F", "/dev/null", "-o", f"UserKnownHostsFile={known_hosts_path()}",
            "-o", "GlobalKnownHostsFile=/dev/null", "-o", f"HostKeyAlias={_alias(obj)}",
            "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=10",
            "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=3", "-o", "LogLevel=ERROR",
            "-o", "IdentitiesOnly=yes", "-i", ensure_key(), "-i", ensure_rsa_key()]


def ssh_command(obj: GarageMapObject, ip: str, jump: GarageMapObject | None, remote: str,
                password: bool = False) -> list[str]:
    ssh = shutil.which("ssh")
    if not ssh:
        raise NetBackupError(_("На сервере нет ssh-клиента (пакет openssh-client)."))
    cmd = [ssh] + _common_opts(obj)
    if jump is not None:
        proxy = [ssh] + _common_opts(jump) + ["-o", "BatchMode=yes", "-W", "%h:%p", f"root@{object_ip(jump)}"]
        cmd += ["-o", "ProxyCommand=" + " ".join(shlex.quote(p) for p in proxy)]
    if password:
        cmd += ["-o", "BatchMode=no", "-o", "PubkeyAuthentication=no",
                "-o", "PreferredAuthentications=password,keyboard-interactive", "-o", "NumberOfPasswordPrompts=1"]
    else:
        cmd += ["-o", "BatchMode=yes"]
    return cmd + [f"root@{ip}", remote]


def _ssh_error(stderr: bytes) -> str:
    text = stderr.decode("utf-8", "replace").strip()
    if "REMOTE HOST IDENTIFICATION HAS CHANGED" in text or "Host key verification failed" in text:
        return _("Ключ устройства не совпадает с прежним: устройство заменили или перепрошили. "
                 "Если это так, подключите его заново.")
    if "administratively prohibited" in text or "open failed" in text:
        return _("Промежуточное устройство не пускает к этому: подключите его заново и отметьте это устройство.")
    if "Permission denied" in text:
        return _("Устройство не пустило: неверный пароль или ключ сайта на нём не установлен.")
    lines = [line for line in text.splitlines() if line.strip() and not line.startswith("**")]
    return lines[-1] if lines else _("Не удалось подключиться к устройству.")


def run_ssh(cmd: list[str], stdin: bytes | None = None, password: str | None = None) -> bytes:
    env = dict(os.environ)
    askpass_dir = None
    try:
        if password is not None:
            askpass_dir = tempfile.mkdtemp(prefix="askpass-", dir=key_dir())
            askpass = os.path.join(askpass_dir, "askpass.sh")
            with open(askpass, "w", encoding="ascii") as fh:
                fh.write('#!/bin/sh\nprintf \'%s\\n\' "$COOP_SSH_PASSWORD"\n')
            os.chmod(askpass, 0o700)
            env.update(SSH_ASKPASS=askpass, SSH_ASKPASS_REQUIRE="force", COOP_SSH_PASSWORD=password)
        try:
            proc = subprocess.run(cmd, input=stdin if stdin is not None else b"", capture_output=True,
                                  timeout=SSH_TIMEOUT, env=env, start_new_session=True)
        except subprocess.TimeoutExpired:
            raise NetBackupError(_("Устройство не ответило вовремя.")) from None
        except OSError as exc:
            raise NetBackupError(str(exc)) from exc
    finally:
        if askpass_dir:
            shutil.rmtree(askpass_dir, ignore_errors=True)
    if proc.returncode != 0:
        raise NetBackupError(_ssh_error(proc.stderr))
    return proc.stdout


# --- архив ------------------------------------------------------------------

def manifest(data: bytes) -> dict[str, str]:
    """{путь файла: sha256} архива sysupgrade -b; ошибка — если это не архив."""
    if len(data) > MAX_ARCHIVE:
        raise NetBackupError(_("Слишком большой архив настроек."))
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
            result = {}
            for member in tar.getmembers():
                name = _member_name(member)
                if name == RESTORE_SCRIPT:
                    continue
                if member.isfile():
                    content = tar.extractfile(member).read()
                    if name == PACKAGES_FILE:  # порядок строк зависит от find — сравниваем по составу
                        content = b"\n".join(sorted(content.splitlines()))
                    result[name] = hashlib.sha256(content).hexdigest()
                elif member.issym():
                    result[name] = "->" + member.linkname
    except (tarfile.TarError, gzip.BadGzipFile, EOFError, OSError):
        raise NetBackupError(_("Устройство вернуло не архив настроек.")) from None
    if not any(name.startswith("etc/config/") for name in result):
        raise NetBackupError(_("В архиве нет /etc/config: это не копия настроек OpenWrt."))
    return result


def _member_name(member: tarfile.TarInfo) -> str:
    name = member.name
    while name.startswith("./"):
        name = name[2:]
    return name.lstrip("/")


def with_restore_script(data: bytes) -> bytes:
    """Архив с дописанным скриптом доустановки пакетов (RESTORE_SCRIPT)."""
    out = io.BytesIO()
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as src, tarfile.open(fileobj=out, mode="w:gz") as dst:
        mtime = 0
        for member in src.getmembers():
            if _member_name(member) == RESTORE_SCRIPT:
                continue
            mtime = max(mtime, member.mtime)
            dst.addfile(member, src.extractfile(member) if member.isfile() else None)
        body = RESTORE_SCRIPT_BODY.encode()
        info = tarfile.TarInfo(RESTORE_SCRIPT)
        info.size, info.mode, info.mtime = len(body), 0o755, mtime
        dst.addfile(info, io.BytesIO(body))
    return out.getvalue()


def archive_summary(item: GarageMapObjectFile) -> dict | None:
    """Что в копии: файлы настроек и пакеты сверх прошивки — для карточки."""
    try:
        with open(os.path.join(_upload_folder(), item.file_path), "rb") as fh:
            data = fh.read()
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
            names, packages, restore = [], [], False
            for member in tar.getmembers():
                name = _member_name(member)
                restore = restore or name == RESTORE_SCRIPT
                if not member.isfile() or name == RESTORE_SCRIPT:
                    continue
                if name == PACKAGES_FILE:
                    for line in tar.extractfile(member).read().decode("utf-8", "replace").splitlines():
                        pkg, _sep, where = line.partition("\t")
                        if where.strip() == "overlay":
                            packages.append(pkg.strip())
                else:
                    names.append("/" + name)
    except (OSError, tarfile.TarError, gzip.BadGzipFile, EOFError):
        return None
    configs = sorted(n.removeprefix("/etc/config/") for n in names if n.startswith("/etc/config/"))
    return {"configs": configs, "other": sorted(n for n in names if not n.startswith("/etc/config/")),
            "packages": sorted(set(packages)), "restore": restore}


def content_hash(files: dict[str, str]) -> str:
    return hashlib.sha256("\n".join(f"{k}\0{v}" for k, v in sorted(files.items())).encode()).hexdigest()


def describe_changes(old: dict[str, str] | None, new: dict[str, str]) -> str | None:
    if old is None:
        return None
    parts = []
    changed = sorted(k for k in new if k in old and old[k] != new[k])
    added = sorted(k for k in new if k not in old)
    removed = sorted(k for k in old if k not in new)
    if changed:
        parts.append(_("изменены") + ": " + ", ".join("/" + k for k in changed))
    if added:
        parts.append(_("добавлены") + ": " + ", ".join("/" + k for k in added))
    if removed:
        parts.append(_("удалены") + ": " + ", ".join("/" + k for k in removed))
    return "; ".join(parts) or None


def _upload_folder() -> str:
    return current_app.config["UPLOAD_FOLDER"]


def _latest_auto(obj: GarageMapObject) -> GarageMapObjectFile | None:
    autos = [f for f in obj.files if f.auto]
    return max(autos, key=lambda f: (f.uploaded_at, f.id)) if autos else None


def _file_manifest(item: GarageMapObjectFile) -> dict[str, str] | None:
    try:
        with open(os.path.join(_upload_folder(), item.file_path), "rb") as fh:
            return manifest(fh.read())
    except (OSError, NetBackupError):
        return None


def _safe_name(obj: GarageMapObject) -> str:
    base = obj.hostname or obj.title or f"device-{obj.id}"
    return "".join(c if c.isalnum() or c in "-_." else "-" for c in base)[:80] or f"device-{obj.id}"


def store_backup(obj: GarageMapObject, data: bytes, now: dt.datetime | None = None) -> GarageMapObjectFile | None:
    """Сохраняет архив, если настройки поменялись с прошлой копии; иначе None."""
    now = now or dt.datetime.now()
    files = manifest(data)
    digest = content_hash(files)
    previous = _latest_auto(obj)
    if previous is not None and previous.content_hash == digest:
        return None
    stored = f"{os.urandom(16).hex()}.tar.gz"
    with open(os.path.join(_upload_folder(), stored), "wb") as fh:
        fh.write(with_restore_script(data))
    item = GarageMapObjectFile(
        object_id=obj.id, file_path=stored, uploaded_at=now, auto=True, content_hash=digest,
        original_name=f"{_safe_name(obj)}-{now:%Y-%m-%d-%H%M}.tar.gz",
        changes=describe_changes(_file_manifest(previous) if previous else None, files),
    )
    obj.files.append(item)
    autos = sorted((f for f in obj.files if f.auto), key=lambda f: (f.uploaded_at, f.id or 0), reverse=True)
    for old in autos[KEEP_AUTO:]:
        obj.files.remove(old)
        try:
            os.remove(os.path.join(_upload_folder(), old.file_path))
        except OSError:
            pass
    return item


def backup_object(obj: GarageMapObject, now: dt.datetime | None = None) -> GarageMapObjectFile | None:
    """Снимает копию; итог — в полях объекта (commit — у вызывающего)."""
    now = now or dt.datetime.now()
    obj.backup_checked_at = now
    try:
        ip, jump = route(obj)
        data = run_ssh(ssh_command(obj, ip, jump, BACKUP_CMD))
        item = store_backup(obj, data, now)
    except NetBackupError as exc:
        obj.backup_error = str(exc)[:1000]
        raise
    obj.backup_error = None
    obj.backup_ok_at = now
    return item


INSTALL_SCRIPT = r"""set -e
cat > {path} <<'COOP_NET_EOF'
{device_script}
COOP_NET_EOF
grep -qxF {path} /etc/sysupgrade.conf 2>/dev/null || echo {path} >> /etc/sysupgrade.conf
f=/etc/dropbear/authorized_keys
touch "$f"
chmod 600 "$f"
grep -vF {drop} "$f" > "$f.new" || true
printf '%s\n' {lines} >> "$f.new"
mv "$f.new" "$f"
. /etc/openwrt_release
echo "FIRMWARE=$DISTRIB_ID $DISTRIB_RELEASE"
"""


def install_key(obj: GarageMapObject, password: str, forward: list[str] | None = None) -> None:
    """Заходит на устройство с паролем root и ставит ключ сайта; forward —
    IP устройств за ним, к которым ключ пускает (только из forward_candidates).
    Пароль передаётся ssh через askpass и нигде не сохраняется."""
    ip, jump = route(obj)
    allowed = {object_ip(o) for o in forward_candidates(obj)}
    forward = sorted({f for f in (forward or []) if f in allowed}, key=ipaddress.ip_address)
    keys = [pub.split()[1] for pub in public_keys()]
    lines = authorized_lines(forward)
    script = INSTALL_SCRIPT.format(drop=" ".join(f"-e {shlex.quote(k)}" for k in keys),
                                   lines=" ".join(shlex.quote(line) for line in lines),
                                   path=DEVICE_SCRIPT, device_script=device_script().rstrip("\n"))
    if not password:
        raise NetBackupError(_("Введите пароль root устройства."))
    # Устройство подключают заново (в том числе после перепрошивки) — прежний отпечаток забываем.
    _forget_host_key(obj)
    out = run_ssh(ssh_command(obj, ip, jump, "sh -s", password=True), stdin=script.encode(), password=password)
    for line in out.decode("utf-8", "replace").splitlines():
        if line.startswith("FIRMWARE="):
            obj.firmware = line.removeprefix("FIRMWARE=").strip()[:100] or None
    obj.net_backup = True
    obj.backup_forward = ",".join(forward) or None


def _forget_host_key(obj: GarageMapObject) -> None:
    path = known_hosts_path()
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.readlines()
    except OSError:
        return
    alias = _alias(obj)
    keep = [line for line in lines if line.split(" ", 1)[0] not in (alias, f"[{alias}]:22")]
    if len(keep) != len(lines):
        with open(path, "w", encoding="utf-8") as fh:
            fh.writelines(keep)


def card_context(obj: GarageMapObject) -> dict:
    """Что показать в карточке: куда идёт копия, надо ли переподключить."""
    ctx = {"jump": None, "route_error": None, "candidates": [], "forwarded": forwarded(obj), "missing": []}
    try:
        _ip, ctx["jump"] = route(obj)
    except NetBackupError as exc:
        ctx["route_error"] = str(exc)
    if not ctx["route_error"]:
        ctx["candidates"] = forward_candidates(obj)
        # за устройством ждут копии те, к кому ключ на нём пока не пускает
        ctx["missing"] = [o for o in ctx["candidates"] if o.net_backup and object_ip(o) not in ctx["forwarded"]]
    latest = _latest_auto(obj)
    ctx["summary"] = archive_summary(latest) if latest else None
    return ctx


def stale_devices(now: dt.datetime | None = None) -> list[GarageMapObject]:
    now = now or dt.datetime.now()
    stale = []
    for obj in database.db_session.query(GarageMapObject).filter(GarageMapObject.net_backup.is_(True)):
        since = obj.backup_ok_at or obj.backup_checked_at  # ни одной удачной — считаем от первой попытки
        if since is not None and now - since > STALE_AFTER:
            stale.append(obj)
    return stale


def run_all() -> tuple[int, int, list[str]]:
    """Копии всех подключённых устройств: (снято, изменилось, ошибки)."""
    done = changed = 0
    errors = []
    objs = database.db_session.query(GarageMapObject).filter(GarageMapObject.net_backup.is_(True)).all()
    for obj in objs:
        try:
            if backup_object(obj) is not None:
                changed += 1
            done += 1
        except NetBackupError as exc:
            errors.append(f"{obj.title or obj.hostname or obj.id}: {exc}")
        database.db_session.commit()
    return done, changed, errors


# --- страница администратора -----------------------------------------------------

def _device_objects() -> list[GarageMapObject]:
    objs = database.db_session.query(GarageMapObject).filter(GarageMapObject.kind.in_(BACKUP_KINDS)).all()
    # подключённые сверху, дальше по названию
    return sorted(objs, key=lambda o: (not o.net_backup, (o.title or o.hostname or o.ip_address or "").lower(), o.id))


@bp.route("/net-backups")
@admin_required
def net_backups_page():
    """«Администрирование» → «Копии настроек сети»: все OpenWrt-устройства схемы."""
    objs = _device_objects()
    return render_template("garage_map/net_backups.html", items=[(o, card_context(o)) for o in objs])


@bp.route("/object/<int:object_id>/net-backup")
@admin_required
def net_backup_fragment(object_id):
    """Карточка одного устройства страницы копий — перерисовать после действия."""
    obj = _get_object(object_id)
    return render_template("garage_map/_net_backup_item.html", obj=obj, nb=card_context(obj))


# --- маршруты карточки --------------------------------------------------------

def _check_kind(obj):
    if obj.kind not in BACKUP_KINDS:
        raise NetBackupError(_("Копии настроек снимаются только с Wi-Fi-устройств на OpenWrt."))


@bp.route("/object/<int:object_id>/net-backup/connect", methods=["POST"])
@admin_required
def net_backup_connect(object_id):
    obj = _get_object(object_id)
    try:
        _check_kind(obj)
        install_key(obj, request.form.get("password") or "", request.form.getlist("forward"))
    except NetBackupError as exc:
        database.db_session.rollback()
        return jsonify(ok=False, error=str(exc)), 400
    name = obj.title or obj.hostname or obj.ip_address or obj.id
    audit.record("garage_map.net_backup_connect",
                 f"Схема: на устройство «{name}» поставлен ключ сайта для копий настроек"
                 + (f" (проход к {obj.backup_forward})" if obj.backup_forward else ""),
                 entity_type="garage_map_object", entity_id=obj.id)
    database.db_session.commit()
    level = "success"
    try:
        backup_object(obj)
        message = _("Устройство подключено, первая копия настроек снята.")
    except NetBackupError as exc:
        message = _("Ключ поставлен, но копию снять не удалось: {error}", error=str(exc))
        level = "warning"
    database.db_session.commit()
    return jsonify(ok=True, message=message, level=level)


@bp.route("/object/<int:object_id>/net-backup/run", methods=["POST"])
@admin_required
def net_backup_run(object_id):
    obj = _get_object(object_id)
    try:
        _check_kind(obj)
        item = backup_object(obj)
    except NetBackupError as exc:
        database.db_session.commit()
        return jsonify(ok=False, error=str(exc)), 502
    database.db_session.commit()
    return jsonify(ok=True, message=None if item else _("Настройки не менялись с прошлой копии."))


@bp.route("/object/<int:object_id>/net-backup/disable", methods=["POST"])
@admin_required
def net_backup_disable(object_id):
    obj = _get_object(object_id)
    obj.net_backup = False
    obj.backup_error = None
    name = obj.title or obj.hostname or obj.ip_address or obj.id
    audit.record("garage_map.net_backup_disable", f"Схема: копии настроек устройства «{name}» отключены",
                 entity_type="garage_map_object", entity_id=obj.id)
    database.db_session.commit()
    return jsonify(ok=True, message=_("Копии отключены. Ключ сайта на устройстве остался: удалить его можно "
                                      "в LuCI, «Система → Администрирование → Ключи SSH»."))
