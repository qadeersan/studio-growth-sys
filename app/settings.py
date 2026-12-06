"""One Studio = one YAML file in `studios/`. This is everything that differs between Studios."""
import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, HttpUrl, model_validator

from . import db


def e164(raw: str | None) -> str | None:
    """A Canadian or US number as +1XXXXXXXXXX, or None."""
    digits = re.sub(r"\D", "", raw or "")
    digits = digits[1:] if len(digits) == 11 and digits[0] == "1" else digits
    return f"+1{digits}" if re.fullmatch(r"[2-9]\d{2}[2-9]\d{6}", digits) else None


def _phone(raw: str) -> str:
    if not (number := e164(_finished(raw))):
        raise ValueError(f"{raw!r} is not a Canadian or US phone number")
    return number


GAP = re.compile(r"\[.*?\]|\{.*?\}|\bTODO\b")  # the gate refuses these too


def _finished(text: str) -> str:
    if GAP.search(text):
        raise ValueError(f"still has a gap to fill: {text!r}")
    return text


def _answer(text: str) -> str:
    _finished(text.replace("{booking_link}", ""))
    return text


def _timezone(raw: str) -> str:
    try:
        return ZoneInfo(raw).key
    except (KeyError, ValueError):
        raise ValueError(f"{raw!r} is not a time zone; use one like America/Toronto") from None


Phone = Annotated[str, AfterValidator(_phone)]
Address = Annotated[str, Field(pattern=r"^[^@\s\[\]]+@[^@\s\[\]]+\.[a-z]{2,}$")]
Sentence = Annotated[str, Field(min_length=3, max_length=300), AfterValidator(_finished)]
Answer = Annotated[str, Field(min_length=3, max_length=300), AfterValidator(_answer)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")  # a typo in a settings file is an error, never ignored


class Topic(Strict):
    about: str                                       # tells Claude when the topic applies
    answers: list[Answer]   = Field(min_length=1)    # the only facts the system may state


class Email(Strict):
    day: int = Field(ge=0, le=30)
    subject: Sentence
    body: Annotated[str, AfterValidator(_finished)]


class Offerings(Strict):
    missed_call: bool = True
    lead_follow_up: bool = True
    win_back: bool = False


class Settings(Strict):
    name: Annotated[str, Field(min_length=2, max_length=40), AfterValidator(_finished)]
    slug: str = Field(pattern=r"^[a-z0-9-]{2,40}$")
    country: Literal["CA"] = "CA"
    province: Literal["ON", "BC", "AB", "MB", "SK", "NS", "NB", "NL", "PE", "YT", "NT", "NU"]  # Quebec needs French first
    timezone: Annotated[str, AfterValidator(_timezone)]
    mailing_address: Sentence
    public_phone: Phone                              # the line that forwards missed calls
    booking_url: HttpUrl
    email_from: Address
    owner_email: Address
    alert_phones: list[Phone] = Field(min_length=1, max_length=5)
    alert_hours: tuple[time, time] = (time(9), time(21))
    call_times: list[time] = Field(min_length=1)     # when someone can phone a Lead
    call_days: list[Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]] = ["mon", "tue", "wed", "thu", "fri"]
    offerings: Offerings = Offerings()
    safe_topics: dict[Annotated[str, Field(pattern=r"^[a-z_]{2,30}$")], Topic]
    follow_ups: list[Sentence] = Field(min_length=4, max_length=4)
    win_back_emails: list[Email] = Field(default=[], max_length=5)
    hourly_cap: int = 60                             # new people texted an hour, so a bot cannot run up a bill
    export_columns: dict[str, str] = {}              # our name -> the Studio software's column header
    export_date_format: str | None = None            # for example "%m/%d/%Y"; ISO dates need nothing

    @model_validator(mode="after")
    def consistent(self):
        if self.public_phone in self.alert_phones:
            raise ValueError("alert_phones cannot include public_phone: alerts would go to the line nobody answers")
        if reserved := {"thanks", "other"} & self.safe_topics.keys():
            raise ValueError(f"safe_topics cannot use the reserved names {sorted(reserved)}")
        if self.alert_hours[0] >= self.alert_hours[1]:
            raise ValueError("alert_hours must start before they end")
        if self.offerings.win_back and not self.win_back_emails:
            raise ValueError("win_back needs win_back_emails")
        return self


@dataclass
class Studio:
    id: int
    live: bool
    phone_number: str | None
    twilio_sid: str | None
    ses_tenant: str | None
    pin_hash: str
    cfg: Settings

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.cfg.timezone)

    def local(self, at: datetime | None = None) -> datetime:
        return (at or db.now()).astimezone(self.tz)

    def is_staff(self, address: str) -> bool:
        return address in self.cfg.alert_phones or address == self.cfg.owner_email

    def next_morning(self) -> datetime:
        return datetime.combine(self.local().date() + timedelta(days=1), self.cfg.alert_hours[0], self.tz)


def get_studio(**where) -> Studio | None:
    (column, value), = where.items()
    with db.system_tx() as c:
        row = c.execute(f"select * from studio where {column} = %s", (value,)).fetchone()  # column is a keyword in our code
    return row and Studio(row["id"], row["live"], row["phone_number"], row["twilio_sid"], row["ses_tenant"],
                          row["pin_hash"], Settings.model_validate(row["settings"]))
