"""A new Lead: reply within a minute, ask four short questions, hand the owner a Lead card with a call time."""
import json
from datetime import datetime, timedelta

from . import config, consent, db, gate
from .contacts import booking_link, clean_email, find_contact, staff_link
from .settings import Studio, e164

QUESTIONS = {
    "experience": ("Have you done Pilates before?", ["Brand new", "A few classes", "Regular"]),
    "goal": ("What do you want most from it?", ["Strength", "Flexibility", "Less stress", "Meeting people"]),
    "times": ("Which times suit you?", ["Mornings", "Daytime", "Evenings", "Weekends"]),
    "call": ("When can we call you?", []),  # choices come from the Studio's call times
}
FOLLOW_UP_DAYS = [1, 3, 5, 7]
FORM_DAYS = 14  # people open email late
HEALTH_ACK = "Thanks for telling us. We will talk that through with you on the call."


def consent_wording(studio: Studio) -> str:
    return (f"Text me about my inquiry, including a few follow-ups over the next week. Texts come from {studio.cfg.name}, "
            f"sent by {config.OPERATOR_NAME}. Message rates may apply. I can reply STOP at any time.")


def start(studio: Studio, name: str, phone: str, email: str, text_ok: bool, source: str) -> str | None:
    """Saves the Lead and replies. Returns what to fix, or None."""
    number, email = e164(phone), clean_email(email)
    if not number and not email:
        return "Please enter a Canadian or US phone number, or an email address."
    with db.studio_tx(studio.id) as c:
        contact = find_contact(c, studio, number, email, name)
        c.execute("select 1 from contact where id = %s for no key update", (contact["id"],))  # a double tap waits here
        if contact["email"]:
            consent.record(c, contact, "email", "inquiry", "service", source)
        if text_ok and number:
            consent.record(c, contact, "sms", "express_written", "service", source, wording=consent_wording(studio))
        if c.execute("select 1 from lead_card where contact_id = %s and created_at > %s", (contact["id"], db.now() - timedelta(days=1))).fetchone():
            return None
        c.execute("insert into activity (studio_id, contact_id, type, at, source, recorded_at) values (%s, %s, 'inquiry', %s, %s, %s)",
                  (studio.id, contact["id"], db.now(), source, db.now()))
        c.execute("update lead_card set follow_up_at = null where contact_id = %s", (contact["id"],))  # the new card takes over
        card = c.execute("insert into lead_card (studio_id, contact_id, created_at, last_activity_at, follow_up_at) values (%s, %s, %s, %s, %s) returning *",
                         (studio.id, contact["id"], db.now(), db.now(), db.now() + timedelta(days=FOLLOW_UP_DAYS[0]))).fetchone()
        hi = f"Hi {contact['first_name']}!" if contact["first_name"] else "Hi!"
        result = {"status": "blocked", "reason": "no text consent"}
        if text_ok and number:
            result = gate.submit(c, studio, "lead", f"{hi} It's {studio.cfg.name}, thanks for getting in touch. You can book any time: {booking_link(contact)}\n"
                                 f"{prompt(c, studio, card)}\nReply STOP to unsubscribe. Details: {config.PUBLIC_URL}/i/{studio.cfg.slug}", f"lead:{card['id']}", contact, lead_card_id=card["id"])
        if result["status"] != "queued" and result["reason"] != "hourly cap" and contact["email"]:
            result = first_email(c, studio, card, contact)
        if result["reason"] == "hourly cap":  # a flood must not become a flood of texts to the owner
            c.execute("update lead_card set sent_at = %s, follow_up_at = null where id = %s", (db.now(), card["id"]))
        elif result["status"] != "queued":  # no way to write to them, so the owner phones
            send_card(c, studio, card)
    return None


def first_email(c, studio: Studio, card: dict, contact: dict) -> dict:
    """The first reply for a Lead we cannot text."""
    hi = f"Hi {contact['first_name']}!" if contact["first_name"] else "Hi!"
    return gate.submit(c, studio, "lead", f"{hi}\n\nThanks for getting in touch with {studio.cfg.name}.\n\nBook any time: {booking_link(contact)}\n\n"
                       f"Or answer four quick questions and pick a time for us to call you: {config.PUBLIC_URL}/q/{contact['token']}",
                       f"lead:{card['id']}:email", contact, channel="email", subject=f"Thanks for contacting {studio.cfg.name}", lead_card_id=card["id"])


def active(c, contact_id: int, days: int = 2) -> dict | None:
    """The card still collecting answers, if any."""
    card = c.execute("select * from lead_card where contact_id = %s and created_at > %s and called_at is null and booked_at is null order by id desc limit 1",
                     (contact_id, db.now() - timedelta(days=days))).fetchone()
    return card if card and len(card["answers"]) < len(QUESTIONS) else None


def current(card: dict) -> tuple[str, str, list[str]]:
    key = next(k for k in QUESTIONS if k not in card["answers"])
    return key, QUESTIONS[key][0], [s["label"] for s in card["slots"]] if key == "call" else QUESTIONS[key][1]


def call_slots(studio: Studio) -> list[dict]:
    """The next three times someone at the Studio can phone, at least 30 minutes away."""
    today, slots = studio.local().date(), []
    for day in range(8):
        date = today + timedelta(days=day)
        if f"{date:%a}".lower() not in studio.cfg.call_days:
            continue
        for t in sorted(studio.cfg.call_times):
            at = datetime.combine(date, t, studio.tz)
            if at > db.now() + timedelta(minutes=30):
                slots.append({"at": at.isoformat(), "label": f"{['today', 'tomorrow'][day] if day < 2 else f'{date:%A}'} {clock(at)}"})
    return slots[:3]


def clock(at: datetime) -> str:
    return f"{at:%I:%M%p}".lstrip("0").lower().replace(":00", "")


def prompt(c, studio: Studio, card: dict) -> str:
    """The next question, with numbered choices."""
    if len(card["answers"]) == len(QUESTIONS):
        return f"You're all set. {studio.cfg.name} will call you {clock_day(studio, card['call_slot'])}."
    if current(card)[0] == "call":
        card["slots"] = call_slots(studio)
        c.execute("update lead_card set slots = %s where id = %s", (json.dumps(card["slots"]), card["id"]))
    _, question, choices = current(card)
    return f"{question} Reply with a number: " + ", ".join(f"{i} {label}" for i, label in enumerate(choices, 1))


def clock_day(studio: Studio, at: datetime) -> str:
    at = studio.local(at)
    days = (at.date() - studio.local().date()).days
    return f"{ {0: 'today', 1: 'tomorrow'}.get(days, f'{at:%A}') } at {clock(at)}"


def record(c, studio: Studio, card: dict, choice: int):
    """Saves one answer. A call time that has already passed is ignored, so prompt() offers fresh ones."""
    key, _, choices = current(card)
    if key == "call":
        at = datetime.fromisoformat(card["slots"][choice]["at"])
        if at < db.now():
            return
        card["call_slot"] = at
    card["answers"][key] = choices[choice]
    c.execute("update lead_card set answers = %s, call_slot = %s where id = %s", (json.dumps(card["answers"]), card["call_slot"], card["id"]))
    if len(card["answers"]) == len(QUESTIONS):
        send_card(c, studio, card)


def form_choices(studio: Studio, card: dict) -> dict:
    """Unanswered questions for the web page, as (value, label). A call time's value is the moment itself: "tomorrow" changes at midnight."""
    return {key: (question, [(s["at"], s["label"]) for s in call_slots(studio)] if key == "call" else [(label, label) for label in choices])
            for key, (question, choices) in QUESTIONS.items() if key not in card["answers"]}


def answer_form(studio: Studio, contact_id: int, form: dict) -> bool:
    """Saves the web page's answers. False when one is missing, its call time has passed or the card is closed."""
    done = False
    with db.studio_tx(studio.id) as c:
        c.execute("select 1 from contact where id = %s for no key update", (contact_id,))
        while card := active(c, contact_id, FORM_DAYS):
            key, (_, choices) = next(iter(form_choices(studio, card).items()))
            values = [value for value, _ in choices]
            if form.get(key) not in values:
                return False
            card["slots"] = call_slots(studio)
            record(c, studio, card, values.index(form[key]))
            done = True
    return done


def mark(studio: Studio, card_id: int, done: str):
    """`done` is called or booked. It settles every card this person has."""
    with db.studio_tx(studio.id) as c:
        c.execute(f"update lead_card set {done}_at = coalesce({done}_at, %s), follow_up_at = null where contact_id = (select contact_id from lead_card where id = %s)", (db.now(), card_id))


def send_card(c, studio: Studio, card: dict):
    contact = c.execute("select * from contact where id = %s", (card["contact_id"],)).fetchone()
    gate.alert_staff(c, studio, f"{summary(studio, card, contact)} {staff_link(c, studio, 'card', card['id'], days=14)}", f"card:{card['id']}:{len(card['answers'])}")
    c.execute("update lead_card set sent_at = %s where id = %s", (db.now(), card["id"]))


def summary(studio: Studio, card: dict, contact: dict) -> str:
    facts = [f"new Lead {gate.who(contact)}", *(card["answers"][k] for k in QUESTIONS if k in card["answers"] and k != "call")]
    if card["health_flag"]:
        facts.append("ask about an injury or pregnancy")  # the flag is all we keep
    return ", ".join(facts) + (f". Call {clock_day(studio, card['call_slot'])}." if card["call_slot"] else ". No call time picked: please call soon.")


def sweep(c, studio: Studio):
    """Everything about Leads that happens because time passed."""
    now = db.now()
    for card in c.execute("select * from lead_card where sent_at is null and last_activity_at < %s", (now - timedelta(minutes=10),)).fetchall():
        send_card(c, studio, card)  # they went quiet: the owner gets what we have

    for card in c.execute("""select * from lead_card k where created_at > %s
                             and exists (select 1 from message where lead_card_id = k.id and kind = 'lead' and channel = 'sms' and status = 'failed')
                             and not exists (select 1 from message where lead_card_id = k.id and kind = 'lead' and channel = 'email')""", (now - timedelta(days=1),)).fetchall():
        contact = c.execute("select * from contact where id = %s", (card["contact_id"],)).fetchone()
        if contact["email"]:  # the text did not arrive, for example at a landline
            first_email(c, studio, card, contact)

    for card in c.execute("""select * from lead_card where call_slot <= %s and called_at is null and booked_at is null and reminders < 3
                             and coalesce(reminded_at, 'epoch') < %s""", (now, now - timedelta(hours=1))).fetchall():
        contact = c.execute("select * from contact where id = %s", (card["contact_id"],)).fetchone()
        gate.alert_staff(c, studio, f"time to call {gate.who(contact)}. Mark it done: {staff_link(c, studio, 'card', card['id'])}", f"call:{card['id']}:{card['reminders']}")
        c.execute("update lead_card set reminders = reminders + 1, reminded_at = %s where id = %s", (now, card["id"]))

    for card in c.execute("select * from lead_card where follow_up_at <= %s", (now,)).fetchall():
        follow_up(c, studio, card)


def follow_up(c, studio: Studio, card: dict):
    """Four touches over seven days. The gate stops them on a reply, a call, a booking or an opt-out."""
    contact = c.execute("select * from contact where id = %s", (card["contact_id"],)).fetchone()
    n, sent = card["follow_ups"], False
    for channel in ("sms", "email") if n % 2 == 0 else ("email", "sms"):
        if not sent and consent.basis(c, contact["id"], channel, "follow_up"):
            body = f"{studio.cfg.name}: {studio.cfg.follow_ups[n]} {booking_link(contact)}" + (" Reply STOP to unsubscribe." if channel == "sms" else "")
            sent = gate.submit(c, studio, "follow_up", body, f"follow:{card['id']}:{n}", contact, channel=channel,
                               subject=f"Your question to {studio.cfg.name}", lead_card_id=card["id"])["status"] == "queued"
    more = sent and n + 1 < len(FOLLOW_UP_DAYS)
    # After an outage, the rest stay at least a day apart instead of arriving together.
    next_at = max(card["created_at"] + timedelta(days=FOLLOW_UP_DAYS[n + 1]), db.now() + timedelta(days=1)) if more else None
    c.execute("update lead_card set follow_ups = %s, follow_up_at = %s where id = %s", (n + sent, next_at, card["id"]))
