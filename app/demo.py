"""A live demo of the real system. Only Twilio and Amazon are faked, and Claude too if there is no key.

It empties its database on start, so it only runs on one whose name ends in "_demo".
"""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, time, timedelta
from pathlib import Path
from uuid import uuid4

from fastapi import APIRouter, Body, Request
from fastapi.responses import RedirectResponse

from . import config, conversation, db, gate, handoff, jobs, leads, replies
from .settings import e164, get_studio

router = APIRouter()
PIN = "246810"


@asynccontextmanager
async def running():
    if not config.DATABASE_URL.split("?")[0].endswith("_demo"):
        raise RuntimeError('DEMO=1 needs a database whose name ends in "_demo". Use `make demo`.')
    await asyncio.to_thread(prepare)
    worker = asyncio.create_task(jobs.work(install_signal_handlers=False))
    yield
    worker.cancel()


def prepare():
    from . import studio as cli
    db.migrate()
    with db.system_tx() as c:
        c.execute("truncate studio, procrastinate_jobs restart identity cascade")
    for path in sorted(Path("studios").glob("[!_]*.yaml")):
        slug = cli.apply(str(path)).cfg.slug
        with db.system_tx() as c:
            c.execute("update studio set live = true, pin_hash = %s where slug = %s", (cli.hash_pin(PIN, "demo"), slug))
    move_to(get_studio(id=1), time(18, 5), weekday=True)


def move_to(studio, at: time, weekday: bool = False):
    """Only forwards, like real time."""
    target = datetime.combine(studio.local().date(), at, studio.tz)
    while target <= db.now() or weekday and target.weekday() > 3:
        target += timedelta(days=1)
    db.offset += target - db.now()


@router.get("/")
def home():
    return RedirectResponse("/demo")


@router.get("/demo")
def demo(request: Request):
    from .web import page
    with db.system_tx() as c:
        studios = c.execute("select slug, settings->>'name' as name from studio order by id").fetchall()
    return page(request, "demo", studios=studios, pin=PIN)


@router.post("/demo/do")
def do(action: str = Body(), slug: str = Body(), phone: str = Body(), text: str = Body("")):
    studio = get_studio(slug=slug)
    if action == "call":
        conversation.missed_call(studio, f"CA{uuid4().hex}", phone)
    elif action == "text":
        conversation.incoming_text(studio, f"SM{uuid4().hex}", phone, text)
    elif action == "twice":
        sid = f"SM{uuid4().hex}"
        for _ in range(2):
            conversation.incoming_text(studio, sid, phone, text)
    elif action == "lead":
        leads.start(studio, "Maya", phone, "", True, "lead form")
    elif action == "offer":
        with db.studio_tx(studio.id) as c:
            contact = conversation.find_contact(c, studio, e164(phone))
            gate.submit(c, studio, "offer", f"{studio.cfg.name}: new morning classes this month. Reply STOP to unsubscribe.", f"demo-offer:{uuid4().hex}", contact)
    elif action == "staff":
        with db.studio_tx(studio.id) as c:
            h = c.execute("select h.id from handoff h join contact t on t.id = h.contact_id where t.phone = %s and closed_at is null", (phone,)).fetchone()
            seen = h and handoff.view(c, h["id"])["seen"]
        return {"error": handoff.answer(studio, h["id"], text, seen) if h else "Nothing is waiting for you."}
    elif action == "claude":
        replies.claude_down = not replies.claude_down
    elif action in ("night", "morning", "wait"):
        if action == "wait":
            db.offset += timedelta(minutes=11)
        else:
            move_to(studio, time(23, 40) if action == "night" else time(10, 1))
        jobs.tick()
    return {"error": None}


@router.get("/demo/state")
def state(slug: str, phone: str):
    studio = get_studio(slug=slug)
    with db.studio_tx(studio.id) as c:
        contact = c.execute("select * from contact where phone = %s", (phone,)).fetchone() or {"id": 0, "paused_until": None}
        mine = c.execute("select id, direction, kind, body, status from message where contact_id = %s and status not in ('queued', 'blocked') order by id", (contact["id"],)).fetchall()
        # Staff alerts name the person by phone, so each demo visitor sees their own.
        alerts = c.execute("select id, body from message where kind = 'alert' and address = %s and status in ('sent', 'delivered') and body like %s order by id desc limit 3",
                           (studio.cfg.alert_phones[0], f"%{phone}%")).fetchall()
        gate_log = c.execute("""select m.id, m.kind, m.status, m.reason, m.send_after > m.created_at held, m.send_after, e.kind basis,
                                       round(extract(epoch from m.sent_at - m.created_at)::numeric, 2)::float took
                                from message m left join consent_event e on e.id = m.consent_event_id
                                where direction = 'out' and (m.contact_id = %s or (m.kind = 'alert' and m.address = %s and m.body like %s)) order by m.id desc limit 12""",
                             (contact["id"], studio.cfg.alert_phones[0], f"%{phone}%")).fetchall()
        ledger = c.execute("select id, kind, purpose, occurred_at from consent_event where contact_id = %s order by id desc limit 6", (contact["id"],)).fetchall()
        waiting = c.execute("select reason from handoff where contact_id = %s and closed_at is null", (contact["id"],)).fetchone()
        card = c.execute("select answers, health_flag from lead_card where contact_id = %s order by id desc limit 1", (contact["id"],)).fetchone()
    for row in gate_log:
        row["until"] = f"{leads.clock(studio.local(row.pop('send_after')))}"
    for row in ledger:
        row["at"] = f"{leads.clock(studio.local(row.pop('occurred_at')))}"
    opens = gate.daytime(studio, "alert")
    return {"quiet": leads.clock(opens) if opens > db.now() else None, "now": f"{studio.local():%A} {leads.clock(studio.local())}", "thread": mine, "alerts": alerts[::-1], "gate": gate_log, "ledger": ledger,
            "handoff": waiting and waiting["reason"], "card": card, "paused": bool(contact["paused_until"] and contact["paused_until"] > db.now()),
            "claude": "down" if replies.claude_down else config.SORTING_MODEL if config.ANTHROPIC_API_KEY else "keyword stand-in (no API key)",
            "topics": list(studio.cfg.safe_topics)}
