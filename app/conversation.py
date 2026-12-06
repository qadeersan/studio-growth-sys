"""Missed calls and incoming texts. The rules the operator agreed after the clickable prototype."""
import re
from datetime import timedelta

from . import config, consent, db, gate, handoff, leads, replies
from .contacts import booking_link, find_contact
from .settings import Studio, e164, get_studio

STOP = {"STOP", "STOPALL", "UNSUBSCRIBE", "CANCEL", "END", "QUIT", "REVOKE", "OPTOUT"}
START = {"START", "UNSTOP"}
REACTION = re.compile(r"(Liked|Loved|Disliked|Laughed at|Emphasized|Questioned|Reacted .{1,12} to) [“\"]")  # an iPhone reaction quoting our own text
MAX_AUTO_REPLIES = 12  # an hour, so two auto-responders cannot talk all night
PICTURE = "(sent a picture or file)"


def missed_call(studio: Studio, call_sid: str, caller: str) -> bool:
    """Returns whether to tell the caller a text is coming."""
    number = e164(caller)
    with db.studio_tx(studio.id) as c:
        lost_caller_id = number and (number in (studio.cfg.public_phone, studio.phone_number) or (studio.live and studio.is_staff(number)))
        contact = find_contact(c, studio, number) if number and not lost_caller_id else None
        if not c.execute("""insert into activity (studio_id, contact_id, type, at, external_id, source, recorded_at)
                            values (%s, %s, 'missed_call', %s, %s, 'twilio', %s) on conflict do nothing returning id""",
                         (studio.id, contact and contact["id"], db.now(), call_sid, db.now())).fetchone():
            return bool(contact) and not consent.opted_out(c, contact["id"], "sms")  # Twilio sent the same call twice
        if lost_caller_id:
            gate.tell_operator(c, studio, "Check call forwarding", "A forwarded call arrived showing one of the Studio's own numbers. "
                               "Unless staff were testing, the phone company is hiding the caller, and text-back cannot work.", f"forwarding:{studio.local():%Y%m%d}")
        if not contact or not studio.cfg.offerings.missed_call:
            return False
        consent.record(c, contact, "sms", "inbound_call", "service", "missed call")
        if consent.opted_out(c, contact["id"], "sms"):
            gate.alert_staff(c, studio, f"missed call from {contact['phone']}. We can't text them. Please phone them back.", f"stopped-call:{call_sid}")
            return False
        today = f"{studio.local():%Y%m%d}"
        result = gate.submit(c, studio, "first_text", f"Hi, it's {studio.cfg.name}. Sorry we missed your call. How can we help? "
                             f"Details: {config.PUBLIC_URL}/i/{studio.cfg.slug}. Reply STOP to unsubscribe.", f"missed:{contact['id']}:{today}", contact)
        if result["status"] == "duplicate":
            handoff.open(c, studio, contact, "called again, please call back")
        return result["status"] == "queued"


def incoming_text(studio: Studio, sid: str, sender: str, body: str, opt_out_type: str = "", media: int = 0):
    """Saves the text and records STOP at once. The worker does the rest."""
    from .jobs import enqueue, handle_text_job
    number, word = e164(sender), re.sub(r"[^A-Z]", "", body.upper())
    if not number:
        return
    with db.studio_tx(studio.id) as c:
        if studio.live and studio.is_staff(number):
            if word in STOP:
                gate.tell_operator(c, studio, "A staff phone texted STOP", f"{number} no longer gets alerts. Ask them to text START.", f"staff-stop:{sid}")
            else:
                gate.alert_staff(c, studio, "we do not read replies to this number. Open the link in the alert to answer.", f"staff-text:{studio.local():%Y%m%d}")
            return
        contact = find_contact(c, studio, number)
        out = consent.opted_out(c, contact["id"], "sms")
        stop = opt_out_type == "STOP" or word in STOP
        start = opt_out_type == "START" and out or word in START or word == "YES" and out
        done = stop or start or opt_out_type == "HELP" or word in ("HELP", "INFO") or bool(REACTION.match(body))
        m = c.execute("""insert into message (studio_id, contact_id, direction, channel, kind, address, body, status, provider_id, health, processed_at, created_at)
                         values (%s, %s, 'in', 'sms', 'text', %s, %s, 'received', %s, %s, %s, %s) on conflict (provider_id) do nothing returning id""",
                      (studio.id, contact["id"], number, body if not media else f"{body} {PICTURE}".strip(), sid,
                       False if done else None, db.now() if done else None, db.now())).fetchone()
        if not m:
            return  # Twilio sent the same text twice
        if stop:
            withdraw(c, studio, contact, body)
            if word in ("CANCEL", "END", "QUIT"):
                gate.alert_staff(c, studio, f"{gate.who(contact)} texted {word}, which stops all texts. If they meant a class, please phone them.", f"meant:{sid}")
            return
        if start or out == "number_invalid":  # a number that texts us is not a landline
            consent.record(c, contact, "sms", "resubscribe", "service", "their text", wording=body[:40])
        consent.record(c, contact, "sms", "inbound_message", "service", "their text")
        if not done:
            enqueue(c, handle_text_job, f"from:{contact['id']}", studio_id=studio.id, message_id=m["id"])


def withdraw(c, studio: Studio, contact: dict, wording: str):
    consent.record(c, contact, "sms", "withdrawal", "all", "their text", wording=wording[:40])
    c.execute("update message set status = 'blocked', reason = 'they opted out' where contact_id = %s and channel = 'sms' and status = 'queued'", (contact["id"],))


def handle_text(studio_id: int, message_id: int):
    """Decides what one incoming text gets: an approved answer, the next Lead question, or a person."""
    studio = get_studio(id=studio_id)
    with db.studio_tx(studio_id) as c:
        m = c.execute("select * from message where id = %s and processed_at is null", (message_id,)).fetchone()
        if not m:
            return
        card = leads.active(c, m["contact_id"])
        last_out = c.execute("select kind, body from message where contact_id = %s and direction = 'out' and channel = 'sms' and status in ('sent', 'delivered') and sent_at <= %s order by sent_at desc limit 1",
                             (m["contact_id"], m["created_at"])).fetchone()  # what they were looking at when they wrote
    text = m["body"].strip()
    said_yes = last_out and last_out["kind"] == "ask" and re.fullmatch(r"(yes|y|yep|yeah|yes please|sure)[ .!]*", text, re.I)
    _, question, choices = leads.current(card) if card else (None, "", [])
    number = int(text[0]) - 1 if re.fullmatch(r"[1-9][.)]?", text) and int(text[0]) <= len(choices) else None
    if said_yes or number is not None:
        result = replies.Sorted([], False, False, number)
    elif text.endswith(PICTURE):
        result = None  # nobody has seen what is in it
    else:
        result = replies.sort_message(studio, text, question, choices)  # outside any transaction: it can take seconds

    with db.studio_tx(studio_id) as c:
        contact = c.execute("select * from contact where id = %s for no key update", (m["contact_id"],)).fetchone()
        if not c.execute("update message set processed_at = %s, health = %s where id = %s and processed_at is null returning id",
                         (db.now(), result.health if result else None, message_id)).fetchone():
            return
        if card := leads.active(c, contact["id"]):
            c.execute("update lead_card set last_activity_at = %s where id = %s", (db.now(), card["id"]))

        def reply(body: str) -> bool:
            sent = gate.submit(c, studio, "reply", body, f"re:{message_id}", contact, reply_to=message_id)
            if sent["status"] == "blocked":
                handoff.open(c, studio, contact, "our automatic reply could not be sent")
            return sent["status"] == "queued"

        if consent.opted_out(c, contact["id"], "sms"):
            return handoff.open(c, studio, contact, "texted after STOP: phone them, do not text")
        if result and result.stop:
            return withdraw(c, studio, contact, "asked in their own words")
        if contact["paused_until"] and contact["paused_until"] > db.now():
            return handoff.open(c, studio, contact, "replied to you")
        if said_yes:
            consent.record(c, contact, "sms", "express_written", "marketing", "replied YES by text", wording=last_out["body"])
            return reply("Thanks. We will text you class offers now and then. Reply STOP any time.")
        recent = c.execute("select count(*) n from message where contact_id = %s and kind = 'reply' and created_at > %s",
                           (contact["id"], db.now() - timedelta(hours=1))).fetchone()["n"]
        if recent >= MAX_AUTO_REPLIES:
            return handoff.open(c, studio, contact, "a long conversation")
        if not result:
            return handoff.open(c, studio, contact, "we could not sort this message", holding=True)

        facts = [t for t in result.topics if t != "thanks"]
        safe = "other" not in facts and bool(result.topics or result.choice is not None)  # nothing recognised is not safe
        if card and result.health:
            c.execute("update lead_card set health_flag = true where id = %s", (card["id"],))
            card["health_flag"] = True
        # Before the card goes out, the flag on it is enough. After that only a Hand-off tells staff.
        if card and (result.health and not card["sent_at"] or not result.health and safe and (facts or result.choice is not None)):
            parts = []
            if result.health:  # the flag is kept, the words are not
                c.execute("update message set body = %s where id = %s", (handoff.REMOVED, message_id))
                parts.append(leads.HEALTH_ACK)
            elif facts:
                parts.append(fill(studio, contact, facts, message_id, greet=not recent))
            if result.choice is not None:
                leads.record(c, studio, card, result.choice)
            return reply(" ".join([*parts, leads.prompt(c, studio, card)]))
        if result.health:
            return handoff.open(c, studio, contact, "health question", holding=True)
        if not safe:
            return handoff.open(c, studio, contact, "a question only you can answer", holding=True)
        if facts and reply(fill(studio, contact, facts, message_id, greet=not recent)):
            ask_for_offers(c, studio, contact, message_id)


def fill(studio: Studio, contact: dict, topics: list[str], seed: int, greet: bool) -> str:
    hi = f"Hi {contact['first_name']}! " if contact["first_name"] and greet else ""
    return hi + replies.answer(studio, topics, seed).replace("{booking_link}", booking_link(contact))


def ask_for_offers(c, studio: Studio, contact: dict, message_id: int):
    """Once ever, after a helpful answer, never while a question waits for staff. The gate holds it overnight."""
    if leads.active(c, contact["id"]) or consent.basis(c, contact["id"], "sms", "marketing") \
            or c.execute("select 1 from message where contact_id = %s and kind = 'ask' and status <> 'blocked'", (contact["id"],)).fetchone():
        return
    body = (f"Want occasional class offers by text from {studio.cfg.name}, sent by {config.OPERATOR_NAME}? Reply YES to agree. "
            f"Reply STOP any time to withdraw. Details: {config.PUBLIC_URL}/i/{studio.cfg.slug}")
    gate.submit(c, studio, "ask", body, f"ask:{message_id}", contact)


def sweep(c, studio: Studio):
    now = db.now()
    # A text our code could not handle still reaches a person.
    for m in c.execute("select * from message where direction = 'in' and processed_at is null and created_at < %s", (now - timedelta(minutes=10),)).fetchall():
        c.execute("update message set processed_at = %s where id = %s", (now, m["id"]))
        handoff.open(c, studio, c.execute("select * from contact where id = %s", (m["contact_id"],)).fetchone(), "we could not sort this message", holding=True)
        gate.tell_operator(c, studio, "A text could not be handled", f"Message {m['id']} went to staff after 10 minutes. Check the worker logs.", f"stuck:{m['id']}")
