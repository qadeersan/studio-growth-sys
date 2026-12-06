"""The send gate: the only code that sends a message. Every decision is saved, including the refusals.

submit() checks and saves inside the caller's transaction. deliver() runs the same checks again just before
sending, because people reply, book or text STOP while a message waits.
"""
import logging
from datetime import datetime, time, timedelta

from . import config, consent, db, providers
from .settings import GAP, Studio, get_studio

log = logging.getLogger(__name__)

# kind -> (consent needed, whether it waits for daytime)
KINDS = {
    "first_text": ("reply", False),   # answers a missed call
    "lead": ("reply", False),         # answers a Lead form
    "reply": ("reply", False),        # automatic answer
    "staff": ("reply", False),        # typed by Studio staff
    "ask": ("ask", True),             # asks once for permission to text offers
    "follow_up": ("follow_up", True),
    "offer": ("marketing", True),
    "alert": (None, True),            # to Studio staff
    "report": (None, False),          # to the owner, by email
    "operator": (None, False),        # to us, by email
}
NO_CONSENT = {"reply": "they have not contacted us recently", "ask": "they have not texted us recently",
              "follow_up": "they have not agreed to follow-ups", "marketing": "they have not agreed to offers"}
# kind -> a query that returns the reason it is no longer wanted, if there is one
UNWANTED = {
    "ask": "select 'their question is still waiting for a person' why from handoff where contact_id = %(contact_id)s and closed_at is null",
    "follow_up": """
        select 'already called or booked' why from lead_card where id = %(lead_card_id)s and (called_at is not null or booked_at is not null)
        union all select 'already booked' from activity a join lead_card k on k.id = %(lead_card_id)s
          where a.contact_id = %(contact_id)s and a.type in ('purchase', 'booking') and a.at >= k.created_at - interval '1 day'
        union all select 'a person at the Studio has this' from handoff h join lead_card k on k.id = %(lead_card_id)s
          where h.contact_id = %(contact_id)s and (h.closed_at is null or h.closed_at > k.created_at)
        union all select 'they replied' from message where contact_id = %(contact_id)s and direction = 'in'
          and created_at > (select min(created_at) from message where lead_card_id = %(lead_card_id)s and kind = 'follow_up')""",
    "offer": """
        select 'campaign paused' why from campaign where id = %(campaign_id)s and paused_reason is not null
        union all select 'already back' from activity a join campaign k on k.id = %(campaign_id)s
          where a.contact_id = %(contact_id)s and a.at > k.created_at and a.type in ('purchase', 'booking', 'missed_call', 'inquiry')
        union all select 'they replied' from message m join campaign k on k.id = %(campaign_id)s
          where m.contact_id = %(contact_id)s and m.direction = 'in' and m.created_at > k.created_at""",
}
PLAIN = str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"', "–": "-", "—": "-", "…": "...", " ": " "})  # one such character more than halves a text's length


def daytime(studio: Studio, kind: str) -> datetime:
    """Now, or when the next allowed hours start."""
    t = studio.local()
    for day in range(2):
        date = t.date() + timedelta(days=day)
        start, end = studio.cfg.alert_hours if kind == "alert" else (time(10), time(18)) if date.weekday() >= 5 else (time(9), time(21))
        if t < datetime.combine(date, end, studio.tz):
            break
    return max(t, datetime.combine(date, start, studio.tz))


def refusal(c, studio: Studio, m: dict) -> tuple[str | None, int | None]:
    """(why it may not be sent, the consent event that allows it)."""
    need, _ = KINDS[m["kind"]]
    event = None
    if need:
        if consent.opted_out(c, m["contact_id"], m["channel"]):
            return "they opted out", None
        event = consent.basis(c, m["contact_id"], m["channel"], need)
        if not event:
            return NO_CONSENT[need], None
    if m["kind"] == "follow_up" and consent.opted_out(c, m["contact_id"], "sms") == "withdrawal":
        return "they opted out", None  # STOP ends the emails about the same inquiry too
    if m["kind"] in UNWANTED and (unwanted := c.execute(UNWANTED[m["kind"]], m).fetchone()):
        return unwanted["why"], None
    if m["kind"] != "operator" and GAP.search(m["body"]):  # the Sunday review quotes whatever people wrote
        return "the draft still has a gap to fill", None
    if not studio.live and not studio.is_staff(m["address"]) and m["kind"] != "operator":
        return "the Studio is not live yet", None
    return None, event and event["id"]


def submit(c, studio: Studio, kind: str, body: str, key: str, contact: dict | None = None, to: str | None = None,
           channel: str = "sms", subject: str | None = None, health: bool = False, **about: int) -> dict:
    """Returns {"status": queued, blocked or duplicate, "reason": ...}. The same key never sends twice.
    `about` says what the message is for: reply_to, handoff_id, lead_card_id or campaign_id."""
    from .jobs import deliver_job, enqueue
    address = to or (contact["phone"] if channel == "sms" else contact["email"])
    m = {"kind": kind, "body": body.translate(PLAIN) if channel == "sms" else body, "channel": channel,
         "address": address, "contact_id": contact and contact["id"],
         **dict.fromkeys(("reply_to", "handoff_id", "lead_card_id", "campaign_id")), **about}
    reason, event_id = refusal(c, studio, m) if address else ("no address", None)
    if not reason and kind in ("first_text", "lead") and c.execute(
            "select count(*) n from message where kind in ('first_text', 'lead') and status <> 'blocked' and created_at > %s",
            (db.now() - timedelta(hours=1),)).fetchone()["n"] >= studio.cfg.hourly_cap:
        reason = "hourly cap"
        tell_operator(c, studio, "Hourly cap reached", "New people are not being texted. A bot may be calling or filling in the form.",
                      f"cap:{db.now():%Y%m%d%H}")
    send_after = daytime(studio, kind) if KINDS[kind][1] else db.now()
    row = c.execute("""
        insert into message (studio_id, contact_id, direction, channel, kind, address, subject, body, status, reason,
                             dedupe_key, consent_event_id, health, send_after, created_at, reply_to, handoff_id, lead_card_id, campaign_id)
        values (%s, %s, 'out', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        on conflict (studio_id, dedupe_key) do nothing returning id""",
        (studio.id, m["contact_id"], channel, kind, address or "", subject, m["body"], "blocked" if reason else "queued", reason,
         None if reason else key, event_id, health, send_after, db.now(),
         m["reply_to"], m["handoff_id"], m["lead_card_id"], m["campaign_id"])).fetchone()
    if not row:
        return {"status": "duplicate", "reason": "already sent"}
    if reason:
        return {"status": "blocked", "reason": reason}
    if send_after <= db.now():  # otherwise the minute tick picks it up when it is due
        enqueue(c, deliver_job, f"to:{address}", studio_id=studio.id, message_id=row["id"])
    return {"status": "queued", "reason": None}


def alert_staff(c, studio: Studio, body: str, key: str):
    for phone in studio.cfg.alert_phones:
        submit(c, studio, "alert", f"{studio.cfg.name}: {body}", f"{key}:{phone}", to=phone)


def tell_operator(c, studio: Studio, subject: str, body: str, key: str):
    submit(c, studio, "operator", body, f"operator:{key}", to=config.OPERATOR_EMAIL, channel="email",
           subject=f"[{studio.cfg.name}] {subject}")


def deliver(studio_id: int, message_id: int):
    studio = get_studio(id=studio_id)
    with db.studio_tx(studio_id) as c:
        m = c.execute("select m.*, t.token from message m left join contact t on t.id = m.contact_id "
                      "where m.id = %s and m.status = 'queued' and m.send_after <= %s for update of m skip locked",
                      (message_id, db.now())).fetchone()
        if not m:
            return
        reason, _ = refusal(c, studio, m)
        if reason:
            c.execute("update message set status = 'blocked', reason = %s where id = %s", (reason, message_id))
            return
        if KINDS[m["kind"]][1] and (opens := daytime(studio, m["kind"])) > db.now():  # an outage carried it into the night
            c.execute("update message set send_after = %s where id = %s", (opens, message_id))
            return
        # Saved before the call: a crash from here on leaves 'sending', which is reported and never resent.
        c.execute("update message set status = 'sending', sent_at = %s where id = %s", (db.now(), message_id))
    try:
        if m["channel"] == "sms":
            provider_id = providers.send_text(studio, m["address"], m["body"])
        else:
            unsubscribe = f"{config.PUBLIC_URL}/u/{m['token']}" if m["token"] else None
            provider_id = providers.send_email(studio, m["address"], m["subject"], m["body"] + email_footer(studio, unsubscribe), unsubscribe)
    except providers.TryLater:
        with db.studio_tx(studio_id) as c:
            c.execute("update message set status = 'queued', sent_at = null, send_after = %s where id = %s",
                      (db.now() + timedelta(minutes=1), message_id))
    except providers.Rejected as e:
        with db.studio_tx(studio_id) as c:
            failed(c, studio, m, str(e), e.code)
    except Exception:
        log.exception("message %s: result unknown", message_id)
        with db.studio_tx(studio_id) as c:
            unknown(c, studio, m)
    else:
        with db.studio_tx(studio_id) as c:
            c.execute("update message set status = 'sent', provider_id = %s where id = %s", (provider_id, message_id))


def failed(c, studio: Studio, m: dict, reason: str, code: int = 0):
    """It did not arrive. Someone has to know, or the Lead is lost."""
    if not c.execute("update message set status = 'failed', reason = %s where id = %s and status <> 'failed' returning id",
                     (reason, m["id"])).fetchone():
        return
    contact = m["contact_id"] and c.execute("select * from contact where id = %s", (m["contact_id"],)).fetchone()
    if contact and m["channel"] == "sms":
        if code == 21610:  # Twilio knows about a STOP that never reached us
            consent.record(c, contact, "sms", "withdrawal", "all", "Twilio 21610")
        if code in (30005, 30006, 21614):  # unknown number or landline
            consent.record(c, contact, "sms", "number_invalid", "all", f"Twilio {code}")
        if m["kind"] not in ("ask", "offer", "follow_up"):
            alert_staff(c, studio, f"our text to {who(contact)} did not arrive. Please phone them.",
                        f"undelivered:{contact['id']}:{studio.local():%Y%m%d}")
    if m["kind"] == "operator":
        log.error("could not email the operator: %s", reason)
    else:
        tell_operator(c, studio, "Message failed", f"Message {m['id']} ({m['kind']}) failed: {reason}", f"failed:{m['id']}")


def unknown(c, studio: Studio, m: dict):
    c.execute("update message set status = 'unknown', reason = 'no answer from the provider' where id = %s", (m["id"],))
    if m["kind"] != "operator":
        tell_operator(c, studio, "Check one message",
                      f"Message {m['id']} ({m['kind']}) may or may not have been sent. It will not be resent.", f"unknown:{m['id']}")


def who(contact: dict) -> str:
    return " ".join(filter(None, [contact["first_name"], contact["phone"] or contact["email"]]))


def email_footer(studio: Studio, unsubscribe: str | None) -> str:
    footer = (f"\n\n--\n{studio.cfg.name}, {studio.cfg.mailing_address}\n"
              f"Sent by {config.OPERATOR_NAME} for {studio.cfg.name}: {config.PUBLIC_URL}/i/{studio.cfg.slug}")
    return footer + (f"\nUnsubscribe: {unsubscribe}" if unsubscribe else "")
