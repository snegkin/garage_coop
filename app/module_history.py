"""
История модулей автоматики: показания раз в минуту и события за неделю.

Живёт в отдельном файле SQLite, INSTANCE_DIR/module_history/history.db, а не
в основной БД: данные не важны, основную БД и её бэкапы они бы только
раздували. В бэкапы каталог не входит. Файл можно удалить в любой момент —
создастся заново. Сбой истории не мешает обмену с модулем.
"""
import contextlib
import datetime as dt
import json
import logging
import os
import sqlite3

from flask import current_app

KEEP = 7 * 24 * 3600        # с
SAMPLE_STEP = 60            # с
MAX_POINTS = 3000           # на график; длиннее период — точки усредняются
GAP = 180                   # с без показаний — разрыв линии
MAX_EVENTS = 1000

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS sample (module_id INTEGER, at INTEGER, data TEXT, PRIMARY KEY (module_id, at)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS event (id INTEGER PRIMARY KEY, module_id INTEGER, at INTEGER, code TEXT, arg TEXT);
CREATE INDEX IF NOT EXISTS event_at ON event (module_id, at);
CREATE TABLE IF NOT EXISTS phase (module_id INTEGER PRIMARY KEY, name TEXT);
"""


@contextlib.contextmanager
def _open():
    folder = current_app.config["MODULE_HISTORY_FOLDER"]
    os.makedirs(folder, exist_ok=True)
    db = sqlite3.connect(os.path.join(folder, "history.db"), timeout=2)
    try:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL")
        db.executescript(SCHEMA)
        with db:
            yield db
    finally:
        db.close()


def _start_over() -> None:
    """Файл испорчен — начать новый: терять в нём нечего."""
    path = os.path.join(current_app.config["MODULE_HISTORY_FOLDER"], "history.db")
    for name in (path, path + "-wal", path + "-shm"):
        with contextlib.suppress(OSError):
            os.remove(name)


def epoch(moment: dt.datetime) -> int:
    return int(moment.replace(tzinfo=dt.timezone.utc).timestamp())


def record(module_id: int, history, before: dict | None, state: dict, config: dict, now: dt.datetime,
           link: list[tuple] = ()) -> None:
    """Показания и события одного обмена; history — разбор вида модуля
    (app/boiler_history.py), link — готовые события связи: (когда, код, уточнение)."""
    at = epoch(now)
    events = [*((epoch(moment), code, arg) for moment, code, arg in link),
              *((at, code, arg) for code, arg in (history.changes(before, state) if before else ()))]
    try:
        with _open() as db:
            added = db.execute("INSERT OR IGNORE INTO sample VALUES (?, ?, ?)",
                               (module_id, at - at % SAMPLE_STEP, json.dumps(history.sample(state)))).rowcount
            if added:
                recent = [(moment, json.loads(data)) for moment, data in db.execute(
                    "SELECT at, data FROM sample WHERE module_id = ? AND at > ? ORDER BY at", (module_id, at - 3600))]
                row = db.execute("SELECT name FROM phase WHERE module_id = ?", (module_id,)).fetchone()
                step = history.next_phase(row[0] if row else None, recent, config)
                if step:
                    moment, name = step
                    db.execute("INSERT OR REPLACE INTO phase VALUES (?, ?)", (module_id, name))
                    events.append((moment, name, ""))
                for table in ("sample", "event"):
                    db.execute(f"DELETE FROM {table} WHERE module_id = ? AND at < ?", (module_id, at - KEEP))
            db.executemany("INSERT INTO event (module_id, at, code, arg) VALUES (?, ?, ?, ?)",
                           [(module_id, moment, code, str(arg)) for moment, code, arg in events])
    except (sqlite3.Error, OSError) as error:
        log.exception("История модуля %s не записана", module_id)
        if isinstance(error, sqlite3.DatabaseError) and not isinstance(error, sqlite3.OperationalError):
            _start_over()


def forget(module_id: int) -> None:
    try:
        with _open() as db:
            for table in ("sample", "event", "phase"):
                db.execute(f"DELETE FROM {table} WHERE module_id = ?", (module_id,))
    except (sqlite3.Error, OSError):
        log.exception("История модуля %s не удалена", module_id)


def read(module_id: int, since: int, until: int) -> tuple[list[tuple], list[tuple]]:
    """([(когда, показания)], [(когда, код, уточнение)]) — по времени."""
    try:
        with _open() as db:
            samples = [(at, json.loads(data)) for at, data in db.execute(
                "SELECT at, data FROM sample WHERE module_id = ? AND at BETWEEN ? AND ? ORDER BY at", (module_id, since, until))]
            events = db.execute("SELECT at, code, arg FROM event WHERE module_id = ? AND at BETWEEN ? AND ? ORDER BY at DESC, id DESC LIMIT ?",
                                (module_id, since, until, MAX_EVENTS)).fetchall()
    except (sqlite3.Error, OSError):
        log.exception("История модуля %s не прочитана", module_id)
        return [], []
    return samples, events[::-1]


def thin(samples: list[tuple], lines: list, seconds: int, gap: int = GAP) -> tuple[list[int], list[list]]:
    """Время точек и значения каждой линии; lines — функции «показания -> число».
    Соседние точки усредняются, где показаний не было дольше gap — None."""
    step = max(SAMPLE_STEP, -(-seconds // MAX_POINTS // SAMPLE_STEP) * SAMPLE_STEP)
    buckets = {}
    for at, data in samples:
        buckets.setdefault(at - at % step, []).append(data)
    times, values = [], [[] for _line in lines]
    for at, group in buckets.items():
        if times and at - times[-1] > max(gap, 2 * step):
            times.append(times[-1] + step)
            for line in values:
                line.append(None)
        times.append(at)
        for get, line in zip(lines, values):
            found = [v for v in map(get, group) if v is not None]
            line.append(round(sum(found) / len(found), 2) if found else None)
    return times, values


def is_empty(module_id: int) -> bool:
    try:
        with _open() as db:
            return db.execute("SELECT 1 FROM sample WHERE module_id = ? LIMIT 1", (module_id,)).fetchone() is None
    except (sqlite3.Error, OSError):
        return True
