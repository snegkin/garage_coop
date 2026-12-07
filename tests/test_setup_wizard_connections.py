"""Мастер первоначальной настройки: блок «Подключения» — статус входов,
мессенджеров, почты, банка, обмена через Диск и резервных копий."""
import re

from app.bank_api import crypto
from app.models import DiskExchangeSettings, MaxSettings, RoleEnum

from tests.conftest import login, make_user


def _badge(body, key):
    block = re.search(r'data-connection="%s".*?</a>' % key, body, re.S).group(0)
    return "настроено" if "bg-success" in block else ("не настроено" if "bg-secondary" in block else None)


def test_connections_block(db, client, app):
    make_user(db, "adm", "pw", role=RoleEnum.CHAIRMAN, is_admin=True)
    db.commit()
    login(client, "adm", "pw")
    body = client.get("/setup/").get_data(as_text=True)
    assert "Подключения" in body
    for key in ("external_login", "max", "telegram", "sms", "mailbox", "bank", "postal", "disk", "backup"):
        assert _badge(body, key) == "не настроено", key
    assert _badge(body, "features") is None  # без статуса — просто страница

    db.add(MaxSettings(bot_token_encrypted=crypto.encrypt("t")))
    db.add(DiskExchangeSettings(token_encrypted=crypto.encrypt("y0")))
    db.commit()
    body = client.get("/setup/").get_data(as_text=True)
    assert _badge(body, "max") == "настроено" and _badge(body, "disk") == "настроено"

    db.query(DiskExchangeSettings).update({"renew_error": "revoked"})
    db.commit()
    body = client.get("/setup/").get_data(as_text=True)
    assert _badge(body, "disk") == "не настроено" and "подключите заново" in body


def test_forwarded_max_counts_as_configured(db, client, app):
    make_user(db, "adm", "pw", role=RoleEnum.CHAIRMAN, is_admin=True)
    db.commit()
    login(client, "adm", "pw")
    app.config["MAX_RECEIVE"] = "forwarded"
    try:
        body = client.get("/setup/").get_data(as_text=True)
    finally:
        app.config["MAX_RECEIVE"] = ""
    assert _badge(body, "max") == "настроено" and "общий бот основного кооператива" in body
