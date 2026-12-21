"""CLI.

  python -m sr job job.json          run one bridge job (posts to GitHub)
  python -m sr replay REPO_DIR --base REF --head SHA [--out out.json] [--effort deep]
                                     review a local checkout without posting (benchmarks)
  python -m sr report [--days 30] [--json]
                                     per-repo summary from the store (SR_STORE_URL + SR_STORE_KEY)
  python -m sr outcomes              sync PR outcomes (SR_GITHUB_TOKEN) and run the detectors once
  python -m sr learn [--repo O/R]    distil stored feedback into learned review rules once
"""
import argparse
import json
import sys

from . import config, detectors, engine, gitctx, learn, models, outcomes, store
from .run import build_context, run_job, validate


def main(argv=None):
    p = argparse.ArgumentParser(prog="sr")
    sub = p.add_subparsers(dest="cmd", required=True)
    j = sub.add_parser("job")
    j.add_argument("file")
    r = sub.add_parser("replay")
    r.add_argument("repo_dir")
    r.add_argument("--base", required=True, help="base branch ref, e.g. refs/remotes/origin/main")
    r.add_argument("--head", required=True)
    r.add_argument("--title", default="")
    r.add_argument("--body-file")
    r.add_argument("--prior", help="JSON file: earlier findings in state format")
    r.add_argument("--effort")
    r.add_argument("--model")
    r.add_argument("--verify-model")
    r.add_argument("--no-verify", action="store_true")
    r.add_argument("--out")
    rep = sub.add_parser("report")
    rep.add_argument("--days", type=int, default=30)
    rep.add_argument("--json", action="store_true")
    sub.add_parser("outcomes")
    lrn = sub.add_parser("learn")
    lrn.add_argument("--repo", action="append", help="limit learning to specific repo(s)")
    lrn.add_argument("--model", default=None)
    a = p.parse_args(argv)
    if a.cmd == "report":
        st = store.from_env(log=lambda m: print(m, file=sys.stderr))
        if st is None:
            sys.exit("store not configured: set SR_STORE_URL and SR_STORE_KEY")
        rows = st.rpc("repo_summary", {"days": a.days}) or []
        print(json.dumps(rows, indent=2) if a.json else detectors.report(rows))
        return
    if a.cmd == "outcomes":
        outcomes.cron()
        return
    if a.cmd == "learn":
        learn.cron(repos=a.repo, model=a.model)
        return
    if a.cmd == "job":
        job = json.load(sys.stdin if a.file == "-" else open(a.file))
        bad = validate(job)
        if bad:
            sys.exit(f"invalid job fields: {', '.join(bad)}")
        print(run_job(job))
        return
    cfg = config.load(gitctx.show(a.repo_dir, a.base, ".stationed/review.yml"))
    if a.effort:
        cfg["effort"] = a.effort
        cfg["budget"]["max_turns"], cfg["budget"]["verify_max_turns"] = config.TURNS[a.effort]
        if cfg["verify"].get("votes_from_effort"):
            config.set_effort_votes(cfg)
    if a.model:
        if models.parse_spec(a.model)[0] == "claude":  # cfg["model"] is the Claude fallback, never a Codex spec
            cfg["model"] = models.parse_spec(a.model)[1] or cfg["model"]
        cfg["finder_models"] = [a.model]
    if a.verify_model:
        cfg["verify_model"] = a.verify_model
    if a.no_verify:
        cfg["verify"]["enabled"] = False
    prior = {"findings": json.load(open(a.prior))} if a.prior else {}
    body = open(a.body_file).read() if a.body_file else ""
    base_name = a.base.removeprefix("refs/remotes/origin/")
    ctx = build_context(a.repo_dir, base_name, a.head, {"title": a.title, "body": body}, prior, cfg)
    result = engine.review(ctx, cfg, a.repo_dir, log=lambda m: print(m, file=sys.stderr))
    text = json.dumps(result, indent=2, default=str)
    if a.out:
        open(a.out, "w").write(text)
    else:
        print(text)


if __name__ == "__main__":
    main()
