"""What happens when the world changes while a message, a page or a question is waiting."""
import re
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app import db, jobs, leads, providers, replies, report, studio as cli, web, winback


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


# ---- Leads ----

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


# ---- Proof of revenue ----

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
