"""
BEHIND_PROXY=1 (config.py, app/__init__.py: ProxyFix) — приложение за nginx
(см. INSTALL.md) берёт адрес и схему посетителя из X-Forwarded-*.
"""
import pytest
from flask import request


@pytest.mark.parametrize("seen_by_app", [
    pytest.param(("203.0.113.7", "https"), marks=pytest.mark.app_config(BEHIND_PROXY=True), id="nginx"),
    pytest.param(("127.0.0.1", "http"), marks=pytest.mark.app_config(BEHIND_PROXY=False), id="direct"),
])
def test_behind_proxy_trusts_forwarded_headers(app, client, seen_by_app):
    """BEHIND_PROXY=1 — адрес и схема посетителя из заголовков nginx;
    без него заголовки игнорируются (их мог бы подделать кто угодно)."""
    app.add_url_rule("/_whoami", view_func=lambda: [request.remote_addr, request.scheme], endpoint="_whoami")
    resp = client.get("/_whoami", headers={"X-Forwarded-For": "203.0.113.7", "X-Forwarded-Proto": "https"},
                      environ_base={"REMOTE_ADDR": "127.0.0.1"})
    assert tuple(resp.json) == seen_by_app
