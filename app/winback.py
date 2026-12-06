"""Imports a Studio's export, then invites past Members back by email, only where the proof on file allows it."""
import csv
import io
import json
import random
import re
from datetime import datetime, timedelta

from . import config, consent, db, gate
from .contacts import booking_link, clean_email, find_contact, staff_link
from .settings import Studio, e164

HOLD_BACK_FROM = 500   # smaller lists prove too little
HOLD_BACK_SHARE = 0.1
BATCH_PER_HOUR = 50    # SES reviews accounts at 5% bounces or 0.1% complaints, so go slowly

# Guesses at common headers. A Studio's `export_columns` overrides them, so new booking software needs no code.
COLUMNS = {
    "email": ["email", "email address", "customer email", "client email"],
    "phone": ["phone", "phone number", "mobile", "mobile phone", "customer phone"],
    "first_name": ["first name", "firstname", "customer first name", "name", "customer name"],
    "date": ["date", "purchase date", "sale date", "booking date", "created at"],
    "type": ["type", "event type", "record type"],
    "item": ["item", "product", "membership", "class"],
    "amount": ["amount", "total", "price paid"],
    "opted_out": ["opted out", "unsubscribed", "do not email"],
}
TYPES = {"purchase": "purchase", "sale": "purchase", "booking": "booking", "reservation": "booking", "visit": "visit", "check-in": "visit",
         "inquiry": "inquiry", "lead": "inquiry", "membership end": "membership_end", "cancellation": "membership_end"}
PROOF = {"purchase": "purchase", "membership_end": "relationship_ended", "inquiry": "inquiry"}  # a visit or booking alone proves nothing


def import_csv(studio: Studio, data: bytes) -> dict:
    """One row per person or event. Safe to repeat: the same row never counts twice. Returns counts and the rows skipped."""
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("latin-1")
    if "\0" in text:
        raise ValueError("This looks like an Excel file. Please save it as CSV and upload that.")
    rows = csv.DictReader(io.StringIO(text))
    headers = {h.strip().lower(): h for h in rows.fieldnames or [] if h}
    column = {name: headers.get((studio.cfg.export_columns.get(name) or "").lower()) or next((headers[a] for a in aliases if a in headers), None)
              for name, aliases in COLUMNS.items()}
    if not column["email"] and not column["phone"]:
        raise ValueError(f"No email or phone column found. This file has: {', '.join(headers) or 'nothing'}.")
    done, skipped = {"people": set(), "events": 0, "opted_out": 0}, []
    # shortcut: runs inside the upload request, fine to about 20,000 rows; move to a job when a Studio is bigger.
    with db.studio_tx(studio.id) as c:
        for line, row in enumerate(rows, 2):
            get = lambda name: (row.get(column[name]) or "").strip() if column[name] else ""
            phone, email = e164(get("phone")), clean_email(get("email"))
            if not phone and not email:
                skipped.append(f"Row {line}: no usable phone or email")
                continue
            contact = find_contact(c, studio, phone, email, get("first_name"))
            done["people"].add(contact["id"])
            if get("opted_out").lower() in ("yes", "true", "1", "y", "x"):
                done["opted_out"] += 1
                for channel, address in (("email", contact["email"]), ("sms", contact["phone"])):
                    if address and not c.execute("select 1 from consent_event where contact_id = %s and channel = %s and kind = 'withdrawal' and source = 'export'",
                                                 (contact["id"], channel)).fetchone():
                        consent.record(c, contact, channel, "withdrawal", "marketing", "export")
            if not get("date"):
                continue
            kind, at = TYPES.get(get("type").lower()) if column["type"] else "purchase" if column["amount"] else None, parse_date(studio, get("date"))
            if not kind or not at:
                skipped.append(f"Row {line}: " + (f"could not read the date {get('date')!r}" if kind else f"unknown type {get('type')!r}"))
                continue
            amount = re.sub(r"[^\d.-]", "", get("amount"))
            if kind == "purchase" and column["amount"] and ("(" in get("amount") or not re.fullmatch(r"\d+(\.\d+)?", amount)):
                skipped.append(f"Row {line}: not a completed purchase ({get('amount') or 'no amount'})")  # refunds land here
                continue
            done["events"] += c.execute("""insert into activity (studio_id, contact_id, type, at, item, amount, source, recorded_at)
                                           values (%s, %s, %s, %s, %s, %s, 'export', %s) on conflict do nothing""",
                                        (studio.id, contact["id"], kind, at, get("item")[:100], amount or None, db.now())).rowcount
            if kind in PROOF and contact["email"]:
                consent.record(c, contact, "email", PROOF[kind], "service", "export", at=at)
    return {"people": len(done["people"]), "events": done["events"], "opted_out": done["opted_out"], "skipped": skipped}


def parse_date(studio: Studio, raw: str) -> datetime | None:
    """ISO dates, or the Studio's stated format. 03/04/2026 is never guessed: a month out can break consent law."""
    try:
        at = datetime.strptime(raw, studio.cfg.export_date_format) if studio.cfg.export_date_format else datetime.fromisoformat(raw)
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(hour=at.hour or 12, tzinfo=studio.tz)  # a bare date means midday there


def draft(studio: Studio) -> dict:
    """Builds the list and asks the Studio to approve it. Nothing is sent yet."""
    if not studio.cfg.offerings.win_back:
        raise ValueError("Turn on offerings.win_back and add win_back_emails first")
    with db.studio_tx(studio.id) as c:
        people = c.execute("""select t.id from contact t where t.email is not null
            and exists (select 1 from activity a where a.contact_id = t.id and a.type in ('purchase', 'inquiry'))
            and not exists (select 1 from activity a where a.contact_id = t.id and a.at > %s and a.type in ('purchase', 'booking', 'visit'))
            and not exists (select 1 from recipient r join campaign k on k.id = r.campaign_id where r.contact_id = t.id and k.created_at > %s)""",
            (db.now() - timedelta(days=45), db.now() - timedelta(days=60))).fetchall()
        allowed = [(p["id"], b["kind"]) for p in people
                   if not consent.opted_out(c, p["id"], "email") and (b := consent.basis(c, p["id"], "email", "marketing"))]
        if not allowed:
            return {"looked_at": len(people), "allowed": 0, "held_back": 0}
        held = set(random.sample(range(len(allowed)), int(len(allowed) * HOLD_BACK_SHARE))) if len(allowed) >= HOLD_BACK_FROM else set()
        campaign = c.execute("insert into campaign (studio_id, emails, created_at) values (%s, %s, %s) returning id",
                             (studio.id, json.dumps([e.model_dump() for e in studio.cfg.win_back_emails]), db.now())).fetchone()["id"]
        with c.cursor() as cur:
            cur.executemany("insert into recipient (studio_id, campaign_id, contact_id, basis, held_back) values (%s, %s, %s, %s, %s)",
                            [(studio.id, campaign, person, basis, i in held) for i, (person, basis) in enumerate(allowed)])
        gate.alert_staff(c, studio, f"your win-back list is ready: {len(allowed) - len(held)} people. Check and approve: {staff_link(c, studio, 'campaign', campaign, days=14)}", f"campaign:{campaign}")
    return {"looked_at": len(people), "allowed": len(allowed), "held_back": len(held)}


def approve(studio: Studio, campaign_id: int):
    with db.studio_tx(studio.id) as c:
        if c.execute("update campaign set approved_at = %s where id = %s and approved_at is null returning id", (db.now(), campaign_id)).fetchone():
            c.execute("update recipient set next_at = %s where campaign_id = %s and not held_back", (db.now(), campaign_id))


def sweep(c, studio: Studio):
    """Sends a small batch, unless the campaign is bouncing or drawing complaints."""
    for k in c.execute("select * from campaign where approved_at is not null and paused_reason is null and exists (select 1 from recipient r where r.campaign_id = campaign.id and next_at <= %s)", (db.now(),)).fetchall():
        offers = c.execute("""select count(*) filter (where status in ('sent', 'delivered', 'failed')) sent, count(*) filter (where status = 'failed') bounced,
                              count(*) filter (where created_at > %s) this_hour from message where kind = 'offer' and dedupe_key like %s""",
                           (db.now() - timedelta(hours=1), f"offer:{k['id']}:%")).fetchone()
        complaints = c.execute("select count(*) n from consent_event e join recipient r using (contact_id) where r.campaign_id = %s and e.kind = 'complaint' and e.recorded_at > %s",
                               (k["id"], k["approved_at"])).fetchone()["n"]
        if complaints or offers["bounced"] > max(1, offers["sent"] * 0.04):
            c.execute("update campaign set paused_reason = %s where id = %s", (f"{complaints} complaints, {offers['bounced']} bounces", k["id"]))
            gate.tell_operator(c, studio, "Win-back paused", f"{complaints} spam complaints and {offers['bounced']} bounces from {offers['sent']} emails.", f"paused:{k['id']}")
            continue
        for r in c.execute("select * from recipient where campaign_id = %s and next_at <= %s and stopped is null order by id limit %s",
                           (k["id"], db.now(), max(0, BATCH_PER_HOUR - offers["this_hour"]))).fetchall():
            send_next(c, studio, k, r)


def send_next(c, studio: Studio, campaign: dict, r: dict):
    contact = c.execute("select * from contact where id = %s", (r["contact_id"],)).fetchone()
    back = c.execute("""select type from activity where contact_id = %(id)s and at > %(since)s and type in ('purchase', 'booking', 'missed_call', 'inquiry')
                        union all select 'replied' from message where contact_id = %(id)s and direction = 'in' and created_at > %(since)s limit 1""",
                     {"id": contact["id"], "since": campaign["approved_at"]}).fetchone()
    email = campaign["emails"][r["step"]]
    stopped = back["type"] if back else None
    if not stopped:
        body = (f"Hi {contact['first_name'] or 'there'},\n\n{email['body'].strip()}\n\nBook: {booking_link(contact)}\n"
                f"Prefer texts? Opt in here: {config.PUBLIC_URL}/t/{contact['token']}")
        result = gate.submit(c, studio, "offer", body, f"offer:{campaign['id']}:{r['id']}:{r['step']}", contact, channel="email", subject=email["subject"])
        stopped = result["reason"] if result["status"] == "blocked" else None
    step = r["step"] + 1
    next_at = None
    if not stopped and step < len(campaign["emails"]):
        next_at = db.now() + timedelta(days=max(1, campaign["emails"][step]["day"] - email["day"]))
    c.execute("update recipient set step = %s, next_at = %s, stopped = %s where id = %s", (step, next_at, stopped, r["id"]))
