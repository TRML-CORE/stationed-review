# Review data (`stationed_review` schema)

Project Stationed-Admin (`anosswoyjdevjuuixndr`). Tables: `reviews`, `prs`, `findings`, `devin_findings`,
`feedback`, `rules`, `signals`; functions `run_detectors(...)` and `repo_summary(days)`. RLS is on for every
table and only `service_role` has grants (no `anon` / `authenticated` access).

Apply (idempotent, safe to rerun):

    SUPABASE_ACCESS_TOKEN_CPSPEC=... python3 supabase/apply.py [--expose]

`--expose` adds `stationed_review` to the project's PostgREST exposed schemas (Management API
`PATCH /v1/projects/<ref>/postgrest`) so the service key can write through `/rest/v1`. That is the only
change outside the schema.

Modal secret `stationed-review-store` (required: `modal deploy` fails without it):

- `SR_STORE_URL` = `https://anosswoyjdevjuuixndr.supabase.co`, `SR_STORE_KEY` = service-role key: record reviews.
  Only root in the review container holds them; the `sr` user that runs the agents never does.

Modal secret `stationed-review`, optional:

- `SR_GITHUB_TOKEN`: hourly `outcomes` cron syncs threads/feedback/merge outcomes and runs the detectors.

`python3 -m sr report [--days 30] [--json]` prints the per-repo summary.
