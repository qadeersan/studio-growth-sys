# Studio Growth System

Pilates instructors can't answer the phone while they teach. This texts the caller back, answers with sentences the Studio approved, and passes everything else to a person. Then it counts the bookings and sales that followed.

Claude sorts each message. It never writes what people receive, so it can't invent a price.

![The demo at 11:40pm. Six messages hang on a reformer's spring bar: three sent, two held until 9am, one offer blocked.](docs/demo.png)

Every message hangs on a reformer spring. Sent springs rest, held ones stretch, and blocked ones come unhooked.

**Status.** The whole system runs locally with 107 tests. It is not live with a Studio yet.

## Try it

```sh
make demo
```

Open http://localhost:8000. You need [uv](https://docs.astral.sh/uv/) and either Postgres 15+ or Docker. No keys needed: nothing reaches a real phone. Set `ANTHROPIC_API_KEY` to sort messages with Claude instead of the keyword stand-in.

## How it works

```mermaid
flowchart LR
  call([Missed call]) --> web
  lead([Lead form]) --> web
  text([Text]) --> web
  web[Web: save and queue] --> pg[(Postgres: data, consent, jobs)]
  pg --> worker[Worker]
  worker -- "which topics?" --> claude[Claude Haiku 5.5]
  claude -- "fixed choices only" --> worker
  worker --> gate{Send gate}
  gate -- allowed --> person([Caller or Lead])
  gate -- needs a person --> staff([Studio staff])
  gate -- no consent --> blocked([Blocked and logged])
```

- **Claude never writes what people receive.** It sorts each text into the Studio's own topics. Replies are sentences the Studio approved, so it cannot invent a price.
- **One gate sends everything.** It checks STOP, consent, unfinished drafts, duplicates and quiet hours, then checks again as the message leaves. If the person booked or replied while it waited, it is dropped.
- **Consent is an append-only ledger.** What may be sent is worked out from dated proof under Canadian rules. No proof means no send.
- **Studios are kept apart by the database**, with row-level security on every Studio-owned table.
- **The report counts honestly.** Only first-time buyers count as new revenue, and large win-back lists keep a comparison group.

[Every edge case, and the known limits](docs/edge-cases.md)

## Add a Studio

1. `cp studios/_template.yaml studios/your-studio.yaml` and fill it in.
2. `make studio slug=your-studio` checks the file and prints the staff PIN.
3. `uv run --env-file .env python -m app.studio provision your-studio --yes` buys the number, sets up Twilio and email, and prints the DNS records, the website embed and the next steps.
4. The owner calls the Studio from an alert phone and lets it ring.
5. `make doctor slug=your-studio` shows what is left. Then run the command in step 3 with `live your-studio` to switch it on.

Booking software needs no integration: the Studio uploads a CSV, and `export_columns` maps unusual headers. `uv run python -m app.studio` lists every command, including switching a Studio off and exporting its data.

## Run it for real

1. `cp .env.example .env` and paste in your keys. Each one says where to find it.
2. `make web` and, in a second terminal, `make worker`. For Twilio to reach your machine, `PUBLIC_URL` must be a public https address.
3. To deploy on Fly.io, follow the first line of `fly.toml`. The database user must be allowed to create a role.

`make test` runs the suite against real Postgres and the real job queue.

## Where things are

| File | Job |
|---|---|
| `app/gate.py` | The only code that sends |
| `app/consent.py` | What may be sent to whom |
| `app/conversation.py` | Missed calls and texts |
| `app/handoff.py` | Conversations waiting for a person, and removing health details |
| `app/leads.py` | Four questions, Lead card, follow-ups |
| `app/replies.py` | The Claude call |
| `app/winback.py` | Export import and win-back emails |
| `app/report.py` | Owner report and Sunday review |
| `app/settings.py` | Everything that differs between Studios |
| `app/providers.py` | Twilio and Amazon SES |
