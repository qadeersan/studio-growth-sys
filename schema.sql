-- Safe to run on every deploy. Every Studio-owned table carries studio_id and row-level security.
do $$ begin create role studio_app nologin; exception when duplicate_object then null; end $$;
do $$ begin execute format('grant studio_app to %I', current_user); end $$;

create table if not exists studio (
  id int generated always as identity primary key,
  slug text not null unique,
  settings jsonb not null,
  live boolean not null default false,      -- false: only the Studio's own phones can be messaged
  phone_number text unique,
  twilio_sid text,
  ses_tenant text,
  pin_hash text not null,
  pin_fails int not null default 0,
  pin_locked_until timestamptz,
  created_at timestamptz not null default now()
);

create table if not exists contact (
  id bigint generated always as identity primary key,
  studio_id int not null references studio,
  phone text,
  email text,
  first_name text,
  token text not null unique,               -- for booking, question and unsubscribe links
  paused_until timestamptz,                 -- staff have the conversation until then
  created_at timestamptz not null,
  unique (studio_id, phone),
  unique (studio_id, email),
  check (phone is not null or email is not null)
);

-- Append-only: studio_app may insert and select, never update or delete.
create table if not exists consent_event (
  id bigint generated always as identity primary key,
  studio_id int not null references studio,
  contact_id bigint not null references contact,
  channel text not null check (channel in ('sms', 'email')),
  address text not null,
  kind text not null check (kind in ('express_written', 'express_oral', 'purchase', 'relationship_ended', 'inquiry',
    'inbound_message', 'inbound_call', 'withdrawal', 'complaint', 'number_invalid', 'resubscribe')),
  purpose text not null check (purpose in ('service', 'marketing', 'all')),
  occurred_at timestamptz not null,
  recorded_at timestamptz not null,
  source text not null,
  wording text,
  unique (contact_id, channel, kind, purpose, occurred_at)
);

create table if not exists activity (
  id bigint generated always as identity primary key,
  studio_id int not null references studio,
  contact_id bigint references contact,     -- null: a call with a hidden number
  type text not null check (type in ('missed_call', 'inquiry', 'booking_click', 'purchase', 'booking', 'visit', 'membership_end')),
  at timestamptz not null,
  item text not null default '',
  amount numeric,
  external_id text unique,
  source text not null,
  recorded_at timestamptz not null,
  unique (contact_id, type, at, item)
);

create table if not exists message (
  id bigint generated always as identity primary key,
  studio_id int not null references studio,
  contact_id bigint references contact,     -- null: sent to Studio staff or the operator
  direction text not null check (direction in ('in', 'out')),
  channel text not null check (channel in ('sms', 'email')),
  kind text not null,
  address text not null,
  subject text,
  body text not null,
  status text not null check (status in ('received', 'queued', 'sending', 'sent', 'delivered', 'failed', 'unknown', 'blocked')),
  reason text,
  provider_id text unique,
  dedupe_key text,
  consent_event_id bigint references consent_event,
  health boolean default false,             -- null: not sorted yet, so treated as health until proven otherwise
  send_after timestamptz,
  processed_at timestamptz,
  created_at timestamptz not null,
  sent_at timestamptz,
  unique (studio_id, dedupe_key)
);
create index if not exists message_contact on message (contact_id, id);
create index if not exists message_open on message (status, send_after) where status in ('queued', 'sending');
create index if not exists message_inbox on message (created_at) where direction = 'in' and processed_at is null;
create index if not exists message_health on message (created_at) where health is distinct from false;

create table if not exists handoff (
  id bigint generated always as identity primary key,
  studio_id int not null references studio,
  contact_id bigint not null references contact,
  reason text not null,
  opened_at timestamptz not null,
  alert_at timestamptz not null,            -- when staff were told: at once, or 9am
  reminded_at timestamptz,
  closed_at timestamptz
);
create unique index if not exists handoff_one_open on handoff (contact_id) where closed_at is null;

create table if not exists lead_card (
  id bigint generated always as identity primary key,
  studio_id int not null references studio,
  contact_id bigint not null references contact,
  answers jsonb not null default '{}',
  slots jsonb not null default '[]',        -- the call times offered, so "2" keeps its meaning
  health_flag boolean not null default false,
  call_slot timestamptz,
  created_at timestamptz not null,
  last_activity_at timestamptz not null,
  sent_at timestamptz,
  reminders int not null default 0,
  reminded_at timestamptz,
  called_at timestamptz,
  booked_at timestamptz,
  follow_ups int not null default 0,
  follow_up_at timestamptz
);
create index if not exists lead_card_contact on lead_card (contact_id, id);

create table if not exists staff_link (
  token text primary key,
  studio_id int not null references studio,
  kind text not null check (kind in ('handoff', 'card', 'upload', 'campaign')),
  ref_id bigint,
  expires_at timestamptz not null
);

create table if not exists campaign (
  id bigint generated always as identity primary key,
  studio_id int not null references studio,
  emails jsonb not null,                    -- frozen copy of what the Studio approved
  created_at timestamptz not null,
  approved_at timestamptz,
  paused_reason text
);

create table if not exists recipient (
  id bigint generated always as identity primary key,
  studio_id int not null references studio,
  campaign_id bigint not null references campaign,
  contact_id bigint not null references contact,
  basis text not null,
  held_back boolean not null default false,
  step int not null default 0,
  next_at timestamptz,
  stopped text,
  unique (campaign_id, contact_id)
);

-- What a message is for. Reports and checks read these; dedupe_key only stops a second send.
alter table message add column if not exists reply_to bigint references message;
alter table message add column if not exists handoff_id bigint references handoff;
alter table message add column if not exists lead_card_id bigint references lead_card;
alter table message add column if not exists campaign_id bigint references campaign;
create index if not exists message_reply_to on message (reply_to);
create index if not exists message_campaign on message (campaign_id, contact_id);

do $$ declare t text; begin
  foreach t in array array['contact', 'consent_event', 'activity', 'message', 'handoff', 'lead_card', 'staff_link', 'campaign', 'recipient'] loop
    execute format('alter table %I enable row level security', t);
    execute format('drop policy if exists one_studio on %I', t);
    execute format('create policy one_studio on %I to studio_app using (studio_id = current_setting(''app.studio_id'')::int)', t);
    execute format('grant select, insert, update on %I to studio_app', t);
  end loop;
  revoke update on consent_event from studio_app;
end $$;
