"""
Ускорение тестов. Каждый тест получает своё приложение (тесты правят
app.config и добавляют маршруты, одно на всех не годится), и без этого файла
бо́льшая часть прогона уходила на работу с одинаковым результатом: стойкие
хеши паролей, разбор одних и тех же ~560 маршрутов, компиляция одних и тех же
шаблонов и запросов. Поведение приложения не меняется — только не считается
заново то, что уже посчитано в этом же процессе.
"""
from jinja2 import FileSystemBytecodeCache
from werkzeug.routing import Rule
from werkzeug.security import generate_password_hash


def install():
    """Один раз на процесс, до первого create_app()."""
    _cheap_password_hashes()
    _share_routes()


def warm_up(app, engine, templates_folder):
    """Новому приложению — то, что накопили предыдущие. Скомпилированные
    шаблоны (все 223 — ~7 с) лежат в файлах, общих для воркеров одного прогона."""
    app.jinja_env.bytecode_cache = FileSystemBytecodeCache(templates_folder)
    _share_sql(engine)


def _cheap_password_hashes():
    """Настоящий scrypt — ~0,17 с на создание пользователя и столько же на
    вход, а стойкость пароля тестам не нужна. Меняем умолчания самой функции
    (method, salt_length): модули приложения уже забрали её по имени."""
    generate_password_hash.__defaults__ = ("pbkdf2:sha256:1", 16)


def _share_routes():
    """Werkzeug разбирает каждый маршрут и компилирует для него две функции
    сборки адреса — ~0,5 с на create_app(). Результат зависит только от того,
    что в ключе: берём его у такого же маршрута прошлого приложения."""
    compile_rule = Rule.compile
    compiled = {}

    def compile_once(rule):
        key = (rule.rule, rule.subdomain, rule.host, rule.map.host_matching, rule.merge_slashes,
               tuple((rule.defaults or {}).items()))
        same = compiled.get(key)
        if same is None:
            compile_rule(rule)
            compiled[key] = rule
            return
        rule._parts, rule._trace, rule._converters = same._parts, same._trace, same._converters
        rule.arguments |= same.arguments
        rule._build = same._build.__func__.__get__(rule)
        rule._build_unknown = same._build_unknown.__func__.__get__(rule)

    Rule.compile = compile_once


_sql = {}
_dialects = []


def _share_sql(engine):
    """Собранные в текст запросы SQLAlchemy хранит в engine, с его dialect в
    ключе, а engine у каждого теста новый. Общие кэш и dialect — как у сайта,
    где engine один на весь процесс."""
    if not _dialects:
        engine.connect().close()  # dialect узнаёт версию SQLite при первом подключении
        _dialects.append(engine.dialect)
    engine.dialect = _dialects[0]
    engine.update_execution_options(compiled_cache=_sql)
