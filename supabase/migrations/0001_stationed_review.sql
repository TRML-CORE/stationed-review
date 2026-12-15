-- Stationed Review data store. Idempotent: safe to run again. Touches only schema stationed_review.
create schema if not exists stationed_review;

create table if not exists stationed_review.reviews (
  id bigint generated always as identity primary key,
  run_id text not null unique,
  repo text not null,
  pr integer not null,
  head_sha text,
  base_ref text,
  status text not null check (status in ('posted', 'failed', 'ignored', 'superseded', 'off', 'duplicate')),
  mode text,
  effort text,
  model text,
  duration_s numeric,
  cost_usd numeric,
  diff_lines integer,
  files integer,
  counts jsonb not null default '{}'::jsonb,
  error text,
  engine_version text,
  started_at timestamptz not null,
  finished_at timestamptz not null default now()
);
create index if not exists reviews_repo_started on stationed_review.reviews (repo, started_at desc);
create index if not exists reviews_repo_pr on stationed_review.reviews (repo, pr);

create table if not exists stationed_review.prs (
  repo text not null,
  pr integer not null,
  state text not null default 'open' check (state in ('open', 'merged', 'closed')),
  head_sha text,
  merged_at timestamptz,
  last_review_at timestamptz,
  synced_at timestamptz,
  primary key (repo, pr)
);

create table if not exists stationed_review.findings (
  id bigint generated always as identity primary key,
  fp text not null,
  review_id bigint references stationed_review.reviews (id) on delete set null,
  repo text not null,
  pr integer not null,
  head_sha text,
  file text not null,
  start_line integer,
  end_line integer,
  category text,
  severity text,
  title text,
  anchor text,
  confidence numeric,
  lens text,
  verdict text check (verdict in ('confirmed', 'refuted', 'unclear')),
  verified_method text check (verified_method in ('ran', 'traced')),
  posted boolean not null default false,
  inline boolean,
  devin_duplicate boolean not null default false,
  comment_id bigint,
  thread_resolved boolean,
  state text check (state in ('open', 'fixed', 'obsolete', 'dismissed')),
  resolved_at timestamptz,
  outcome text check (outcome in ('fixed', 'ignored', 'dismissed', 'obsolete', 'pr_closed')),
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  unique (repo, pr, fp)
);
create index if not exists findings_review on stationed_review.findings (review_id);
create index if not exists findings_repo_outcome on stationed_review.findings (repo, outcome);

create table if not exists stationed_review.devin_findings (
  id bigint generated always as identity primary key,
  repo text not null,
  pr integer not null,
  head_sha text,
  file text,
  start_line integer,
  end_line integer,
  title text,
  severity text check (severity in ('severe', 'non_severe', 'informational')),
  comment_id bigint not null unique,
  thread_resolved boolean,
  outdated boolean,
  resolved_at timestamptz,
  outcome text check (outcome in ('fixed', 'ignored', 'dismissed', 'pr_closed')),
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);
create index if not exists devin_findings_repo_pr on stationed_review.devin_findings (repo, pr);

create table if not exists stationed_review.feedback (
  id bigint generated always as identity primary key,
  external_id text not null unique,
  repo text not null,
  pr integer not null,
  source text not null check (source in ('stationed', 'devin', 'human')),
  fp text,
  comment_id bigint,
  kind text not null check (kind in ('reaction', 'reply', 'resolve', 'human_comment')),
  sentiment text check (sentiment in ('positive', 'negative', 'neutral')),
  author text,
  body text,
  created_at timestamptz not null default now()
);
create index if not exists feedback_repo_pr on stationed_review.feedback (repo, pr);
create index if not exists feedback_fp on stationed_review.feedback (fp);

create table if not exists stationed_review.rules (
  id bigint generated always as identity primary key,
  repo text not null default '*',
  text text not null,
  status text not null default 'candidate' check (status in ('candidate', 'active', 'disabled')),
  evidence_for integer not null default 0,
  evidence_against integer not null default 0,
  created_by text,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);
create index if not exists rules_repo_status on stationed_review.rules (repo, status);

create table if not exists stationed_review.signals (
  id bigint generated always as identity primary key,
  detector text not null,
  repo text,
  pr integer,
  payload jsonb not null default '{}'::jsonb,
  dedupe_key text not null unique,
  created_at timestamptz not null default now(),
  resolved boolean not null default false
);
create index if not exists signals_open on stationed_review.signals (repo, created_at desc) where not resolved;

-- No anon/authenticated access: RLS on with no policies; only service_role (bypasses RLS) and postgres.
alter table stationed_review.reviews enable row level security;
alter table stationed_review.prs enable row level security;
alter table stationed_review.findings enable row level security;
alter table stationed_review.devin_findings enable row level security;
alter table stationed_review.feedback enable row level security;
alter table stationed_review.rules enable row level security;
alter table stationed_review.signals enable row level security;

revoke all on schema stationed_review from public, anon, authenticated;
revoke all on all tables in schema stationed_review from public, anon, authenticated;
revoke all on all sequences in schema stationed_review from public, anon, authenticated;
alter default privileges in schema stationed_review revoke all on tables from public, anon, authenticated;
alter default privileges in schema stationed_review revoke all on sequences from public, anon, authenticated;
alter default privileges in schema stationed_review revoke execute on functions from public, anon, authenticated;
grant usage on schema stationed_review to service_role;
grant select, insert, update, delete on all tables in schema stationed_review to service_role;
grant usage, select on all sequences in schema stationed_review to service_role;

notify pgrst, 'reload schema';
