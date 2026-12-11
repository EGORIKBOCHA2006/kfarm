import atexit
import os
from contextlib import contextmanager
from pathlib import Path
from threading import Lock

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool


_pool_lock = Lock()
_pool = None


def connection_pool():
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = ConnectionPool(
                os.environ["DATABASE_URL"], min_size=1, max_size=24, timeout=5,
                kwargs={"row_factory": dict_row, "connect_timeout": 5,
                        "options": "-c timezone=UTC -c statement_timeout=15000"},
                open=False,
            )
            _pool.open()
            atexit.register(_pool.close)
        return _pool


@contextmanager
def connect():
    with connection_pool().connection() as db:
        yield db


def migrate():
    with connect() as db:
        db.execute("SELECT pg_advisory_xact_lock(790379)")
        db.execute("CREATE TABLE IF NOT EXISTS schema_migrations (name text PRIMARY KEY)")
        for path in sorted((Path(__file__).parent.parent / "migrations").glob("*.sql")):
            if not db.execute("SELECT 1 FROM schema_migrations WHERE name=%s", [path.name]).fetchone():
                db.execute(path.read_text())
                db.execute("INSERT INTO schema_migrations VALUES (%s)", [path.name])


def lock_scheduler(db):
    db.execute("SELECT pg_advisory_xact_lock(790380)")


def event(db, operation, result, job=None, worker=None, block=None, external_id=None, code=None,
          message=None, component="coordinator"):
    db.execute("""
        INSERT INTO events(level,component,job_id,worker_id,block_id,external_id,operation,result,code,message)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
    """, ["warning" if code else "info", component, job, worker, block, external_id, operation,
          result, code, message or result])


def audit(db, user, operation, result="ok", job=None, worker=None):
    db.execute("INSERT INTO audit_log(user_id,job_id,worker_id,operation,result) VALUES (%s,%s,%s,%s,%s)",
               [user, job, worker, operation, result])


def update_fields(db, table, identity, changes):
    from psycopg import sql

    if changes:
        assignments = sql.SQL(",").join(sql.SQL("{}=%s").format(sql.Identifier(key)) for key in changes)
        db.execute(sql.SQL("UPDATE {} SET {} WHERE id=%s").format(sql.Identifier(table), assignments),
                   [*changes.values(), identity])
