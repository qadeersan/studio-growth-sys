"""Add and run Studios from the command line. Nothing here needs code changes.

  python -m app.studio apply studios/<slug>.yaml   check the file, then create or update the Studio
  python -m app.studio provision <slug> --yes      buy its phone number and set up Twilio and SES (costs money)
  python -m app.studio doctor <slug>               show what still blocks going live
  python -m app.studio live <slug>                 switch on, once doctor passes
  python -m app.studio off <slug>                  switch off: only the Studio's own phones can be messaged
  python -m app.studio pin <slug>                  set a new staff PIN and sign every phone out
  python -m app.studio import <slug> <file.csv>    load an export
  python -m app.studio winback <slug>              draft a win-back list for the Studio to approve
  python -m app.studio report <slug> [days]        print the Owner report
  python -m app.studio export <slug>               write everything we hold to exports/<slug>/
"""
import csv
import json
import re
import secrets
import sys
from datetime import timedelta
from pathlib import Path

import yaml
from pydantic import ValidationError

from . import config, db, providers, replies, report, winback
from .settings import Settings, Studio, get_studio
from .web import hash_pin


def new_pin(slug: str) -> str:
    pin = f"{secrets.randbelow(10**6):06}"
    with db.system_tx() as c:
        c.execute("update studio set pin_hash = %s, pin_fails = 0, pin_locked_until = null where slug = %s", (hash_pin(pin, secrets.token_hex(8)), slug))
    return pin


def load(path: str) -> Settings:
    # Plain strings only: normal YAML reads the province ON as true and 17:30 as 1050.
    return Settings.model_validate(yaml.load(Path(path).read_text(), yaml.BaseLoader))


def apply(path: str) -> Studio:
    cfg = load(path)
    with db.system_tx() as c:
        new = c.execute("""insert into studio (slug, settings, pin_hash) values (%s, %s, '$') on conflict (slug)
                           do update set settings = excluded.settings returning pin_hash = '$' new""", (cfg.slug, cfg.model_dump_json())).fetchone()["new"]
    print(f"{cfg.name}: settings saved")
    if new:
        print(f"Staff PIN: {new_pin(cfg.slug)} (shown once; tell the owner)")
    return get_studio(slug=cfg.slug)


def provision(studio: Studio):
    """Safe to run again: each step looks for what already exists and is saved before the next."""
    def save(**values):
        (column, value), = values.items()
        setattr(studio, column, value)
        with db.system_tx() as c:
            c.execute(f"update studio set {column} = %s where id = %s", (value, studio.id))

    if not studio.twilio_sid:
        name = f"studio-{studio.cfg.slug}"
        accounts = providers.twilio().api.accounts
        found = accounts.list(friendly_name=name, status="active", limit=1)
        save(twilio_sid=(found[0] if found else accounts.create(friendly_name=name)).sid)
    client = providers.twilio(studio.twilio_sid)
    owned = client.incoming_phone_numbers.list(limit=1)
    hooks = {"voice_url": f"{config.PUBLIC_URL}/twilio/voice", "sms_url": f"{config.PUBLIC_URL}/twilio/sms"}
    if config.TWILIO_VOICE_FALLBACK_URL:
        hooks["voice_fallback_url"] = config.TWILIO_VOICE_FALLBACK_URL
    if owned:
        owned[0].update(**hooks)
    else:
        choice = client.available_phone_numbers("CA").toll_free.list(sms_enabled=True, voice_enabled=True, limit=1)[0]
        owned = [client.incoming_phone_numbers.create(phone_number=choice.phone_number, **hooks)]
    save(phone_number=owned[0].phone_number)
    print(f"Phone number: {studio.phone_number}")

    ses, tenant, domain = providers.ses(), f"studio-{studio.cfg.slug}", studio.cfg.email_from.split("@")[1]
    def once(call, **args):
        try:
            return call(**args)
        except ses.exceptions.AlreadyExistsException:
            return None
    once(ses.create_email_identity, EmailIdentity=domain)
    once(ses.create_configuration_set, ConfigurationSetName=tenant)
    once(ses.create_configuration_set_event_destination, ConfigurationSetName=tenant, EventDestinationName="app", EventDestination={
        "Enabled": True, "MatchingEventTypes": ["DELIVERY", "BOUNCE", "COMPLAINT"], "SnsDestination": {"TopicArn": config.SES_SNS_TOPIC_ARN}})
    once(ses.create_tenant, TenantName=tenant)
    account = config.SES_SNS_TOPIC_ARN.split(":")[4]
    for resource in (f"identity/{domain}", f"configuration-set/{tenant}"):
        once(ses.create_tenant_resource_association, TenantName=tenant, ResourceArn=f"arn:aws:ses:{config.AWS_REGION}:{account}:{resource}")
    save(ses_tenant=tenant)
    print(f"\nAdd these DNS records for {domain}:")
    for token in ses.get_email_identity(EmailIdentity=domain)["DkimAttributes"]["Tokens"]:
        print(f"  CNAME  {token}._domainkey.{domain}  ->  {token}.dkim.amazonses.com")
    print(f"""
Then:
  1. Submit toll-free verification in the Twilio console. Opt-in page: {config.PUBLIC_URL}/l/{studio.cfg.slug}
     Privacy and terms: {config.PUBLIC_URL}/i/{studio.cfg.slug}
  2. On the Studio's phone line, forward busy and unanswered calls to {studio.phone_number}
  3. Put this on the Studio's website:
     <iframe src="{config.PUBLIC_URL}/l/{studio.cfg.slug}" title="Contact {studio.cfg.name}" style="width:100%;height:620px;border:0"></iframe>
  4. Run: python -m app.studio doctor {studio.cfg.slug}""")


def doctor(studio: Studio) -> bool:
    """Everything that has to be true before real people are messaged."""
    def ask(check):
        try:
            return bool(check())
        except Exception as e:
            print(f"       ({type(e).__name__}: {e})")
            return False

    def forwarded():
        with db.studio_tx(studio.id) as c:
            return c.execute("select 1 from activity a join contact t on t.id = a.contact_id where a.type = 'missed_call'").fetchone()

    def test_text():
        with db.studio_tx(studio.id) as c:
            return c.execute("select 1 from message where kind = 'first_text' and status = 'delivered'").fetchone()

    def verified():
        [number] = providers.twilio(studio.twilio_sid).incoming_phone_numbers.list(phone_number=studio.phone_number, limit=1)
        found = providers.twilio().messaging.v1.tollfree_verifications.list(tollfree_phone_number_sid=number.sid, include_sub_accounts=True, limit=20)
        return any(v.status == "TWILIO_APPROVED" for v in found)

    domain = studio.cfg.email_from.split("@")[1]
    checks = [
        ("All keys are in .env", lambda: not config.missing()),
        ("Public address uses https", lambda: config.PUBLIC_URL.startswith("https://")),
        ("Phone number bought", lambda: studio.phone_number and studio.twilio_sid),
        ("Toll-free number verified by Twilio", verified),
        ("Email domain verified by Amazon", lambda: providers.ses().get_email_identity(EmailIdentity=domain)["VerifiedForSendingStatus"]),
        ("Claude sorts a test message", lambda: replies.sort_message(studio, "Thanks!")),
        ("A forwarded test call arrived with the caller's number (call the Studio from an alert phone and let it ring)", forwarded),
        ("That test call's text was delivered", test_text),
    ]
    results = [ask(check) for _, check in checks]
    for (name, _), ok in zip(checks, results):
        print(f"{'  ok ' if ok else ' TODO'}  {name}")
    return all(results)


def set_live(studio: Studio, live: bool):
    if live and not doctor(studio):
        raise SystemExit("Not switched on. Fix the TODO lines first.")
    with db.system_tx() as c:
        c.execute("update studio set live = %s where id = %s", (live, studio.id))
    print(f"{studio.cfg.name} is {'LIVE' if live else 'off'}")


def cell(value):
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    # A text starting with "=" would run as a formula when the owner opens the file in Excel.
    return f"'{value}" if isinstance(value, str) and re.match(r"[=@-]|\+(?!\d)", value) else value


def export(studio: Studio):
    folder = Path("exports") / studio.cfg.slug
    folder.mkdir(parents=True, exist_ok=True)
    with db.studio_tx(studio.id) as c:
        for table in ("contact", "consent_event", "activity", "message", "lead_card"):
            rows = c.execute(f"select * from {table} order by id")
            with open(folder / f"{table}.csv", "w", newline="") as f:
                out = csv.DictWriter(f, [d.name for d in rows.description])
                out.writeheader()
                out.writerows({k: cell(v) for k, v in row.items()} for row in rows)
    print(f"Written to {folder}/")


def main(args: list[str]):
    if len(args) < 2:
        raise SystemExit(__doc__)
    command, target, *rest = args
    if command == "apply":
        try:
            return apply(target)
        except ValidationError as e:
            raise SystemExit("\n".join([f"{target} needs fixing:"] + [f"  {'.'.join(map(str, x['loc'])) or 'file'}: {x['msg']}" for x in e.errors()]))
    if not (studio := get_studio(slug=target)):
        raise SystemExit(f"No Studio called {target!r}. Run apply first.")
    if command == "provision":
        if rest != ["--yes"]:
            raise SystemExit("This buys a toll-free number (about US$2.15 a month). Add --yes to go ahead.")
        provision(studio)
    elif command == "doctor":
        doctor(studio)
    elif command in ("live", "off"):
        set_live(studio, command == "live")
    elif command == "pin":
        print(f"New staff PIN: {new_pin(target)}")
    elif command == "import" and rest:
        result = winback.import_csv(studio, Path(rest[0]).read_bytes())
        print(f"{result['people']} people, {result['events']} new events, {result['opted_out']} opted out, {len(result['skipped'])} rows skipped", *result["skipped"][:20], sep="\n  ")
    elif command == "winback":
        print(winback.draft(studio))
    elif command == "report":
        print(report.text(studio, db.now() - timedelta(days=int(rest[0]) if rest else 30), db.now()))
    elif command == "export":
        export(studio)
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
