"""Finding people, and the links sent to them and to staff."""
import re
import secrets
from datetime import timedelta

from . import config, db
from .settings import Studio


def clean_name(raw: str | None) -> str | None:
    """First name only. Anything odd is dropped, so nobody can use the name box to text a stranger an advert."""
    name = (raw or "").strip().split(" ")[0]
    return name[:1].upper() + name[1:] if re.fullmatch(r"[^\W\d_]([^\W\d_]|['’-]){0,19}", name) else None


def clean_email(raw: str | None) -> str | None:
    email = (raw or "").strip().lower()
    return email if re.fullmatch(r"[^@\s<>,;]+@[^@\s<>,;]+\.[a-z]{2,}", email) and len(email) < 255 else None


def find_contact(c, studio: Studio, phone: str | None = None, email: str | None = None, name: str | None = None) -> dict:
    """Phone decides who it is, then email. Two existing people are never merged by guesswork."""
    find = "select * from contact where phone = %s or email = %s order by phone is not distinct from %s::text desc limit 1"
    contact = c.execute(find, (phone, email, phone)).fetchone()
    if not contact or (phone and contact["phone"] not in (None, phone)):
        # A different phone with a known email (a shared family inbox) is a new person without that email.
        c.execute("insert into contact (studio_id, phone, email, first_name, token, created_at) values (%s, %s, %s, %s, %s, %s) on conflict do nothing",
                  (studio.id, phone, None if contact else email, clean_name(name), secrets.token_urlsafe(9), db.now()))
        return c.execute(find, (phone, None if contact else email, phone)).fetchone()
    return c.execute("""
        update contact t set phone = coalesce(phone, %s), first_name = coalesce(first_name, %s),
          email = coalesce(email, (select %s::text where not exists (select 1 from contact o where o.email = %s)))
        where id = %s returning *""", (phone, clean_name(name), email, email, contact["id"])).fetchone()


def booking_link(contact: dict) -> str:
    return f"{config.PUBLIC_URL}/b/{contact['token']}"


def staff_link(c, studio: Studio, kind: str, ref_id: int | None = None, days: int = 3) -> str:
    """An expiring link. The page behind it also asks for the Studio PIN, once per phone."""
    token = secrets.token_urlsafe(12)
    c.execute("insert into staff_link values (%s, %s, %s, %s, %s)", (token, studio.id, kind, ref_id, db.now() + timedelta(days=days)))
    return f"{config.PUBLIC_URL}/s/{token}"
