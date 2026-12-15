# stationed-review

Org-wide PR reviewer for TRML-CORE: **find → verify → rank → post**.

- **Trigger:** the hosted TRML Bridge App sends a signed job (`X-SR-Signature`, HMAC-SHA256) with a
  one-hour token scoped to one repo to the Modal endpoint in `modal_app.py`.
- **Find:** 1–3 read-only Claude Code passes (correctness, integration, security) over the merge-base
  diff, with `REVIEW.md` / `AGENTS.md` / `CLAUDE.md` / `.stationed/review.yml` read from the **base** branch.
- **Verify:** a second pass writes repros under `.sr/` and runs them with `sr-run` in a Modal Sandbox
  that holds no secrets. Refuted candidates are dropped.
- **Rank and post:** deterministic filtering, placement on changed lines, fingerprints, round
  tracking in a hidden state block, a sticky summary and a `Stationed Review` check. Findings Devin
  Review already posted on the PR are skipped.

## Repo config (`.stationed/review.yml`, optional)

```yaml
mode: shadow            # shadow (summary + check) | on (inline threads) | off
effort: standard        # quick | standard | deep
check_policy: completed # completed (never blocks) | no_open_severe
skip_devin_duplicates: true
verify: { setup: ["pip install -r requirements.txt"], test: "./scripts/test.sh" }
```

## Learned rules

`python3 -m sr learn` (weekly on Modal) turns stored PR feedback into rules in `stationed_review.rules`.
A rule becomes `active` after 3 supporting signals on 2 PRs from 2 people, and `disabled` after
2 negative signals from 2 people within 14 days. To turn a rule off, set `status = 'disabled'`;
don't delete it, or the same feedback can recreate it. To turn one back on, set `status = 'active'`
and `activated_at = now()`, so older negatives don't disable it again.

## Run

```sh
python3 -m unittest discover -s tests                     # unit tests
python3 -m sr replay REPO --base refs/remotes/origin/main --head SHA --out out.json   # offline review
modal deploy modal_app.py                                 # Modal secret `stationed-review`:
                                                          #   SR_JOB_SECRET + CLAUDE_CODE_OAUTH_TOKEN or CLAUDE_OAUTH_TOKEN_1..n
                                                          # and `stationed-review-store`: SR_STORE_URL + SR_STORE_KEY
```

## Eval benchmark (`eval/`)

Isolated replay benchmark (`build` -> `replay` -> `score`):

```sh
python3 -m eval build --out-dir eval_out                                              # build corpus.jsonl + answer_keys.jsonl (seed: vcdossier-web PRs)
python3 -m eval replay eval_out/corpus.jsonl --out eval_out/results.jsonl             # replay in frozen 2-commit checkouts (--runner local|modal)
python3 -m eval score eval_out/results.jsonl --keys eval_out/answer_keys.jsonl \
  --out-json eval_out/report.json --out-md eval_out/report.md                         # root-cause LLM judge (OpenAI Responses API if OPENAI_API_KEY set, else Claude)
```
