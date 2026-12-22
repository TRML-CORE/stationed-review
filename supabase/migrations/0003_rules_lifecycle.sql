-- Learned rule lifecycle metadata and transition audit log. Idempotent: safe to run again.

alter table stationed_review.rules add column if not exists status_reason text;
alter table stationed_review.rules add column if not exists evidence_prs integer[] not null default '{}';
alter table stationed_review.rules add column if not exists feedback_ids text[] not null default '{}';
alter table stationed_review.rules add column if not exists activated_at timestamptz;

create table if not exists stationed_review.rule_transitions (
  id bigint generated always as identity primary key,
  rule_id bigint not null references stationed_review.rules (id) on delete cascade,
  from_status text check (from_status in ('candidate', 'active', 'disabled')),
  to_status text not null check (to_status in ('candidate', 'active', 'disabled')),
  reason text not null,
  actor text not null default 'learn',
  created_at timestamptz not null default now()
);
create index if not exists rule_transitions_rule on stationed_review.rule_transitions (rule_id, created_at desc);

alter table stationed_review.rule_transitions enable row level security;
revoke all on table stationed_review.rule_transitions from public, anon, authenticated;
grant select, insert, update, delete on table stationed_review.rule_transitions to service_role;
grant usage, select on all sequences in schema stationed_review to service_role;

notify pgrst, 'reload schema';
