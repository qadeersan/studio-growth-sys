"""The Owner report: counted results and the eight quality checks, in a plain email. No dashboard to watch."""
from datetime import datetime, timedelta

from . import config, db, gate
from .contacts import staff_link
from .settings import Studio

MATCH_DAYS = 14


def numbers(c, studio: Studio, since: datetime, until: datetime) -> dict:
    """RLS limits every count to one Studio."""
    p = {"since": since, "until": until, "match": timedelta(days=MATCH_DAYS), "tz": studio.cfg.timezone}
    one = lambda sql: c.execute(sql, p).fetchone()
    n = one("""select count(*) filter (where type = 'missed_call') missed_calls, count(*) filter (where type = 'missed_call' and contact_id is null) hidden_numbers,
                      count(*) filter (where type = 'inquiry' and source <> 'export') leads, count(distinct contact_id) filter (where type = 'booking_click') booking_clicks
               from activity where at >= %(since)s and at < %(until)s""")
    n |= one("""select count(distinct m.contact_id) replied from message m where direction = 'in' and created_at >= %(since)s and created_at < %(until)s""")
    # Sent within 60 seconds. A text that failed, or is still waiting, counts as late.
    n |= one("""select count(*) filter (where kind = 'first_text') first_texts, count(*) filter (where kind = 'first_text' and ok) first_texts_ok,
                       count(*) filter (where kind = 'lead') lead_replies, count(*) filter (where kind = 'lead' and ok) lead_replies_ok,
                       count(*) filter (where kind <> 'alert' and status in ('sent', 'delivered') and contact_id is not null and consent_event_id is null) no_basis
                from (select *, status in ('sent', 'delivered') and sent_at <= created_at + interval '60 seconds' ok from message
                      where direction = 'out' and status <> 'blocked' and created_at >= %(since)s and created_at < %(until)s) m""")
    n |= one("""select count(*) answers, count(*) filter (where o.status in ('sent', 'delivered') and o.sent_at <= i.created_at + interval '60 seconds') answers_ok
                from message o join message i on i.id = o.reply_to where i.created_at >= %(since)s and i.created_at < %(until)s""")
    n |= one("""select count(*) handoffs, count(*) filter (where closed_at <= alert_at + interval '1 hour') handoffs_ok
                from handoff where opened_at >= %(since)s and opened_at < %(until)s""")
    # Counted from the start of the day they called, because many exports have dates without times.
    # A Member who misses us and later renews was not won by us, so only first-ever purchases count as new.
    n |= one("""with touched as (select contact_id, date_trunc('day', min(at), %(tz)s) at from activity where contact_id is not null and source <> 'export'
                                 and type in ('missed_call', 'inquiry') and at >= %(since)s and at < %(until)s group by 1)
                select count(distinct t.contact_id) filter (where a.type = 'booking') booked, count(distinct t.contact_id) filter (where a.type = 'purchase') new_buyers,
                       coalesce(sum(a.amount) filter (where a.type = 'purchase'), 0) revenue
                from touched t join activity a on a.contact_id = t.contact_id and a.source = 'export' and a.type in ('booking', 'purchase')
                  and a.at >= t.at and a.at < t.at + %(match)s
                where not exists (select 1 from activity old where old.contact_id = t.contact_id and old.type = 'purchase' and old.at < t.at)""")
    # The comparison counts everyone chosen, emailed or not, because the held-back group was not filtered either.
    n |= one("""select count(e.first) emailed, count(*) filter (where b.bought_at >= e.first) emailed_bought,
                       count(*) filter (where not r.held_back) chosen, count(b.bought_at) filter (where not r.held_back) chosen_bought,
                       count(*) filter (where r.held_back) held_back, count(b.bought_at) filter (where r.held_back) held_back_bought
                from campaign k join recipient r on r.campaign_id = k.id
                cross join lateral (select min(sent_at) first from message where campaign_id = k.id and contact_id = r.contact_id and status in ('sent', 'delivered')) e
                cross join lateral (select max(at) bought_at from activity a where a.contact_id = r.contact_id and a.type = 'purchase'
                                    and a.at >= k.approved_at and a.at < k.approved_at + %(match)s) b
                where k.approved_at >= %(since)s and k.approved_at < %(until)s""")
    return n | one("select max(recorded_at) last_export from activity where source = 'export'")


def text(studio: Studio, since: datetime, until: datetime) -> str:
    with db.studio_tx(studio.id) as c:
        n = numbers(c, studio, since, until)
    share = lambda ok, total, target=95: f"{ok} of {total}" + ("" if not total else " - met" if ok * 100 >= total * target else " - MISSED")
    export = studio.local(n["last_export"]).strftime("%B %d") if n["last_export"] else "none yet, so purchases cannot be counted"
    lines = [
        f"{studio.cfg.name}: {studio.local(since):%B %d} to {studio.local(until):%B %d}", "",
        "WHAT HAPPENED",
        f"Missed calls: {n['missed_calls']}" + (f" ({n['hidden_numbers']} with no number we could text)" if n["hidden_numbers"] else ""),
        f"New Leads from the form: {n['leads']}",
        f"People who texted back: {n['replied']}",
        f"People who opened your booking link: {n['booking_clicks']}", "",
        f"WHAT IT LED TO (matched by phone or email within {MATCH_DAYS} days, people who had never bought before)",
        f"Booked: {n['booked']}", f"Bought: {n['new_buyers']}, worth ${n['revenue']:,.2f}", f"Last export: {export}", "",
    ]
    if n["emailed"]:
        lines += ["WIN-BACK", f"Bought within {MATCH_DAYS} days: {n['emailed_bought']} of {n['emailed']} emailed" +
                  (f"\nWhole list: {n['chosen_bought']} of {n['chosen']}, against {n['held_back_bought']} of {n['held_back']} held back for comparison" if n["held_back"] else ""), ""]
    return "\n".join(lines + [
        "QUALITY CHECKS",
        f"1. Missed calls texted within 60 seconds (goal 95%): {share(n['first_texts_ok'], n['first_texts'])}",
        "2. First text names you, mentions the call, makes no offer: fixed wording",
        f"3. New Leads answered within 60 seconds (goal 95%): {share(n['lead_replies_ok'], n['lead_replies'])}",
        f"4. Automatic answers within 60 seconds (goal 95%): {share(n['answers_ok'], n['answers'])}",
        f"5. Hand-offs answered by you within an hour, or by 10am after a night: {share(n['handoffs_ok'], n['handoffs'], 100)}",
        "6. Facts outside your approved sentences: reviewed by us every Sunday",
        f"7. Messages sent without recorded consent (goal 0): {n['no_basis']}",
        "8. Your time, 30 minutes a week at most: reply and tell us if it is more",
    ])


def sweep(c, studio: Studio):
    """Weekly, monthly, Sunday review and export reminder. The key makes each happen once, even after an outage."""
    t = studio.local()
    todo = lambda key: not c.execute("select 1 from message where dedupe_key = %s", (key,)).fetchone()
    if not studio.live or t.hour < 9:
        return
    midnight = t.replace(hour=0, minute=0, second=0, microsecond=0)
    for due, key, since, name in [(t.weekday() == 0, f"report:{t:%G-W%V}", midnight - timedelta(days=7), "Your week"),
                                  (t.day <= 3, f"report:{t:%Y-%m}", (midnight.replace(day=1) - timedelta(days=1)).replace(day=1), "Your month")]:
        if due and todo(key):
            until = midnight if name == "Your week" else midnight.replace(day=1)
            gate.submit(c, studio, "report", text(studio, since, until), key, to=studio.cfg.owner_email, channel="email", subject=f"{name} at {studio.cfg.name}")
    if t.weekday() == 6 and todo(f"operator:digest:{t:%G-W%V}"):
        digest(c, studio, f"digest:{t:%G-W%V}")
    if c.execute("""select coalesce(greatest((select max(created_at) from message where dedupe_key like 'export:%%'), (select max(recorded_at) from activity where source = 'export')),
                                    (select min(created_at) from contact)) < %s due""",
                 (db.now() - timedelta(days=14),)).fetchone()["due"]:
        gate.alert_staff(c, studio, f"please upload your latest bookings and sales export so we can count results: {staff_link(c, studio, 'upload', days=14)}", f"export:{t:%Y%m%d}")


def digest(c, studio: Studio, key: str):
    """Up to 50 automatic replies and every Hand-off, for a five-minute check. Health messages are left out."""
    since = db.now() - timedelta(days=7)
    replies = c.execute("""select i.body asked, o.body answered from message o join message i on i.id = o.reply_to
                           where o.created_at > %s and i.health is false order by random() limit 50""", (since,)).fetchall()
    handoffs = c.execute("""select h.reason, (select body from message where contact_id = h.contact_id and direction = 'in' and health is false and created_at <= h.opened_at order by id desc limit 1) asked,
                                   (select body from message where handoff_id = h.id and kind = 'staff' and health is false limit 1) answered
                            from handoff h where opened_at > %s order by id""", (since,)).fetchall()
    quote = lambda rows: "\n\n".join(f"Q: {r['asked'] or '(not shown)'}\nA: {r['answered'] or '(not shown)'}" for r in rows) or "None"
    # People's own words can contain brackets, which the gate would read as an unfinished draft.
    body = f"Check that every fact below is in studios/{studio.cfg.slug}.yaml.\n\nAUTOMATIC REPLIES\n{quote(replies)}\n\nHAND-OFFS (add repeated answers as a Safe topic)\n{quote(handoffs)}"
    gate.tell_operator(c, studio, "Sunday review", body.translate(str.maketrans("[]{}", "()()")), key)
