-- Deterministic detectors and the per-repo summary. Idempotent (create or replace).

create or replace function stationed_review.run_detectors(
  large_diff integer default 200,
  cost_factor numeric default 2,
  baseline_days integer default 14,
  min_baseline integer default 5,
  traced_max numeric default 0.5,
  traced_window integer default 20,
  traced_min integer default 5,
  dup_max numeric default 0.5,
  dup_window integer default 20,
  dup_min integer default 5
) returns setof stationed_review.signals
language sql
set search_path = ''
as $$
with
failed as (
  insert into stationed_review.signals (detector, repo, pr, payload, dedupe_key)
  select 'review_failed', r.repo, r.pr,
         jsonb_build_object('run_id', r.run_id, 'head_sha', r.head_sha, 'error', left(r.error, 300)),
         'review_failed:' || r.run_id
  from stationed_review.reviews r where r.status = 'failed'
  on conflict (dedupe_key) do nothing returning *),
nothing as (
  insert into stationed_review.signals (detector, repo, pr, payload, dedupe_key)
  select 'nothing_to_review_large_diff', r.repo, r.pr,
         jsonb_build_object('run_id', r.run_id, 'head_sha', r.head_sha, 'diff_lines', r.diff_lines),
         'nothing_to_review_large_diff:' || r.run_id
  from stationed_review.reviews r where r.status = 'ignored' and r.diff_lines > large_diff
  on conflict (dedupe_key) do nothing returning *),
sr_open as (
  insert into stationed_review.signals (detector, repo, pr, payload, dedupe_key)
  select 'stationed_open_at_merge', f.repo, f.pr,
         jsonb_build_object('fp', f.fp, 'file', f.file, 'line', f.start_line, 'severity', f.severity, 'title', left(f.title, 200)),
         'stationed_open_at_merge:' || f.id
  from stationed_review.findings f where f.posted and f.outcome = 'ignored'
  on conflict (dedupe_key) do nothing returning *),
devin_open as (
  insert into stationed_review.signals (detector, repo, pr, payload, dedupe_key)
  select 'devin_severe_open_at_merge', d.repo, d.pr,
         jsonb_build_object('comment_id', d.comment_id, 'file', d.file, 'line', d.start_line, 'title', left(d.title, 200)),
         'devin_severe_open_at_merge:' || d.comment_id
  from stationed_review.devin_findings d where d.severity = 'severe' and d.outcome = 'ignored'
  on conflict (dedupe_key) do nothing returning *),
recent as (
  select r.*, m.med_cost, m.med_dur
  from stationed_review.reviews r
  join lateral (
    select percentile_cont(0.5) within group (order by b.cost_usd) as med_cost,
           percentile_cont(0.5) within group (order by b.duration_s) as med_dur, count(*) as n
    from stationed_review.reviews b
    where b.repo = r.repo and b.status = 'posted' and b.id <> r.id
      and b.started_at >= r.started_at - make_interval(days => baseline_days) and b.started_at < r.started_at
  ) m on m.n >= min_baseline
  where r.status = 'posted' and r.started_at > now() - make_interval(days => baseline_days)),
cost as (
  insert into stationed_review.signals (detector, repo, pr, payload, dedupe_key)
  select 'cost_outlier', r.repo, r.pr,
         jsonb_build_object('run_id', r.run_id, 'cost_usd', r.cost_usd, 'median_usd', r.med_cost),
         'cost_outlier:' || r.run_id
  from recent r where r.cost_usd > cost_factor * r.med_cost
  on conflict (dedupe_key) do nothing returning *),
duration as (
  insert into stationed_review.signals (detector, repo, pr, payload, dedupe_key)
  select 'duration_outlier', r.repo, r.pr,
         jsonb_build_object('run_id', r.run_id, 'duration_s', r.duration_s, 'median_s', r.med_dur),
         'duration_outlier:' || r.run_id
  from recent r where r.duration_s > cost_factor * r.med_dur
  on conflict (dedupe_key) do nothing returning *),
ranked as (
  select r.id, r.repo, row_number() over (partition by r.repo order by r.started_at desc) as rn
  from stationed_review.reviews r where r.status = 'posted'),
traced as (
  select k.repo, count(*) filter (where f.verified_method = 'traced') as traced, count(*) as verified
  from ranked k join stationed_review.findings f on f.review_id = k.id
  where k.rn <= traced_window and f.verified_method in ('ran', 'traced')
  group by k.repo),
traced_sig as (
  insert into stationed_review.signals (detector, repo, pr, payload, dedupe_key)
  select 'verifier_traced_rate', t.repo, null,
         jsonb_build_object('traced', t.traced, 'verified', t.verified, 'rate', round(t.traced::numeric / t.verified, 3),
                            'window_reviews', traced_window),
         'verifier_traced_rate:' || t.repo || ':' || current_date
  from traced t where t.verified >= traced_min and t.traced::numeric / t.verified > traced_max
  on conflict (dedupe_key) do nothing returning *),
dups as (
  select k.repo, count(*) filter (where f.devin_duplicate) as dup, count(*) as total
  from ranked k join stationed_review.findings f on f.review_id = k.id
  where k.rn <= dup_window
  group by k.repo),
dup_sig as (
  insert into stationed_review.signals (detector, repo, pr, payload, dedupe_key)
  select 'devin_duplicate_rate', d.repo, null,
         jsonb_build_object('duplicates', d.dup, 'candidates', d.total, 'rate', round(d.dup::numeric / d.total, 3),
                            'window_reviews', dup_window),
         'devin_duplicate_rate:' || d.repo || ':' || current_date
  from dups d where d.total >= dup_min and d.dup::numeric / d.total > dup_max
  on conflict (dedupe_key) do nothing returning *)
select * from failed union all select * from nothing union all select * from sr_open
union all select * from devin_open union all select * from cost union all select * from duration
union all select * from traced_sig union all select * from dup_sig
$$;

create or replace function stationed_review.repo_summary(days integer default 30)
returns table (
  repo text, reviews bigint, failures bigint, median_duration_s double precision, median_cost_usd double precision,
  total_cost_usd numeric, posted bigint, fixed bigint, ignored bigint, dismissed bigint, resolution_rate numeric,
  devin_findings bigint, devin_resolution_rate numeric, duplicates_suppressed bigint, refuted bigint, open_signals bigint)
language sql stable
set search_path = ''
as $$
with
r as (
  select r.repo, count(*) as reviews, count(*) filter (where r.status = 'failed') as failures,
         percentile_cont(0.5) within group (order by r.duration_s) filter (where r.status = 'posted') as med_dur,
         percentile_cont(0.5) within group (order by r.cost_usd) filter (where r.status = 'posted') as med_cost,
         sum(r.cost_usd) as total_cost
  from stationed_review.reviews r where r.started_at > now() - make_interval(days => days) group by r.repo),
f as (
  select f.repo, count(*) filter (where f.posted) as posted,
         count(*) filter (where f.posted and f.outcome = 'fixed') as fixed,
         count(*) filter (where f.posted and f.outcome = 'ignored') as ignored,
         count(*) filter (where f.posted and f.outcome = 'dismissed') as dismissed,
         count(*) filter (where f.devin_duplicate) as dups, count(*) filter (where f.verdict = 'refuted') as refuted
  from stationed_review.findings f where f.created_at > now() - make_interval(days => days) group by f.repo),
d as (
  select d.repo, count(*) as n, count(*) filter (where d.outcome = 'fixed') as fixed,
         count(*) filter (where d.outcome in ('fixed', 'ignored', 'dismissed')) as closed
  from stationed_review.devin_findings d where d.created_at > now() - make_interval(days => days) group by d.repo),
s as (
  select s.repo, count(*) as n from stationed_review.signals s
  where not s.resolved and s.created_at > now() - make_interval(days => days) group by s.repo)
select r.repo, r.reviews, r.failures, r.med_dur, r.med_cost, r.total_cost,
       coalesce(f.posted, 0), coalesce(f.fixed, 0), coalesce(f.ignored, 0), coalesce(f.dismissed, 0),
       round(f.fixed::numeric / nullif(f.fixed + f.ignored + f.dismissed, 0), 3),
       coalesce(d.n, 0), round(d.fixed::numeric / nullif(d.closed, 0), 3),
       coalesce(f.dups, 0), coalesce(f.refuted, 0), coalesce(s.n, 0)
from r left join f on f.repo = r.repo left join d on d.repo = r.repo left join s on s.repo = r.repo
order by r.repo
$$;

revoke all on function stationed_review.run_detectors(integer, numeric, integer, integer, numeric, integer, integer, numeric, integer, integer) from public, anon, authenticated;
revoke all on function stationed_review.repo_summary(integer) from public, anon, authenticated;
grant execute on function stationed_review.run_detectors(integer, numeric, integer, integer, numeric, integer, integer, numeric, integer, integer) to service_role;
grant execute on function stationed_review.repo_summary(integer) to service_role;

notify pgrst, 'reload schema';
