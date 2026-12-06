"""Webhooks and pages. Receives, saves and queues; the worker does the slow work."""
import hashlib
import hmac
import json
import logging
import time
import urllib.request
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from twilio.request_validator import RequestValidator
from twilio.twiml.voice_response import VoiceResponse

from . import config, consent, conversation, db, gate, leads, providers, winback
from .contacts import find_contact, staff_link
from .settings import Studio, e164, get_studio

log = logging.getLogger(__name__)
templates = Jinja2Templates(Path(__file__).parent / "templates")
MAX_UPLOAD = 10_000_000


@asynccontextmanager
async def lifespan(app):
    if config.missing():
        raise RuntimeError(f"Missing in .env: {', '.join(config.missing())}")
    if config.DEMO:
        from . import demo
        async with demo.running():
            yield
    else:
        yield


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def private(request: Request, call_next):
    response = await call_next(request)
    response.headers["Referrer-Policy"] = "no-referrer"  # links carry tokens
    response.headers["X-Content-Type-Options"] = "nosniff"
    if not request.url.path.startswith(("/l/", "/i/")):
        response.headers.update({"Cache-Control": "no-store", "X-Robots-Tag": "noindex", "X-Frame-Options": "DENY"})
    return response


def page(request: Request, template: str, status: int = 200, /, **data) -> HTMLResponse:
    return templates.TemplateResponse(request, f"{template}.html", {"config": config, **data}, status_code=status)


@app.get("/health")
def health():
    with db.system_tx() as c:
        c.execute("select 1")
    return {"ok": True}


# ---- Twilio ----

async def twilio_form(request: Request) -> dict:
    return dict(await request.form())


def signed_by(request: Request, form: dict, number: str) -> Studio:
    """The Studio that owns this number, once Twilio's signature checks out."""
    studio = get_studio(phone_number=form.get(number, ""))
    if not studio or not studio.twilio_sid:
        raise HTTPException(404)
    url = config.PUBLIC_URL + request.url.path  # what Twilio called, not what the proxy passed on
    if not RequestValidator(providers.twilio_token(studio.twilio_sid)).validate(url, form, request.headers.get("X-Twilio-Signature", "")):
        raise HTTPException(403)
    return studio


@app.post("/twilio/voice")
def voice(request: Request, form: dict = Depends(twilio_form)):
    studio = signed_by(request, form, "To")
    return Response(voice_reply(studio, conversation.missed_call(studio, form["CallSid"], form.get("From", ""))), media_type="text/xml")


def voice_reply(studio: Studio, texting: bool) -> str:
    say = VoiceResponse()
    say.say(f"Sorry, {studio.cfg.name} can't pick up right now. " + ("We'll text you in a moment." if texting else "Please try again later, or visit our website."))
    return str(say)


@app.post("/twilio/sms")
def sms(request: Request, form: dict = Depends(twilio_form)):
    studio = signed_by(request, form, "To")
    conversation.incoming_text(studio, form["MessageSid"], form.get("From", ""), form.get("Body", ""), form.get("OptOutType", ""), int(form.get("NumMedia") or 0))
    return Response("<Response/>", media_type="text/xml")


@app.post("/twilio/status")
def status(request: Request, form: dict = Depends(twilio_form)):
    studio = signed_by(request, form, "From")
    outcome(studio.id, form["MessageSid"], {"delivered": "delivered", "undelivered": "failed", "failed": "failed"}.get(form.get("MessageStatus")),
            f"Twilio {form.get('ErrorCode')}", int(form.get("ErrorCode") or 0))
    return Response(status_code=204)


def outcome(studio_id: int, provider_id: str, result: str | None, reason: str = "", code: int = 0) -> dict | None:
    if not result:
        return
    for _ in range(4):  # the result can arrive before our own transaction has saved the id
        with db.studio_tx(studio_id) as c:
            m = c.execute("select * from message where provider_id = %s", (provider_id,)).fetchone()
            if m and result == "failed":
                gate.failed(c, get_studio(id=studio_id), m, reason, code)
            elif m:
                c.execute("update message set status = 'delivered' where id = %s and status = 'sent'", (m["id"],))
        if m:
            return m
        time.sleep(0.5)


# ---- Amazon SES, through SNS ----

@app.post("/ses/{secret}")
async def ses_body(secret: str, request: Request):
    from starlette.concurrency import run_in_threadpool
    if not config.SES_WEBHOOK_SECRET or not hmac.compare_digest(secret.encode(), config.SES_WEBHOOK_SECRET.encode()):
        raise HTTPException(404)
    await run_in_threadpool(ses_event, json.loads(await request.body()))
    return Response(status_code=204)


def ses_event(note: dict):
    if note.get("TopicArn") != config.SES_SNS_TOPIC_ARN:
        raise HTTPException(403)
    if note["Type"] == "SubscriptionConfirmation":
        url = urlparse(note["SubscribeURL"])
        if url.scheme == "https" and url.hostname == f"sns.{config.AWS_REGION}.amazonaws.com":
            urllib.request.urlopen(note["SubscribeURL"], timeout=10).close()
        return
    event = json.loads(note["Message"])
    kind = event.get("eventType")
    hard_bounce = kind == "Bounce" and event["bounce"]["bounceType"] == "Permanent"
    provider_id = event.get("mail", {}).get("messageId", "")
    with db.system_tx() as c:
        m = c.execute("select studio_id from message where provider_id = %s", (provider_id,)).fetchone()
    if not m or kind not in ("Delivery", "Bounce", "Complaint"):
        return
    m = outcome(m["studio_id"], provider_id, "delivered" if kind == "Delivery" else "failed" if hard_bounce else None, "bounced") or m
    if kind == "Complaint" or hard_bounce:
        with db.studio_tx(m["studio_id"]) as c:
            contact = c.execute("select t.* from contact t join message m on m.contact_id = t.id where m.provider_id = %s", (provider_id,)).fetchone()
            if contact:
                consent.record(c, contact, "email", "complaint" if kind == "Complaint" else "number_invalid", "all", "Amazon SES")


# ---- Pages for Leads and Members ----

def studio_page(slug: str) -> Studio:
    if not (studio := get_studio(slug=slug)):
        raise HTTPException(404)
    return studio


def person(token: str) -> tuple[Studio, dict]:
    with db.system_tx() as c:
        contact = c.execute("select * from contact where token = %s", (token,)).fetchone()
    if not contact:
        raise HTTPException(404)
    return get_studio(id=contact["studio_id"]), contact


@app.get("/i/{slug}")
def info(request: Request, slug: str):
    return page(request, "info", studio=studio_page(slug))


@app.get("/l/{slug}")
def lead_form(request: Request, slug: str):
    studio = studio_page(slug)
    if not studio.cfg.offerings.lead_follow_up:
        raise HTTPException(404)
    return page(request, "lead", studio=studio, wording=leads.consent_wording(studio))


@app.post("/l/{slug}")
def lead_submit(request: Request, slug: str, name: str = Form(""), phone: str = Form(""), email: str = Form(""),
                text_ok: str = Form(""), website: str = Form("")):
    studio = studio_page(slug)
    if not studio.cfg.offerings.lead_follow_up:
        raise HTTPException(404)
    error = None if website else leads.start(studio, name, phone, email, text_ok == "yes", "lead form")  # only bots see the website box
    if error:
        return page(request, "lead", 422, studio=studio, wording=leads.consent_wording(studio), error=error, name=name, phone=phone, email=email)
    return page(request, "notice", studio=studio, title="Thanks, we have it", text="You will hear from us in a moment.")


@app.get("/b/{token}")
def booking(token: str):
    studio, contact = person(token)
    with db.studio_tx(studio.id) as c:
        c.execute("insert into activity (studio_id, contact_id, type, at, source, recorded_at) values (%s, %s, 'booking_click', %s, 'link', %s)",
                  (studio.id, contact["id"], db.now(), db.now()))
    return RedirectResponse(str(studio.cfg.booking_url), 302)


@app.get("/q/{token}")
def questions(request: Request, token: str):
    studio, contact = person(token)
    with db.studio_tx(studio.id) as c:
        card = leads.active(c, contact["id"])
    if not card:
        return page(request, "notice", studio=studio, title="You're all set", text="We have your answers.")
    asked = {k: (q, choices or [s["label"] for s in leads.call_slots(studio)]) for k, (q, choices) in leads.QUESTIONS.items() if k not in card["answers"]}
    return page(request, "questions", studio=studio, questions=asked)


@app.post("/q/{token}")
def questions_submit(request: Request, token: str, form: dict = Depends(twilio_form)):
    studio, contact = person(token)
    with db.studio_tx(studio.id) as c:
        c.execute("select 1 from contact where id = %s for no key update", (contact["id"],))
        while card := leads.active(c, contact["id"]):
            leads.prompt(c, studio, card)  # refreshes the call times
            key, _, choices = leads.current(card)
            if form.get(key) not in choices:
                break
            leads.record(c, studio, card, choices.index(form[key]))
    if card:
        return questions(request, token)  # a call time passed while the page was open
    return page(request, "notice", studio=studio, title="You're all set", text="We will call you at the time you picked.")


def opt_in_wording(studio: Studio) -> str:
    return (f"Text me occasional class offers from {studio.cfg.name}, sent by {config.OPERATOR_NAME}. "
            f"Message rates may apply. I can reply STOP at any time.")


@app.get("/t/{token}")
def opt_in(request: Request, token: str):
    studio, _ = person(token)
    return page(request, "opt_in", studio=studio, wording=opt_in_wording(studio))


@app.post("/t/{token}")
def opt_in_submit(request: Request, token: str, phone: str = Form(""), agree: str = Form("")):
    studio, _ = person(token)
    number = e164(phone)
    if not number or agree != "yes":
        return page(request, "opt_in", 422, studio=studio, wording=opt_in_wording(studio), error="Please enter a Canadian or US mobile number and tick the box.")
    with db.studio_tx(studio.id) as c:
        contact = find_contact(c, studio, number)
        consent.record(c, contact, "sms", "express_written", "marketing", "opt-in page", wording=opt_in_wording(studio))
    return page(request, "notice", studio=studio, title="You're on the list", text="Reply STOP to any text to leave it.")


@app.get("/u/{token}")
def unsubscribe(request: Request, token: str):
    studio, _ = person(token)  # a button, because mail scanners open every link
    return page(request, "notice", studio=studio, title="Stop these emails?", text=f"You will get no more marketing email from {studio.cfg.name}.", button="Unsubscribe")


@app.post("/u/{token}")
def unsubscribe_submit(request: Request, token: str):
    studio, contact = person(token)
    if contact["email"]:
        with db.studio_tx(studio.id) as c:
            consent.record(c, contact, "email", "withdrawal", "marketing", "unsubscribe link")
    return page(request, "notice", studio=studio, title="Done", text="You are unsubscribed.")


# ---- Pages for Studio staff: an expiring link, plus the Studio PIN once per phone ----

def hash_pin(pin: str, salt: str) -> str:
    return f"{salt}${hashlib.scrypt(pin.encode(), salt=salt.encode(), n=2**14, r=8, p=1).hex()}"


def badge(studio: Studio) -> str:
    """Changing the PIN signs every phone out."""
    return hmac.new(config.SECRET_KEY.encode(), f"{studio.id}:{studio.pin_hash}".encode(), "sha256").hexdigest()


def check_pin(studio: Studio, pin: str) -> str | None:
    """Returns what went wrong, or None. Five wrong tries lock the Studio's pages for 15 minutes."""
    with db.system_tx() as c:
        row = c.execute("select pin_fails, pin_locked_until from studio where id = %s for update", (studio.id,)).fetchone()
        if row["pin_locked_until"] and row["pin_locked_until"] > db.now():
            return "Too many tries. Please wait 15 minutes."
        if hmac.compare_digest(hash_pin(pin.strip(), studio.pin_hash.split("$")[0]), studio.pin_hash):
            c.execute("update studio set pin_fails = 0 where id = %s", (studio.id,))
            return None
        lock = row["pin_fails"] + 1 >= 5
        c.execute("update studio set pin_fails = %s, pin_locked_until = %s where id = %s",
                  (0 if lock else row["pin_fails"] + 1, db.now() + timedelta(minutes=15) if lock else None, studio.id))
        return "That PIN is not right."


@app.get("/s/{token}")
def staff(request: Request, token: str, error: str | None = None, done: str | None = None, skipped: list | None = None):
    with db.system_tx() as c:
        link = c.execute("select * from staff_link where token = %s", (token,)).fetchone()
    if not link:
        raise HTTPException(404)
    studio = get_studio(id=link["studio_id"])
    if link["expires_at"] < db.now():
        return page(request, "staff", studio=studio, view="expired", done=done)
    if not hmac.compare_digest(request.cookies.get(f"studio{studio.id}", ""), badge(studio)):
        return page(request, "staff", studio=studio, view="pin", error=error)
    data = {}
    with db.studio_tx(studio.id) as c:
        ref = link["ref_id"]
        if link["kind"] == "handoff":
            data["handoff"] = c.execute("select * from handoff where id = %s", (ref,)).fetchone()
            data["contact"] = c.execute("select * from contact where id = %s", (data["handoff"]["contact_id"],)).fetchone()
            data["paused"] = data["contact"]["paused_until"] and data["contact"]["paused_until"] > db.now()
            data["thread"] = c.execute("select * from (select * from message where contact_id = %s and status <> 'blocked' order by id desc limit 20) m order by id", (data["contact"]["id"],)).fetchall()
        elif link["kind"] == "card":
            data["card"] = c.execute("select * from lead_card where id = %s", (ref,)).fetchone()
            data["contact"] = c.execute("select * from contact where id = %s", (data["card"]["contact_id"],)).fetchone()
            data["summary"] = leads.summary(studio, data["card"], data["contact"])
        elif link["kind"] == "campaign":
            data["campaign"] = c.execute("select * from campaign where id = %s", (ref,)).fetchone()
            data["groups"] = c.execute("select basis, held_back, count(*) n from recipient where campaign_id = %s group by 1, 2 order by 1, 2", (ref,)).fetchall()
            data["people"] = c.execute("select first_name, email from recipient r join contact t on t.id = r.contact_id where campaign_id = %s and not held_back order by email", (ref,)).fetchall()
    return page(request, "staff", studio=studio, view=link["kind"], error=error, done=done, skipped=skipped, **data)


@app.post("/s/{token}")
def staff_act(request: Request, token: str, action: str = Form(...), pin: str = Form(""), text: str = Form(""), file: UploadFile | None = File(None)):
    with db.system_tx() as c:
        link = c.execute("select * from staff_link where token = %s", (token,)).fetchone()
    if not link:
        raise HTTPException(404)
    studio, ref = get_studio(id=link["studio_id"]), link["ref_id"]
    if link["expires_at"] < db.now():
        if action == "fresh":  # goes only to the Studio's own phones
            with db.studio_tx(studio.id) as c:
                gate.alert_staff(c, studio, f"here is a fresh link: {staff_link(c, studio, link['kind'], ref)}", f"fresh:{token}:{studio.local():%Y%m%d%H}")
        return staff(request, token, done="Sent. Check your texts." if action == "fresh" else None)
    if action == "pin":
        if error := check_pin(studio, pin):
            return staff(request, token, error=error)
        response = RedirectResponse(f"/s/{token}", 303)
        response.set_cookie(f"studio{studio.id}", badge(studio), max_age=90 * 86400, httponly=True, samesite="lax", secure=config.PUBLIC_URL.startswith("https"))
        return response
    if not hmac.compare_digest(request.cookies.get(f"studio{studio.id}", ""), badge(studio)):
        return staff(request, token)
    error = done = skipped = None
    if (link["kind"], action) in (("handoff", "reply"), ("handoff", "phoned")):
        error = conversation.answer_handoff(studio, ref, text if action == "reply" else None)
        done = None if error else "Sent. Automatic replies to them are off until tomorrow." if action == "reply" else "Marked as dealt with."
        if error:
            response = staff(request, token, error=error)
            return response
    elif (link["kind"], action) == ("handoff", "resume"):
        with db.studio_tx(studio.id) as c:
            c.execute("update contact set paused_until = null where id = (select contact_id from handoff where id = %s)", (ref,))
        done = "Automatic replies are back on."
    elif link["kind"] == "card" and action in ("called", "booked"):
        with db.studio_tx(studio.id) as c:
            c.execute(f"update lead_card set {action}_at = coalesce({action}_at, %s), follow_up_at = null where id = %s", (db.now(), ref))
        done = "Saved. No more follow-ups will be sent."
    elif (link["kind"], action) == ("campaign", "approve"):
        winback.approve(studio, ref)
        done = "Approved. Emails go out in small batches."
    elif (link["kind"], action) == ("upload", "upload") and file:
        data = file.file.read(MAX_UPLOAD + 1)
        try:
            if len(data) > MAX_UPLOAD:
                raise ValueError("That file is over 10 MB. Export a shorter period and try again.")
            r = winback.import_csv(studio, data)
            done, skipped = f"Read {r['people']} people and {r['events']} new events. {len(r['skipped'])} rows skipped.", r["skipped"][:20]
        except ValueError as e:
            error = str(e)
    else:
        raise HTTPException(400)
    return staff(request, token, error=error, done=done, skipped=skipped)


if config.DEMO:
    from . import demo
    app.include_router(demo.router)
