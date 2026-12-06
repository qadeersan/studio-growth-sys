"""A Hand-off: a conversation that is waiting for a person. Lock the contact before the Hand-off, always."""
from datetime import timedelta

from . import db, gate
from .contacts import staff_link
from .settings import Studio

REMOVED = "(health details removed)"


def open(c, studio: Studio, contact: dict, reason: str, holding: bool = False):
    """Passes the conversation to a person. The alert never quotes the message, so health details stay behind the PIN."""
    at = gate.daytime(studio, "alert")
    new = c.execute("insert into handoff (studio_id, contact_id, reason, opened_at, alert_at) values (%s, %s, %s, %s, %s) on conflict do nothing returning id",
                    (studio.id, contact["id"], reason, db.now(), at)).fetchone()
    handoff = new or c.execute("select id from handoff where contact_id = %s and closed_at is null", (contact["id"],)).fetchone()
    if new and holding:
        when = "in the morning" if at > db.now() else "soon"
        gate.submit(c, studio, "reply", f"Thanks for your message. Someone from {studio.cfg.name} will get back to you {when}.", f"holding:{handoff['id']}", contact)
    # One alert per Hand-off per hour, so five quick texts overnight are one buzz at 9am.
    key = f"handoff:{handoff['id']}:{at:%Y%m%d%H}"
    if not c.execute("select 1 from message where dedupe_key like %s", (key + ":%",)).fetchone():
        gate.alert_staff(c, studio, f"{gate.who(contact)} needs you ({reason}). {staff_link(c, studio, 'handoff', handoff['id'])}", key)


def view(c, handoff_id: int) -> dict:
    """What the staff page shows. `seen` goes back to answer(), so nothing is closed or removed unread."""
    handoff = c.execute("select * from handoff where id = %s", (handoff_id,)).fetchone()
    contact = c.execute("select * from contact where id = %s", (handoff["contact_id"],)).fetchone()
    thread = c.execute("select * from (select * from message where contact_id = %s and status <> 'blocked' order by id desc limit 20) m order by id", (contact["id"],)).fetchall()
    return {"handoff": handoff, "contact": contact, "thread": thread, "seen": max((m["id"] for m in thread), default=0),
            "paused": contact["paused_until"] and contact["paused_until"] > db.now()}


def answer(studio: Studio, handoff_id: int, text: str | None, seen: int) -> str | None:
    """Sends the staff reply, or with no text marks it dealt with by phone. Returns what to fix, or None."""
    with db.studio_tx(studio.id) as c:
        contact = c.execute("select * from contact where id = (select contact_id from handoff where id = %s) for no key update", (handoff_id,)).fetchone()
        if not c.execute("select 1 from handoff where id = %s and closed_at is null for update", (handoff_id,)).fetchone():
            return "Someone already answered this."
        if c.execute("select 1 from message where contact_id = %s and direction = 'in' and id > %s", (contact["id"], seen)).fetchone():
            return "They sent another message while you were typing. Read it, then send."
        if text is not None:
            if not 1 <= len(text.strip()) <= 600:
                return "Please write between 1 and 600 characters."
            # Once health has come up, every later staff answer may mention it.
            private = c.execute("select 1 from message where contact_id = %s and direction = 'in' and health is distinct from false", (contact["id"],)).fetchone()
            result = gate.submit(c, studio, "staff", text.strip(), f"staff:{handoff_id}", contact, health=bool(private), handoff_id=handoff_id)
            if result["status"] == "blocked":
                return f"Not sent: {result['reason']}." + ("" if "gap" in result["reason"] else " Please phone them instead.")
        c.execute("update handoff set closed_at = %s where id = %s", (db.now(), handoff_id))
        c.execute("update contact set paused_until = %s where id = %s", (studio.next_morning(), contact["id"]))
        # A text still waiting to be sorted keeps its words: it may say "stop texting me".
        c.execute("update message set body = %s where contact_id = %s and direction = 'in' and health is distinct from false and processed_at is not null and id <= %s",
                  (REMOVED, contact["id"], seen))


def resume(studio: Studio, handoff_id: int):
    with db.studio_tx(studio.id) as c:
        c.execute("update contact set paused_until = null where id = (select contact_id from handoff where id = %s)", (handoff_id,))


def sweep(c, studio: Studio):
    now = db.now()
    for h in c.execute("select h.id hid, t.* from handoff h join contact t on t.id = h.contact_id where closed_at is null and reminded_at is null and alert_at < %s",
                       (now - timedelta(hours=1),)).fetchall():
        if gate.daytime(studio, "alert") <= db.now():
            gate.alert_staff(c, studio, f"{gate.who(h)} is still waiting. {staff_link(c, studio, 'handoff', h['hid'])}", f"waiting:{h['hid']}")
            c.execute("update handoff set reminded_at = %s where id = %s", (now, h["hid"]))
    c.execute("update message set body = %s where created_at < %s and health is distinct from false and body <> %s", (REMOVED, now - timedelta(days=7), REMOVED))
