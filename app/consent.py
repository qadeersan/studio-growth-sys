"""What may be sent, worked out from the append-only consent events. Missing proof means no send.

Canada outside Quebec. Implied consent: 24 months from a purchase or membership end, 6 from an inquiry.
Twilio is stricter than the law: promotional texts need written consent, so implied consent only opens email.
"""
from datetime import datetime

from . import db

FOREVER = 1200
IMPLIED = {"express_written": FOREVER, "express_oral": FOREVER, "purchase": 24, "relationship_ended": 24, "inquiry": 6}
WINDOWS = {  # (channel, need) -> kind of proof and how many months it lasts
    ("sms", "reply"): {"express_written": FOREVER, "inbound_message": 1, "inbound_call": 1},
    ("sms", "ask"): {"inbound_message": 1},
    ("sms", "follow_up"): {"express_written": FOREVER},
    ("sms", "marketing"): {"express_written": FOREVER},
    ("email", "reply"): IMPLIED,
    ("email", "follow_up"): IMPLIED,
    ("email", "marketing"): IMPLIED,
}


def record(c, contact: dict, channel: str, kind: str, purpose: str, source: str, at: datetime | None = None, wording: str | None = None):
    c.execute("""insert into consent_event (studio_id, contact_id, channel, address, kind, purpose, occurred_at, recorded_at, source, wording)
                 values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) on conflict do nothing""",
              (contact["studio_id"], contact["id"], channel, contact["phone" if channel == "sms" else "email"],
               kind, purpose, at or db.now(), db.now(), source, wording))


def opted_out(c, contact_id: int, channel: str) -> str | None:
    """STOP, a complaint or a dead number. Only the person texting START undoes it; a form or an import cannot."""
    last = c.execute("""select kind from consent_event where contact_id = %s and channel = %s
                        and (kind in ('complaint', 'number_invalid', 'resubscribe') or (kind = 'withdrawal' and purpose = 'all'))
                        order by id desc limit 1""", (contact_id, channel)).fetchone()
    return last["kind"] if last and last["kind"] != "resubscribe" else None


def basis(c, contact_id: int, channel: str, need: str) -> dict | None:
    """The newest event that allows this message, or None. An opt-out beats every event."""
    if opted_out(c, contact_id, channel):
        return None
    windows = WINDOWS[channel, need]
    return c.execute("""
        select e.id, e.kind from consent_event e
        where e.contact_id = %(contact)s and e.channel = %(channel)s and e.kind = any(%(kinds)s::text[])
          and e.occurred_at <= %(now)s
          and e.occurred_at > %(now)s - make_interval(months => (%(months)s::int[])[array_position(%(kinds)s::text[], e.kind)])
          and (%(need)s <> 'marketing' or e.kind <> 'express_written' or e.purpose = 'marketing')
          and (%(need)s = 'reply' or not exists (  -- unsubscribed from marketing in the Studio's own software
            select 1 from consent_event w where w.contact_id = e.contact_id and w.channel = e.channel
            and w.kind = 'withdrawal' and (e.kind not in ('express_written', 'inbound_message') or w.occurred_at >= e.occurred_at)))
        order by e.kind = 'express_written' desc, e.occurred_at desc limit 1""",
        {"contact": contact_id, "channel": channel, "need": need, "now": db.now(),
         "kinds": list(windows), "months": list(windows.values())}).fetchone()
