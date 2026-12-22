"""CLI for the Stationed Review isolated replay benchmark.

  python3 -m eval build [--config corpus.yml] [--out-dir eval_out] [--repo-dir REPO=PATH ...]
  python3 -m eval replay CORPUS.jsonl --out results.jsonl [--runner local|modal] [--effort standard] ...
  python3 -m eval replay-bundle BUNDLE.tar.gz [--cfg cfg.json] --out result.json
  python3 -m eval score RESULTS.jsonl --keys answer_keys.jsonl [--out-json report.json] [--out-md report.md]
"""
import argparse
import json
import sys
from pathlib import Path

from . import build, replay, score


def _parse_repo_dirs(items):
    out = {}
    for item in items or []:
        if "=" not in item:
            raise SystemExit(f"expected REPO=PATH for --repo-dir, got: {item}")
        repo, path = item.split("=", 1)
        out[repo] = path
    return out


def main(argv=None):
    p = argparse.ArgumentParser(prog="eval")
    sub = p.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("build", help="Build corpus.jsonl and answer_keys.jsonl via GitHub GraphQL + SZZ")
    b.add_argument("--config", help="JSON/YAML corpus config (defaults to built-in seed config)")
    b.add_argument("--out-dir", default="eval_out")
    b.add_argument("--page-size", type=int, default=10)
    b.add_argument("--repo-dir", action="append", default=[], help="Local git repo for diff/SZZ: OWNER/REPO=/path")

    r = sub.add_parser("replay", help="Replay corpus cases in frozen two-commit git-archive checkouts")
    r.add_argument("corpus", help="Path to corpus.jsonl")
    r.add_argument("--out", required=True, help="Output replay results JSONL")
    r.add_argument("--runner", choices=("local", "modal"), default="local")
    r.add_argument("--repo-dir", action="append", default=[], help="Local git repo checkout: OWNER/REPO=/path")
    r.add_argument("--cache-dir", default=".eval_cache/repos")
    r.add_argument("--effort", choices=("quick", "standard", "deep"))
    r.add_argument("--model")
    r.add_argument("--verify-model")
    r.add_argument("--no-verify", action="store_true")
    r.add_argument("--limit", type=int)
    r.add_argument("--case", action="append", default=[], help="Filter to specific case id(s)")
    r.add_argument("--jobs", type=int, default=1, help="Cases replayed in parallel")
    r.add_argument("--config", help="Corpus config used by build (for per-repo token_env)")
    r.add_argument("--modal-app", default="stationed-review", help="Deployed Modal app holding `replay`")

    rb = sub.add_parser("replay-bundle", help="Replay a single uploaded bundle (used by modal_app.py:replay)")
    rb.add_argument("bundle", help="Path to bundle .tar.gz")
    rb.add_argument("--cfg", help="Optional JSON file of config overrides")
    rb.add_argument("--out", required=True, help="Output JSON path")

    s = sub.add_parser("score", help="Score replay results against answer_keys.jsonl with LLM judge")
    s.add_argument("results", help="Path to replay results JSONL")
    s.add_argument("--keys", required=True, help="Path to answer_keys.jsonl")
    s.add_argument("--out-json", help="Write JSON report to this path")
    s.add_argument("--out-md", help="Write Markdown report to this path")
    s.add_argument("--openai-model", help="Override OpenAI judge model")
    s.add_argument("--claude-model", help="Override Claude fallback judge model")

    a = p.parse_args(argv)

    if a.cmd == "build":
        info = build.build_corpus(
            config_path=a.config,
            out_dir=a.out_dir,
            page_size=a.page_size,
            repo_dirs=_parse_repo_dirs(a.repo_dir),
            log=lambda m: print(m, file=sys.stderr),
        )
        print(json.dumps(info, indent=2))
        return

    if a.cmd == "replay":
        overrides = {}
        if a.effort:
            overrides["effort"] = a.effort
        if a.model:
            overrides["model"] = a.model
        if a.verify_model:
            overrides["verify_model"] = a.verify_model
        if a.no_verify:
            overrides["verify"] = {"enabled": False}
        runner = (
            replay.ModalRunner(app_name=a.modal_app)
            if a.runner == "modal"
            else replay.LocalRunner(log=lambda m: print(m, file=sys.stderr))
        )
        results = replay.replay_corpus(
            a.corpus,
            a.out,
            runner=runner,
            repo_dirs=_parse_repo_dirs(a.repo_dir),
            cache_dir=a.cache_dir,
            cfg_overrides=overrides or None,
            limit=a.limit,
            case_ids=a.case or None,
            log=lambda m: print(m, file=sys.stderr),
            jobs=a.jobs,
            config_path=a.config,
        )
        print(json.dumps({"replayed": len(results), "out": a.out}, indent=2))
        return

    if a.cmd == "replay-bundle":
        bundle_bytes = Path(a.bundle).read_bytes()
        overrides = json.loads(Path(a.cfg).read_text()) if a.cfg else None
        rec = replay.replay_bundle(bundle_bytes, cfg_overrides=overrides, log=lambda m: print(m, file=sys.stderr))
        Path(a.out).write_text(json.dumps(rec, indent=2, default=str))
        return

    if a.cmd == "score":
        judge = score.JudgeClient(openai_model=a.openai_model, claude_model=a.claude_model)
        report, md = score.score_run(a.results, a.keys, judge=judge, out_json=a.out_json, out_md=a.out_md)
        if not a.out_md:
            print(md)
        else:
            print(json.dumps({"cases": report["cases"], "out_json": a.out_json, "out_md": a.out_md}, indent=2))


if __name__ == "__main__":
    main()
