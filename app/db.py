"""Database access and the clock. Run `python -m app.db` to create or update the tables."""
import atexit
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import cache
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from . import config

offset = timedelta()  # only the demo and the tests move the clock


def now() -> datetime:
    return datetime.now(timezone.utc) + offset


@cache
def pool() -> ConnectionPool:
    # Two web machines and a worker stay under the 20 connections of Fly's smallest Postgres.
    p = ConnectionPool(config.DATABASE_URL, min_size=1, max_size=5, kwargs={"row_factory": dict_row}, open=True)
    atexit.register(p.close)
    return p


@contextmanager
def system_tx():
    """Sees every Studio. Only for finding which Studio a request or job belongs to."""
    with pool().connection() as c:
        yield c


@contextmanager
def studio_tx(studio_id: int):
    """One transaction that can only see one Studio's rows."""
    with pool().connection() as c, c.transaction():
        c.execute("set local role studio_app")
        c.execute("select set_config('app.studio_id', %s, true)", (str(studio_id),))
        yield c


def migrate():
    from .jobs import queue
    with psycopg.connect(config.DATABASE_URL) as c:
        c.execute(Path(__file__).parent.parent.joinpath("schema.sql").read_text())
        if not c.execute("select to_regclass('procrastinate_jobs')").fetchone()[0]:
            c.execute(queue.schema_manager.get_schema())
        for (name,) in c.execute("select tablename from pg_tables where schemaname = current_schema() and tablename like 'procrastinate%'").fetchall():
            c.execute(f'grant select, insert, update, delete on "{name}" to studio_app')
        c.execute("grant usage on all sequences in schema public to studio_app")


if __name__ == "__main__":
    migrate()
    print("Database ready")
