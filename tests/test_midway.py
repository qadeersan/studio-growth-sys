"""What happens when the world changes while a message, a page or a question is waiting."""
import re
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from conftest import ids

from app import consent, conversation, db, handoff, jobs, leads, providers, replies, report, studio as cli, web, winback


class Browser:
    """Opens a page, keeps it open, and later submits the form that was on it."""

    def __init__(self):
        self.http = TestClient(web.app, base_url="https://app.test")

    def staff(self, url):
        self.http.post(url, data={"action": "pin", "pin": cli.new_pin("example-pilates")})
        return self.open(url)

    def open(self, url):
        self.url, self.html = url, self.http.get(url).text
        return self

    def submit(self, **data):
        hidden = dict(re.findall(r'type="hidden" name="(\w+)" value="([^"]*)"', self.html))
        self.html = self.http.post(self.url, data=hidden | data).text
        return self.html


@pytest.fixture
def browser(world):
    return Browser()


def link(alert):
    return alert.split()[-1]


def past_members(world, count):
    rows = "".join(f"p{i}@example.com,2026-06-01,purchase,50\n" for i in range(count))
    winback.import_csv(world.studio, ("email,date,type,amount\n" + rows).encode())
    winback.draft(world.studio)
    winback.approve(world.studio, 1)


def answer(world, text):
    """Staff answer the open Hand-off having read everything saved so far."""
    [h] = world.open_handoffs()
    with db.studio_tx(world.studio.id) as c:
        seen = handoff.view(c, h["id"])["seen"]
    assert handoff.answer(world.studio, h["id"], text, seen) is None


def new_lead(world, email=""):
    leads.start(world.studio, "Maya", world.me, email, True, "lead form")
    world.work()


def days(world, count):
    for _ in range(count):
        world.later(days=1)


# ---- Messages that wait ----

def test_win_back_approved_in_the_evening_does_not_burst_in_the_morning(world):
    world.at("2027-01-15 19:00")  # Friday
    past_members(world, 400)
    for _ in range(14):
        world.later(hours=1)
    world.at("2027-01-16 10:00")
    before = len(world.sent("offer"))
    world.tick()
    world.later(minutes=1)
    assert 0 < len(world.sent("offer")) - before <= winback.BATCH_PER_HOUR


def test_win_back_waiting_when_the_campaign_pauses_is_not_sent(world, monkeypatch):
    past_members(world, 10)
    jobs.tick()
    world.sql("update campaign set paused_reason = 'complaint' returning id")
    world.work()
    assert not world.sent("offer")


def test_follow_up_held_overnight_is_dropped_once_they_book(world, browser):
    world.at("2027-01-12 20:30")
    leads.start(world.studio, "Maya", world.me, "", True, "lead form")
    world.later(minutes=11)
    card = link(world.alerts()[0])
    world.at("2027-01-13 22:00")
    world.tick()
    world.at("2027-01-14 08:30")
    browser.staff(card).submit(action="booked")
    world.at("2027-01-14 09:01")
    world.tick()
    assert not world.sent("follow_up")


def test_daytime_message_delayed_by_an_outage_waits_for_the_next_day(world):
    leads.start(world.studio, "Maya", world.me, "", True, "lead form")
    world.work()
    db.offset += timedelta(days=1, minutes=1)
    jobs.tick()  # queued in the afternoon, then the worker is down until 11pm
    world.at("2027-01-13 23:00")
    world.tick()
    assert not world.sent("follow_up")
    world.at("2027-01-14 09:01")
    world.tick()
    assert len(world.sent("follow_up")) == 1


def test_yes_to_a_question_that_arrived_in_the_morning_counts(world):
    world.at("2027-01-12 23:40")
    world.call()
    world.text("What are your hours?", "Where are you?")
    world.at("2027-01-13 09:01")
    world.tick()
    [ask] = world.sent("ask")
    world.text("YES")
    assert world.sql("select wording from consent_event where purpose = 'marketing' and kind = 'express_written'") == [{"wording": ask}]


# ---- Staff and private details ----

def test_text_that_arrives_while_staff_type_is_shown_before_anything_closes(world, browser):
    world.call()
    world.text("Can I speak to the owner?")
    browser.staff(link(world.alerts()[0]))
    world.text("also, I had surgery last week")
    html = browser.submit(action="reply", text="Sure, this is Jo")
    assert "had surgery last week" in html and "Sure, this is Jo" in html  # the new text and their draft
    world.work()
    assert not world.sent("staff") and world.open_handoffs()
    browser.submit(action="reply", text="Sure, this is Jo")
    world.work()
    assert world.sent("staff") == ["Sure, this is Jo"] and not world.open_handoffs()
    assert not world.sql("select 1 from message where body like '%surgery%'")


def test_lead_mentioning_pregnancy_does_not_erase_an_unread_question(world):
    leads.start(world.studio, "Maya", world.me, "", True, "lead form")
    world.work()
    replies.claude_down = True
    world.text("Can you call me about a private class?")
    replies.claude_down = False
    world.text("I'm pregnant")
    bodies = [r["body"] for r in world.sql("select body from message where direction = 'in' order by id")]
    assert bodies[0] == "Can you call me about a private class?" and "pregnant" not in bodies[1]


def test_staff_answer_about_an_injury_stays_out_of_the_sunday_review(world, browser):
    world.call()
    world.text("Can I speak to the owner?")
    browser.staff(link(world.alerts()[0])).submit(action="reply", text="Hi, Jo here")
    world.later(minutes=61)
    world.text("I hurt my back")  # automation is paused, so this goes straight to staff
    browser.staff(link(world.alerts()[-1])).submit(action="reply", text="With a bad back, skip week one")
    world.at("2027-01-17 10:00")
    world.tick()
    [review] = world.sql("select body from message where subject like '%Sunday review'")
    assert "Hi, Jo here" in review["body"] and "bad back" not in review["body"]


def test_stop_in_their_own_words_survives_staff_closing_first(world):
    world.call()
    world.text("Can I speak to the owner?")
    conversation.incoming_text(world.studio, f"SM{next(ids)}", world.me, "please stop texting me")  # the worker is behind
    answer(world, None)
    world.work()
    with db.studio_tx(world.studio.id) as c:
        assert consent.opted_out(c, 1, "sms") == "withdrawal"


def test_later_staff_answers_to_a_health_conversation_stay_private(world):
    world.call()
    world.text("I hurt my back. Can I still join?")
    answer(world, "Yes, come early.")
    world.text("Great. What should I avoid?")
    answer(world, "With your herniated disc, skip the roll-ups.")
    world.at("2027-01-17 10:00")
    world.tick()
    assert "herniated" not in world.sql("select body from message where subject like '%Sunday review'")[0]["body"]
    world.later(days=3)
    assert not world.sql("select 1 from message where body like '%herniated%'")


def test_unanswered_health_text_is_removed_after_a_week(world):
    world.call()
    world.text("I hurt my back. Can I still join?")
    world.later(days=6)
    assert world.sql("select 1 from message where body like '%my back%'")
    world.later(days=2)
    assert not world.sql("select 1 from message where body like '%my back%'")


def test_health_question_after_the_card_went_out_reaches_staff(world):
    new_lead(world)
    world.later(minutes=11)
    world.text("I'm 30 weeks pregnant, is it safe for me?")
    assert "health question" in world.alerts()[-1]
    assert world.sql("select 1 from message where body like '%30 weeks%'")


def test_staff_can_turn_automatic_replies_back_on(world, browser):
    world.call()
    world.text("Can I speak to the owner?")
    browser.staff(link(world.alerts()[0])).submit(action="reply", text="Hi, Jo here")
    browser.submit(action="resume")
    world.text("What are your hours?")
    assert "7am to 8pm" in world.sent("reply")[-1]


def test_sunday_review_is_sent_once_whatever_people_write(world):
    world.call()
    world.text("ME DUELE TODO {x} [y] HOURS?")
    world.at("2027-01-17 10:00")
    for _ in range(3):
        world.later(minutes=1)
    assert world.sql("select status from message where subject like '%Sunday review'") == [{"status": "sent"}]


def test_repeated_call_report_after_stop_promises_nothing(world):
    world.call()
    world.text("STOP")
    assert not world.call(sid="CA-again") and not world.call(sid="CA-again")


# ---- Leads ----

def test_second_inquiry_replaces_the_first_follow_ups(world):
    new_lead(world)
    world.later(days=1, hours=1)
    new_lead(world)
    days(world, 10)
    assert len(world.sent("follow_up")) == 5  # one from the first inquiry, four from the second


def test_booked_on_the_new_card_settles_the_old_one(world):
    new_lead(world)
    world.later(days=1, hours=1)
    new_lead(world)
    leads.mark(world.studio, 2, "booked")
    days(world, 10)
    assert len(world.sent("follow_up")) == 1


def test_follow_ups_stop_once_a_person_is_involved(world):
    new_lead(world)
    world.text("Can I speak to the owner?")
    days(world, 1)
    assert not world.sent("follow_up")


def test_follow_ups_stop_after_staff_dealt_with_them(world):
    new_lead(world)
    world.text("Can I speak to the owner?")
    answer(world, None)
    days(world, 9)
    assert not world.sent("follow_up")


def test_follow_ups_stop_when_the_export_shows_a_booking(world):
    new_lead(world)
    winback.import_csv(world.studio, b"phone,date,type\n4165550199,2027-01-13,booking\n")
    days(world, 9)
    assert not world.sent("follow_up")


def test_question_page_never_claims_answers_it_does_not_have(world, browser):
    leads.start(world.studio, "Maya", "", "maya@example.com", False, "lead form")
    world.work()
    world.later(days=3)
    browser.open(f"/q/{world.sql('select token from contact')[0]['token']}")
    call = re.search(r'value="(2027[^"]*)"', browser.html)[1]
    form = dict(experience="Regular", goal="Strength", times="Evenings", call=call)
    assert "at the time you picked" in browser.submit(**form)
    assert world.sql("select call_slot from lead_card")[0]["call_slot"]
    world.sql("update lead_card set answers = '{}', created_at = created_at - interval '20 days' returning id")
    assert "at the time you picked" not in browser.submit(**form)


def test_call_time_picked_before_midnight_keeps_its_day(world, browser):
    world.at("2027-01-12 23:50")
    leads.start(world.studio, "Maya", world.me, "maya@example.com", False, "lead form")
    browser.open(f"/q/{world.sql('select token from contact')[0]['token']}")
    value = re.search(r'<option(?: value="([^"]*)")?>(tomorrow 12:30pm)</option>', browser.html)
    world.at("2027-01-13 00:05")
    browser.submit(experience="Regular", goal="Strength", times="Evenings", call=value[1] or value[2])
    assert f"{world.studio.local(world.sql('select call_slot from lead_card')[0]['call_slot']):%d %H:%M}" == "13 12:30"


def test_lead_with_a_landline_is_emailed_instead(world, monkeypatch):
    real = providers.send_text

    def landline(studio, to, body):
        if to == world.me:
            raise providers.Rejected("Twilio 30006", 30006)
        return real(studio, to, body)
    monkeypatch.setattr(providers, "send_text", landline)
    leads.start(world.studio, "Maya", world.me, "maya@example.com", True, "lead form")
    world.work()
    for _ in range(10):
        world.later(days=1)
    assert (len(world.sent("lead")), len(world.sent("follow_up"))) == (1, 4)
    assert {r["channel"] for r in world.sql("select channel from message where contact_id is not null and status = 'sent'")} == {"email"}


def test_stop_ends_email_follow_ups_too(world):
    leads.start(world.studio, "Maya", world.me, "maya@example.com", True, "lead form")
    world.text("STOP")
    for _ in range(8):
        world.later(days=1)
    assert not world.sent("follow_up")


# ---- Win-back ----

def test_new_lead_is_not_a_past_member(world):
    new_lead(world, "maya@example.com")
    assert winback.draft(world.studio)["allowed"] == 0


def test_member_who_returned_before_approval_is_left_alone(world):
    winback.import_csv(world.studio, b"email,date,type,amount\na@example.com,2026-06-01,purchase,50\n")
    winback.draft(world.studio)
    world.later(days=5)
    winback.import_csv(world.studio, b"email,date,type,amount\na@example.com,2027-01-15,purchase,150\n")
    winback.approve(world.studio, 1)
    days(world, 14)
    assert not world.sent("offer")


def test_win_back_stops_when_they_text(world):
    winback.import_csv(world.studio, b"email,phone,date,type,amount\na@example.com,4165550199,2026-06-01,purchase,50\n")
    winback.draft(world.studio)
    winback.approve(world.studio, 1)
    world.tick()
    world.text("Thanks!")
    days(world, 14)
    assert len(world.sent("offer")) == 1


# ---- Proof of revenue ----

def test_export_reminder_waits_two_weeks_after_an_upload(world):
    world.call()
    world.later(days=10)
    winback.import_csv(world.studio, b"email,date,type,amount\na@example.com,2027-01-20,purchase,50\n")
    world.later(days=10)
    assert not any("upload your latest" in a for a in world.alerts())
    world.later(days=5)
    assert any("upload your latest" in a for a in world.alerts())


def test_buying_before_we_emailed_is_not_a_win_back(world):
    past_members(world, 2)
    winback.import_csv(world.studio, b"email,date,type,amount\np0@example.com,2027-01-12T14:30:00,purchase,50\n")
    world.later(hours=1)
    winback.import_csv(world.studio, b"email,date,type,amount\np1@example.com,2027-01-13T14:30:00,purchase,50\n")
    world.later(days=2)
    with db.studio_tx(world.studio.id) as c:
        n = report.numbers(c, world.studio, db.now() - timedelta(days=9), db.now())
    assert (n["emailed"], n["emailed_bought"]) == (1, 1)


def test_opting_in_to_texts_keeps_one_record_for_a_past_member(world, browser):
    winback.import_csv(world.studio, b"email,date,type,amount\na@example.com,2026-06-01,purchase,50\n")
    browser.open(f"/t/{world.sql('select token from contact')[0]['token']}").submit(phone=world.me, agree="yes")
    assert world.sql("select email, phone from contact") == [{"email": "a@example.com", "phone": world.me}]


# ---- Wording ----

@pytest.mark.parametrize("broken", ["We close late {booking-link}", "Hours are [hours]"])
def test_answer_that_cannot_be_sent_goes_to_a_person(world, monkeypatch, broken):
    monkeypatch.setattr(replies, "answer", lambda *a: broken)
    world.call()
    world.text("What are your hours?")
    assert world.open_handoffs() and world.alerts()
