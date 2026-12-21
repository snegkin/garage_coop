"""
Общие фикстуры для тестов.

Каждый тест получает своё приложение на чистой БД — копии шаблонной
(db_template), накатанной через Alembic, как в реальном приложении, а не
Base.metadata.create_all(), чтобы тесты ловили и ошибки в самих миграциях.
create_app() на копии всё равно вызывает run_migrations(), но на БД, уже
стоящей на head, это no-op. Что ещё не считается в каждом тесте заново — см.
tests/speedups.py.

CSRF в тестовом конфиге выключен (WTF_CSRF_ENABLED=False) — самой CSRF-защите
посвящён tests/test_security.py, в остальных тестах она бы только мешала
писать проверки бизнес-логики. Другие настройки для отдельного теста —
@pytest.mark.app_config(ИМЯ=значение).

Приложение импортируется внутри фикстур, а не наверху: conftest загружает и
управляющий процесс xdist, которому оно не нужно, — это ~3 с на каждый запуск.
"""
import datetime as dt
import fcntl
import functools
import gc
import hashlib
import os
import shutil
import sqlite3
import tempfile
from importlib import metadata
from pathlib import Path

import pytest

from config import Config

ROOT = Path(__file__).resolve().parent.parent


class TestConfig(Config):
    TESTING = True
    WTF_CSRF_ENABLED = False
    RATELIMIT_ENABLED = False
    SECRET_KEY = "test-secret-key"
    # Строка длиннее String(n) — ошибка, а не молчаливая запись (SQLite
    # длину не проверяет), см. app/database.py: _check_string_lengths.
    STRICT_STRING_LENGTHS = True


def pytest_sessionfinish():
    """Память завершающегося процесса вернёт система: без freeze() Python ещё
    ~2 с разбирает по одному всё, что накопилось за прогон. collect() — чтобы
    pytest успел сообщить об ошибках в деструкторах."""
    gc.collect()
    gc.freeze()


def _db_template_key():
    """От чего зависит содержимое шаблонной БД: миграции и код приложения,
    который они выполняют, версии библиотек и сегодняшний день — миграции
    записывают текущее время, вчерашнее тестам видеть незачем."""
    digest = hashlib.sha256()
    sources = [ROOT / "alembic.ini", *(ROOT / "app" / name for name in ("database.py", "models.py", "vote_ledger.py")),
               *sorted((ROOT / "migrations").rglob("*.py"))]
    for path in sources:
        digest.update(f"{path.relative_to(ROOT)}\0".encode() + path.read_bytes() + b"\0")
    versions = [metadata.version("alembic"), metadata.version("sqlalchemy"), sqlite3.sqlite_version]
    digest.update(" ".join([*versions, dt.date.today().isoformat()]).encode())
    return digest.hexdigest()[:16]


@pytest.fixture(scope="session")
def db_template(request, tmp_path_factory):
    """Файл БД со схемой последней ревизии. Все миграции с нуля — ~10 с, поэтому
    готовый файл лежит в .pytest_cache и общий для всех воркеров и запусков;
    пересобирается, когда меняется _db_template_key (вручную — pytest --cache-clear)."""
    from app import database
    from tests import speedups
    speedups.install()
    # За прогон миграции не меняются — незачем перечитывать 200 файлов в каждом create_app().
    database._head_revisions = functools.cache(database._head_revisions)

    path = tmp_path_factory.mktemp("db_template") / "template.db"
    folder = request.config.cache.mkdir("db_template")
    cached = folder / f"{_db_template_key()}.db"
    with open(folder / "lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # собирает первый воркер, остальные ждут
        if cached.exists():
            shutil.copyfile(cached, path)
        else:
            database.run_migrations(f"sqlite:///{path}")
            for outdated in folder.glob("*.db"):
                outdated.unlink()
            shutil.copyfile(path, folder / "new")
            os.replace(folder / "new", cached)  # целиком или никак, даже если прогон прервут
    return path


@pytest.fixture(scope="session")
def templates_folder(tmp_path_factory):
    """Папка прогона, общая для всех воркеров (у каждого своя — внутри неё)."""
    folder = tmp_path_factory.getbasetemp()
    if "PYTEST_XDIST_WORKER" in os.environ:
        folder = folder.parent
    folder = folder / "jinja"
    folder.mkdir(exist_ok=True)
    return str(folder)


@pytest.fixture()
def app(request, db_template, templates_folder):
    from app import create_app, database
    from tests import speedups

    with tempfile.TemporaryDirectory(prefix="coop-test-", ignore_cleanup_errors=True) as folder:
        db_path = os.path.join(folder, "coop.db")
        shutil.copyfile(db_template, db_path)
        settings = {"SQLALCHEMY_DATABASE_URI": f"sqlite:///{db_path}"}
        # Все папки данных — свои, иначе тест пишет в настоящий instance/
        # разработчика: ключи банка, ssh-ключ сайта, фото, кадры камер.
        for name in dir(Config):
            if name.endswith("_FOLDER") and getattr(Config, name):
                settings[name] = os.path.join(folder, name.lower())
        marker = request.node.get_closest_marker("app_config")
        if marker:
            settings.update(marker.kwargs)

        application = create_app(type("_Config", (TestConfig,), settings))
        engine, db_session = database.engine, database.db_session
        speedups.warm_up(application, engine, templates_folder)

        yield application

        db_session.remove()
        engine.dispose()
        # Тест без app должен работать без базы, а не с базой предыдущего теста.
        database.engine = database.db_session = None


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def plain_pages(monkeypatch):
    """Страницы документов — без неразрывной типографики (typography): тесты
    ищут в них текст с обычными пробелами, а «КоАП\u00a0РФ» и
    <span style="white-space: nowrap;">почта</span> — подробность вёрстки."""
    import re
    from werkzeug.test import TestResponse
    nowrap = re.compile(r'<span style="white-space: nowrap;">(.*?)</span>')
    original = TestResponse.get_data

    def get_data(self, as_text=False):
        data = original(self, as_text=as_text)
        if as_text:
            data = nowrap.sub(r"\1", data).replace("\u00a0", " ")
        return data
    monkeypatch.setattr(TestResponse, "get_data", get_data)


@pytest.fixture()
def db(app):
    """Даёт доступ к db_session внутри app_context — большинство тестов
    бизнес-логики работают с моделями напрямую, без похода через HTTP."""
    from app import database
    with app.app_context():
        yield database.db_session


def alembic_config(url):
    """Настройки для command.upgrade/downgrade в тестах самих миграций. Без
    db_url_override env.py взял бы адрес из Config — настоящую БД разработчика."""
    from alembic.config import Config as AlembicConfig
    config = AlembicConfig(str(ROOT / "alembic.ini"))
    config.attributes.update(db_url_override=url, configure_logger=False)
    return config


def make_person(db_session, full_name="Тестовый Человек", **kwargs):
    from app.models import Person
    person = Person(full_name=full_name, **kwargs)
    db_session.add(person)
    db_session.flush()
    return person


def make_garage(db_session, number="1", area_sqm="18.00", **kwargs):
    from app.models import Garage
    garage = Garage(number=number, area_sqm=area_sqm, **kwargs)
    db_session.add(garage)
    db_session.flush()
    return garage


def make_ownership(db_session, garage, person, share="1"):
    from app.models import GarageOwnership
    ownership = GarageOwnership(garage_id=garage.id, person_id=person.id, share=share)
    db_session.add(ownership)
    db_session.flush()
    return ownership


def make_user(db_session, username, password, role=None, person=None, is_admin=False):
    from werkzeug.security import generate_password_hash
    from app.models import RoleEnum, User
    user = User(
        username=username,
        password_hash=generate_password_hash(password),
        role=role or RoleEnum.MEMBER,
        person_id=person.id if person else None,
        is_admin=is_admin,
    )
    db_session.add(user)
    db_session.flush()
    return user


def login(client, username, password):
    return client.post("/auth/login", data={"username": username, "password": password})
