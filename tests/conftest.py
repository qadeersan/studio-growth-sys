import os

os.environ |= {"DEMO": "1", "DATABASE_URL": "postgresql://postgres@localhost:54329/studio_growth_test", "PUBLIC_URL": "https://app.test"}
os.environ["ANTHROPIC_API_KEY"] = ""  # tests never call Claude

import asyncio
from datetime import datetime, timedelta
from itertools import count

import pytest

from app import conversation, db, jobs, replies, studio as cli
from app.settings import get_studio

ids = count(1)


@pytest.fixture(scope="session", autouse=True)
def database():
    db.migrate()


class World:
    """One Studio, one person and a clock."""
    me = "+14165550199"

    def __init__(self, slug="example-pilates", live=True):
        cli.apply(f"studios/{slug}.yaml")
        number = "+18885550100" if slug == "example-pilates" else "+18885550200"
        with db.system_tx() as c:
            c.execute("update studio set live = %s, phone_number = %s, twilio_sid = %s where slug = %s", (live, number, f"AC{slug}", slug))
        self.studio = get_studio(slug=slug)

    def at(self, when: str):
        db.offset += datetime.fromisoformat(when).replace(tzinfo=self.studio.tz) - db.now()

    def later(self, **span):
        db.offset += timedelta(**span)
        self.tick()

    def tick(self):
        jobs.tick()
        self.work()

    def work(self):
        while True:  # a job can queue another
            with db.system_tx() as c:
                if not c.execute("select 1 from procrastinate_jobs where status = 'todo'").fetchone():
                    return
            asyncio.run(jobs.work(wait=False, listen_notify=False, install_signal_handlers=False))

    def call(self, number=None, sid=None):
        result = conversation.missed_call(self.studio, sid or f"CA{next(ids)}", number or self.me)
        self.work()
        return result

    def text(self, *bodies, **extra):
        for body in bodies:
            conversation.incoming_text(self.studio, f"SM{next(ids)}", self.me, body, **extra)
            self.work()

    def sql(self, query, *args):
        with db.studio_tx(self.studio.id) as c:
            return c.execute(query, args or None).fetchall()

    def sent(self, kind=None):
        """Bodies that reached the person, oldest first."""
        return [r["body"] for r in self.sql("select body from message where direction = 'out' and contact_id is not null and status = 'sent' "
                                            "and (%s::text is null or kind = %s) order by id", kind, kind)]

    def alerts(self):
        return [r["body"] for r in self.sql("select body from message where kind = 'alert' and status = 'sent' order by id")]

    def blocked(self):
        return [(r["kind"], r["reason"]) for r in self.sql("select kind, reason from message where status = 'blocked' order by id")]

    def open_handoffs(self):
        return self.sql("select * from handoff where closed_at is null")


@pytest.fixture
def clean():
    with db.system_tx() as c:
        c.execute("truncate studio, procrastinate_jobs restart identity cascade")
    db.offset, replies.claude_down = timedelta(), False


@pytest.fixture
def world(clean):
    w = World()
    w.at("2027-01-12 14:00")  # a Tuesday
    return w
