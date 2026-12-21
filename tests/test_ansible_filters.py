"""Фильтры плейбука (deployment/ansible/filter_plugins/coop.py): проверка
coop_extra_instances и сдвиг минут cron. Модуль загружается по пути, без
ansible."""

import importlib.util
import os

import pytest

_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "deployment", "ansible", "filter_plugins", "coop.py")
_spec = importlib.util.spec_from_file_location("coop_filters", _PATH)
coop = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(coop)

PRIMARY = {
    "app_user": "coop",
    "app_port": 8000,
    "coop_domain": "xn--main.xn--p1ai",
    "coop_domain_aliases": ["main.example.ru"],
    "app_secret_key": "p" * 40,
    "service_name": "garage-coop",
    "cron_jobs": [{"name": "backup_db"}, {"name": "poll_messengers"}],
}


def _inst(**kw):
    base = {"name": "coop2", "domain": "xn--second.xn--p1ai", "port": 8001,
            "secret_key": "s" * 40, "bank_api_encryption_key": "b"}
    base.update(kw)
    return base


def test_empty():
    assert coop.coop_instances([], PRIMARY) == []
    assert coop.coop_instances(None, PRIMARY) == []


def test_derived_fields_and_defaults():
    [a, b] = coop.coop_instances(
        [_inst(), _inst(name="coop3", domain="c3.example.ru", port="8002", cron_minute_offset=65)], PRIMARY)
    assert a["user"] == "coop2"
    assert a["env_file"] == "/home/coop2/coop.env"
    assert a["instance_dir"] == "/home/coop2/instance"
    assert a["service"] == "garage-coop-coop2"
    assert a["cron_minute_offset"] == 7          # 7 × номер в списке
    assert a["env_extra"] == {} and a["backup_agent_pubkeys"] == []
    assert b["port"] == 8002 and b["cron_minute_offset"] == 5


@pytest.mark.parametrize("kw, message", [
    ({"name": ""}, "не заданы name"),
    ({"name": "Coop2"}, "name —"),
    ({"name": "coop"}, "app_user"),
    ({"domain": "гм-восход.рф"}, "punycode"),
    ({"domain": "xn--main.xn--p1ai"}, "coop_domain"),
    ({"port": 8000}, "port"),
    ({"port": "x"}, "port — число"),
    ({"secret_key": "short"}, "короче 32"),
    ({"secret_key": "p" * 40}, "как у основного"),
    ({"cron_enable": ["nope"]}, "nope"),
    ({"typo_field": 1}, "неизвестные поля typo_field"),
    ({"name": "garage-coop-auto-moto-4"}, "без «garage-coop-»"),
    ({"aliases": "second.example.ru"}, "aliases — список"),
    ({"aliases": ["второй.рф"]}, "punycode"),
    ({"aliases": ["main.example.ru"]}, "основного"),
    ({"domain": "main.example.ru"}, "основного"),
    ({"aliases": ["xn--second.xn--p1ai"]}, "повторяются"),
])
def test_validation(kw, message):
    with pytest.raises(coop.AnsibleFilterError, match=message):
        coop.coop_instances([_inst(**kw)], PRIMARY)


@pytest.mark.parametrize("field, value", [("name", "coop2"), ("port", 8001), ("domain", "xn--second.xn--p1ai")])
def test_duplicates(field, value):
    other = {"name": "coop3", "port": 8002, "domain": "c3.example.ru", field: value}
    with pytest.raises(coop.AnsibleFilterError, match="уже занят"):
        coop.coop_instances([_inst(), _inst(**other)], PRIMARY)


def test_aliases():
    [a] = coop.coop_instances([_inst(aliases=["second.example.ru"])], PRIMARY)
    assert a["aliases"] == ["second.example.ru"]
    assert coop.coop_instances([_inst()], PRIMARY)[0]["aliases"] == []


def test_alias_taken_by_other_instance():
    with pytest.raises(coop.AnsibleFilterError, match="уже занят"):
        coop.coop_instances([_inst(aliases=["c3.example.ru"]),
                             _inst(name="coop3", port=8002, domain="c3.example.ru")], PRIMARY)


PRIMARY_FULL = {
    **PRIMARY,
    "app_bank_api_encryption_key": "k" * 20,
    "recaptcha_site_key": "rs",
    "recaptcha_secret_key": "rk",
    "app_env_extra": {"FOO": "bar"},
    "cron_enable": ["poll_messengers"],
    "cron_disable": [],
    "backup_agent_pubkeys": ["ssh-ed25519 AAAA primary"],
    "rclone_yandex_token": "",
    "restore_db_file": "",
    "restore_source_instance_dir": "",
    "app_dir": "/home/coop/garage_coop",
    "app_instance_dir": "/home/coop/garage_coop/instance",
}


def test_coop_all_primary_first_and_uniform():
    coops = coop.coop_all(PRIMARY_FULL, [_inst(cron_enable=["backup_db"])])
    assert [c["name"] for c in coops] == ["coop", "coop2"]
    p, extra = coops
    # основной — владелец кода: .env в app_dir, без сдвига минут, служба без префикса
    assert p["is_primary"] and p["owns_code"]
    assert p["env_file"] == "/home/coop/garage_coop/.env"
    assert p["instance_dir"] == "/home/coop/garage_coop/instance"
    assert p["cron_minute_offset"] == 0
    assert p["service"] == "garage-coop"
    assert p["home"] == "/home/coop" and p["user"] == "coop"
    assert p["domain"] == "xn--main.xn--p1ai" and p["aliases"] == ["main.example.ru"]
    assert p["port"] == 8000
    assert p["cron_enable"] == ["poll_messengers"]
    assert p["env_extra"] == {"FOO": "bar"}
    assert p["backup_agent_pubkeys"] == ["ssh-ed25519 AAAA primary"]
    # дополнительный — в той же схеме, но не владелец кода
    assert not extra["is_primary"] and not extra["owns_code"]
    assert extra["env_file"] == "/home/coop2/coop.env"
    assert extra["service"] == "garage-coop-coop2"
    assert extra["cron_minute_offset"] == 7
    assert extra["cron_enable"] == ["backup_db"]
    # у обоих один набор ключей
    assert set(p) == set(extra)


def test_coop_all_no_extras():
    [p] = coop.coop_all(PRIMARY_FULL, [])
    assert p["name"] == "coop" and p["owns_code"]


@pytest.mark.parametrize("minute, offset, expected", [
    ("30", 7, "37"),
    ("55", 7, "2"),
    ("*/5", 7, "2-59/5"),
    ("*/5", 10, "*/5"),
    ("*", 7, "*"),
    ("0,30", 7, "7,37"),
    ("10-20", 7, "10-20"),
    (0, 0, "0"),
])
def test_cron_shift_minute(minute, offset, expected):
    assert coop.cron_shift_minute(minute, offset) == expected


def test_landings():
    assert coop.coop_landings([], ["main.ru"]) == []
    [land] = coop.coop_landings([{"domain": "free.ru", "aliases": ["www.free.ru"]}], ["main.ru", None])
    assert land == {"domain": "free.ru", "aliases": ["www.free.ru"], "service": "landing-free.ru"}


@pytest.mark.parametrize("landings, message", [
    ([{"domain": "main.ru"}], "уже у кооператива"),
    ([{"domain": "free.ru", "aliases": ["main.ru"]}], "уже у кооператива"),
    ([{"domain": "свободный.рф"}], "punycode"),
    ([{"domain": "free.ru"}, {"domain": "x.ru", "aliases": ["free.ru"]}], "дважды"),
    ([{"domain": "free.ru", "email": "a@b"}], "неизвестные поля"),
    ([{"aliases": []}], "domain"),
])
def test_landings_validation(landings, message):
    with pytest.raises(coop.AnsibleFilterError, match=message):
        coop.coop_landings(landings, ["main.ru"])


def test_landing_links():
    land = "xn--80accnoqddrba8bde6m0a.xn--p1ai"
    domains = [f"10.{land}", "xn----dtbbg1boax0b.xn--p1ai", f"2.{land}", land, f"2.{land}", "", None]
    links = coop.landing_links(domains, land)
    assert [link["label"] for link in links] == ["2.автомотолюбитель.рф", "10.автомотолюбитель.рф"]
    assert links[0]["url"] == f"https://2.{land}"
    assert coop.landing_links([], land) == []


# --- lan_vpn_peers: WireGuard от сервера до роутеров кооперативов

KEY1 = "CzFsCwZsLXmhb165ZCqfj2sHmBOqWrG4/6Cu3wvs6QI="
KEY2 = "6hZDIM+TPMNuKT6EvfSdsVtcHDI5UIo+VJAio9iN6Cg="


def _peer(**kw):
    base = {"name": "link1", "public_key": KEY1, "address": "10.77.0.2", "subnets": ["192.168.2.0/24"]}
    base.update(kw)
    return base


def test_lan_vpn_peers_normalized():
    assert coop.coop_lan_vpn([], "10.77.0.1/24", []) == []
    [a, b] = coop.coop_lan_vpn(
        [_peer(), _peer(name="r2", public_key=KEY2, address="10.77.0.3/32", subnets="10.20.0.0/24, 10.21.0.1/24",
                        coop="coop2")],
        "10.77.0.1/24", ["coop2"])
    assert a["coop"] == "" and a["allowed_ips"] == "10.77.0.2/32, 192.168.2.0/24"
    assert b["subnets"] == ["10.20.0.0/24", "10.21.0.0/24"] and b["coop"] == "coop2"


HTTPS_ID = "0B3F6a52-1c1e-4b7e-9d3a-5f0f3f1f9a11"


def test_lan_vpn_https_id():
    path = "/0123456789abcdef"
    [a] = coop.coop_lan_vpn([_peer(https_id=HTTPS_ID)], "10.77.0.1/24", [], path)
    assert a["https_id"] == HTTPS_ID.lower()
    assert coop.coop_lan_vpn([_peer()], "10.77.0.1/24", [])[0]["https_id"] == ""
    r2 = _peer(name="r2", public_key=KEY2, address="10.77.0.3", subnets=["10.20.0.0/24"], https_id=HTTPS_ID)
    for peers, bad_path, error in [([_peer(https_id="abc")], path, "UUID"),
                                   ([_peer(https_id=HTTPS_ID)], "", "lan_vpn_https_path"),
                                   ([_peer(https_id=HTTPS_ID)], "/a b; }0123456789abcdef", "lan_vpn_https_path"),
                                   ([_peer(https_id=HTTPS_ID), r2], path, "уже у другого")]:
        with pytest.raises(coop.AnsibleFilterError, match=error):
            coop.coop_lan_vpn(peers, "10.77.0.1/24", [], bad_path)


@pytest.mark.parametrize("peers, error", [
    ([_peer(public_key="xxx")], "public_key"),
    ([_peer(), _peer(name="r2", address="10.77.0.3")], "уже у другого"),
    ([_peer(address="10.77.0.1")], "уже занят"),
    ([_peer(address="10.78.0.2")], "вне сети туннеля"),
    ([_peer(subnets=["10.77.0.0/16"])], "пересекается с туннелем"),
    ([_peer(), _peer(name="r2", public_key=KEY2, address="10.77.0.3", subnets=["192.168.2.128/25"])],
     "пересекается с 192.168.2.0/24"),
    ([_peer(coop="nope")], "нет такого"),
    ([_peer(subnets=[])], "не заданы subnets"),
    ([_peer(endpoint="x")], "неизвестные поля"),
])
def test_lan_vpn_peers_rejected(peers, error):
    with pytest.raises(coop.AnsibleFilterError, match=error):
        coop.coop_lan_vpn(peers, "10.77.0.1/24", [])
