"""Просмотр логов сервера (app/system_logs.py)."""
import pytest

from app import system_logs
from app.models import RoleEnum
from tests.conftest import make_user, login


@pytest.fixture
def log_dir(app, tmp_path):
    app.config["LOG_FOLDER"] = str(tmp_path)
    (tmp_path / "sync_bank_accounts.log").write_text(
        "строка 1\n[2026-10-02] выписка — ОШИБКА: сбой\nстрока 3\n", encoding="utf-8",
    )
    (tmp_path / "secret.txt").write_text("не лог")
    return tmp_path


def _chairman(db, client):
    make_user(db, "chair_logs", "pass12345", role=RoleEnum.CHAIRMAN, is_admin=True)
    db.commit()
    login(client, "chair_logs", "pass12345")


def test_index_lists_only_log_files(app, db, client, log_dir):
    _chairman(db, client)
    html = client.get("/logs/bank/").get_data(as_text=True)
    assert "sync_bank_accounts.log" in html
    assert "secret.txt" not in html


def test_view_highlights_errors_and_filters(app, db, client, log_dir):
    _chairman(db, client)
    html = client.get("/logs/bank/sync_bank_accounts.log").get_data(as_text=True)
    assert "строка 1" in html and "text-danger" in html

    html = client.get("/logs/bank/sync_bank_accounts.log?errors=1").get_data(as_text=True)
    assert "ОШИБКА: сбой" in html and "строка 1" not in html

    html = client.get("/logs/bank/sync_bank_accounts.log?q=СТРОКА 3").get_data(as_text=True)
    assert "строка 3" in html and "строка 1" not in html


def test_download(app, db, client, log_dir):
    _chairman(db, client)
    resp = client.get("/logs/bank/sync_bank_accounts.log/download")
    assert resp.status_code == 200 and "ОШИБКА" in resp.get_data(as_text=True)


@pytest.mark.parametrize("name", ["secret.txt", "..%2Fcoop.db", "missing.log"])
def test_files_outside_list_are_not_served(app, db, client, log_dir, name):
    _chairman(db, client)
    assert client.get(f"/logs/bank/{name}").status_code == 404


def test_board_member_has_no_access(app, db, client, log_dir):
    make_user(db, "board_logs", "pass12345", role=RoleEnum.BOARD)
    db.commit()
    login(client, "board_logs", "pass12345")
    resp = client.get("/logs/bank/sync_bank_accounts.log")
    assert resp.status_code in (302, 403)
    assert "ОШИБКА" not in resp.get_data(as_text=True)


def test_read_tail_returns_last_lines_of_big_file(tmp_path):
    path = tmp_path / "big.log"
    path.write_text("".join(f"line {i}\n" for i in range(100_000)))
    lines, truncated = system_logs.read_tail(str(path), 200)
    assert truncated and len(lines) == 200
    assert lines[0] == "line 99800" and lines[-1] == "line 99999"


def test_read_tail_small_file_not_truncated(tmp_path):
    path = tmp_path / "small.log"
    path.write_text("a\nb\n")
    assert system_logs.read_tail(str(path), 200) == (["a", "b"], False)


@pytest.mark.parametrize("line, level", [
    # тело успешного ответа с "hasException"/"error" — не ошибка
    ('2026-10-02 08:51:03,314 [121104] ← 200 GET https://x (335 мс) {"error": 0, "hasException": false}', None),
    ("2026-10-02 08:51:03,314 [121104] ← 500 GET https://x (335 мс) {}", "error"),
    ("2026-10-02 08:51:03,314 [121104] ✗ GET https://x (0 мс): ConnectionError()", "error"),
    ("2026-10-02 08:51:03,314 [121104] → POST https://x error=1", None),
    ("Traceback (most recent call last):", "error"),
    ("ValueError: Could not deserialize key data.", "error"),
    ("[2026-09-12T07:08:06] счёт: выписка — ОШИБКА: сбой", "error"),
    ("2026-10-02 09:00:22,156 [1] WARNING app.errors: Bad form input", "warning"),
    ('  File "/x/errors.py", line 92, in _bad_form_input', None),
    ("[2026-10-09T02:53:13] Ошибка подключения к eWeLink: Сетевая ошибка при обращении к eWeLink", "error"),
    ("[2026-10-09T09:20:15] Регистратор-4 / Камера 6: ffmpeg завершился с кодом 145: "
     "Error opening input files: Connection refused", "error"),
    ("[2026-10-09T09:20:15] Регистратор 4: не удалось построить общий смонтированный кадр.", "error"),
    ("[2026-10-09T09:20:15] Снято кадров: 0, ошибок: 6.", "error"),
    ("[2026-10-09T09:21:05] Опрошено устройств: 3, ошибок: 0.", None),
])
def test_line_level(line, level):
    assert system_logs.line_level(line) == level


def test_errors_filter_finds_rare_errors_beyond_line_window(app, db, client, log_dir):
    # Как poll_ewelink.log: ошибка, а за ней больше LINE_CHOICES[-1] строк без ошибок.
    ok = "".join(f"[2026-10-09T09:{i % 60:02d}:05] Опрошено устройств: 3, ошибок: 0.\n" for i in range(12_000))
    (log_dir / "poll_ewelink.log").write_text(
        "[2026-10-09T02:53:13] Ошибка подключения к eWeLink: таймаут\n" + ok, encoding="utf-8",
    )
    _chairman(db, client)
    html = client.get("/logs/electricity/poll_ewelink.log?errors=1").get_data(as_text=True)
    assert "Ошибка подключения к eWeLink" in html and "Опрошено устройств" not in html


def test_alembic_noise_hidden_by_default(app, db, client, log_dir):
    (log_dir / "poll.log").write_text(
        "2026-09-06 07:08:04,769 INFO alembic.runtime.plugins: setup plugin alembic.autogenerate.schemas\n"
        "INFO  [alembic.runtime.migration] Context impl SQLiteImpl.\n"
        "[2026-09-06T07:08:07] баланс обновлён\n",
        encoding="utf-8",
    )
    _chairman(db, client)
    html = client.get("/logs/server/poll.log").get_data(as_text=True)
    assert "баланс обновлён" in html and "setup plugin" not in html and "Context impl" not in html
    html = client.get("/logs/server/poll.log?noise=1").get_data(as_text=True)
    assert "setup plugin" in html and "Context impl" in html


def test_gzip_archive_viewed_and_downloaded(app, db, client, log_dir):
    import gzip
    with gzip.open(log_dir / "poll_ewelink.log.2.gz", "wt", encoding="utf-8") as f:
        f.write("".join(f"строка {i}\n" for i in range(1000)) + "[2026-10-09T02:53:13] Ошибка подключения к eWeLink\n")
    _chairman(db, client)
    assert "poll_ewelink.log.2.gz" in client.get("/logs/electricity/").get_data(as_text=True)

    html = client.get("/logs/electricity/poll_ewelink.log.2.gz?lines=200&noise=1").get_data(as_text=True)
    assert "строка 999" in html and "строка 801<" in html and "строка 800<" not in html
    html = client.get("/logs/electricity/poll_ewelink.log.2.gz?errors=1").get_data(as_text=True)
    assert "Ошибка подключения" in html and "строка 999" not in html

    resp = client.get("/logs/electricity/poll_ewelink.log.2.gz/download")
    assert resp.mimetype == "application/gzip"
    assert gzip.decompress(resp.data).decode().startswith("строка 0\n")


def test_server_section_has_unassigned_logs_only(app, db, client, log_dir):
    (log_dir / "backup_db.log").write_text("копия\n", encoding="utf-8")
    (log_dir / "new_cron_script.log").write_text("x\n", encoding="utf-8")
    _chairman(db, client)
    html = client.get("/logs/server/").get_data(as_text=True)
    assert "backup_db.log" in html and "new_cron_script.log" in html
    assert "sync_bank_accounts.log" not in html
    bank = client.get("/logs/bank/").get_data(as_text=True)
    assert "sync_bank_accounts.log" in bank and "backup_db.log" not in bank
    # Чужой файл из другого раздела по адресу раздела не открывается.
    assert client.get("/logs/bank/backup_db.log").status_code == 404
    assert client.get("/logs/nope/").status_code == 404


def test_api_log_filtered_by_section_hosts(app, db, client, log_dir):
    (log_dir / "external_api-2026-11-12.log").write_text(
        "2026-11-12 14:39:43,066 [1] → POST https://api.modulbank.ru/v1/account-info {}\n"
        "2026-11-12 14:39:43,153 [1] ← 400 POST https://api.modulbank.ru/v1/account-info (86 мс) <html>\n"
        "тело ответа банка\n"
        "2026-11-12 14:40:00,000 [2] → GET https://eu-apia.coolkit.cc/v2/device\n"
        "2026-11-12 14:40:00,100 [2] ← 200 GET https://eu-apia.coolkit.cc/v2/device (10 мс) {}\n"
        "ответ eWeLink\n",
        encoding="utf-8",
    )
    _chairman(db, client)
    bank = client.get("/logs/bank/external_api-2026-11-12.log").get_data(as_text=True)
    assert "modulbank" in bank and "тело ответа банка" in bank
    assert "coolkit" not in bank and "ответ eWeLink" not in bank
    power = client.get("/logs/electricity/external_api-2026-11-12.log").get_data(as_text=True)
    assert "coolkit" in power and "ответ eWeLink" in power and "modulbank" not in power
    full = client.get("/logs/server/external_api-2026-11-12.log").get_data(as_text=True)
    assert "modulbank" in full and "coolkit" in full
    # Видеонаблюдение к внешним API не обращается — журнала там нет.
    assert client.get("/logs/surveillance/external_api-2026-11-12.log").status_code == 404


def test_section_pages_link_to_their_logs(app, db, client, log_dir):
    _chairman(db, client)
    html = client.get("/finance/bank-accounts").get_data(as_text=True)
    assert 'href="/logs/bank/"' in html
    html = client.get("/surveillance/").get_data(as_text=True)
    assert 'href="/logs/surveillance/"' in html


def test_network_section_shows_router_logs_from_own_folder(app, db, client, log_dir, tmp_path_factory):
    _chairman(db, client)
    # без ROUTER_LOG_FOLDER раздела нет
    app.config["ROUTER_LOG_FOLDER"] = ""
    assert client.get("/logs/network/").status_code == 404
    routers = tmp_path_factory.mktemp("coop-routers")
    (routers / "10.77.0.2-GM-Voschod-Link1.log").write_text(
        "2026-12-15T09:14:39.381366+03:00 GM-Voschod-Link1 daemon.notice netifd: Network device 'eth0' link is down\n"
        "2026-12-15T09:14:40.000000+03:00 GM-Voschod-Link1 kern.err kernel: сбой\n"
        "2026-12-15T09:14:41.000000+03:00 GM-Voschod-Link1 daemon.info dropbear[1]: ok\n", encoding="utf-8")
    (routers / "10.77.0.2-GM-Voschod-Link1.log.1.gz").write_bytes(__import__("gzip").compress(b"old\n"))
    app.config["ROUTER_LOG_FOLDER"] = str(routers)
    try:
        html = client.get("/logs/network/").get_data(as_text=True)
        assert "10.77.0.2-GM-Voschod-Link1.log" in html and "sync_bank_accounts.log" not in html
        assert "10.77.0.2-GM-Voschod-Link1.log.1.gz" in html
        page = client.get("/logs/network/10.77.0.2-GM-Voschod-Link1.log").get_data(as_text=True)
        assert "link is down" in page
        # файлы раздела не видны в других разделах и наоборот
        assert client.get("/logs/server/10.77.0.2-GM-Voschod-Link1.log").status_code == 404
        assert client.get("/logs/network/sync_bank_accounts.log").status_code == 404
        assert client.get("/logs/network/..%2Fsecret.txt").status_code == 404
        assert 'href="/logs/network/"' in client.get("/garages/map/net-backups").get_data(as_text=True)
    finally:
        app.config["ROUTER_LOG_FOLDER"] = ""


@pytest.mark.parametrize("line, level", [
    ("2026-12-15T09:14:39.381366+03:00 H daemon.notice netifd: Network device 'eth0' link is down", "warning"),
    ("2026-12-15T09:14:39.381366+03:00 H kern.err kernel: x", "error"),
    ("2026-12-15T09:14:39.381366+03:00 H daemon.warn hostapd: y", "warning"),
    ("2026-12-15T09:14:39.381366+03:00 H daemon.info dropbear[1]: error in name only", None),
])
def test_router_syslog_line_level(line, level):
    assert system_logs.line_level(line) == level
