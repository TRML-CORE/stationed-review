-- Rule citations on findings and per-rule contradiction links for learned-rule rollback. Safe to run twice.
alter table stationed_review.findings add column if not exists rule_ids text[] not null default '{}';
alter table stationed_review.rules add column if not exists contradict_ids text[] not null default '{}';

notify pgrst, 'reload schema';
