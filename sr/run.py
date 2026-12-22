"""One review job: fetch, build context, review, publish. Used by the Modal app and the CLI."""
import json
import os
import re
import subprocess
import tempfile
import time
from datetime import datetime
import traceback
import uuid

from . import VERSION, chunk, claude, config, context, devin, engine, gitctx, learn, post, process, state, store
from .github import GitHub
from .redact import clean, redact

# The bridge's installation token lasts 1 hour; finish early enough to post with it (see job_deadline).
JOB_BUDGET_S = 3000
BOT_LOGIN = os.environ.get("SR_BOT_LOGIN", "trml-bridge[bot]")  # only our own sticky carries trusted state
REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SHA = re.compile(r"^[0-9a-f]{40}$")
REF = re.compile(r"^[A-Za-z0-9._/-]+$")


def validate(job):
    errors = []
    if not REPO.match(str(job.get("repo", ""))):
        errors.append("repo")
    if not SHA.match(str(job.get("head_sha", ""))):
        errors.append("head_sha")
    if not REF.match(str(job.get("base_ref", ""))) or ".." in str(job.get("base_ref", "")):
        errors.append("base_ref")
    for key in ("number", "check_run_id"):
        if not isinstance(job.get(key), int) or job[key] < 1:
            errors.append(key)
    if not isinstance(job.get("token"), str) or len(job["token"]) < 20:
        errors.append("token")
    return errors


def fetch(job, workdir):
    """Clone base + PR head; the token goes through env-only git config, never argv or disk."""
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_CONFIG_COUNT="1",
               GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
               GIT_CONFIG_VALUE_0="AUTHORIZATION: basic " + _basic(job["token"]))
    url = f"https://github.com/{job['repo']}.git"
    subprocess.run(["git", "init", "-q", workdir], check=True)
    r = subprocess.run(["git", "-C", workdir, "fetch", "-q", "--no-tags", url,
                        f"+refs/heads/{job['base_ref']}:refs/remotes/origin/{job['base_ref']}",
                        f"+refs/pull/{job['number']}/head:refs/sr/head"], env=env, capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError("git fetch failed: " + redact(r.stderr)[-300:])
    got = gitctx.git(workdir, "rev-parse", "refs/sr/head").strip()
    if got != job["head_sha"]:
        raise RuntimeError(f"PR head moved to {got[:7]}; a newer job will review it")
    gitctx.git(workdir, "checkout", "-q", "--detach", job["head_sha"])


def _basic(token):
    import base64
    return base64.b64encode(f"x-access-token:{token}".encode()).decode()


def load_state(gh, number):
    for c in gh.issue_comments(number):
        if state.STICKY in (c.get("body") or "") and (c.get("user") or {}).get("login") == BOT_LOGIN:
            return state.parse(c["body"]), c["id"]
    return state.empty(), None


def resolve_base(repo_dir, base_ref, head_sha, pr):
    """Return (base_tip, base_sha). When head_sha is already merged into base_ref, use pr['base']['sha']."""
    base_tip = f"refs/remotes/origin/{base_ref}"
    base_sha = gitctx.merge_base(repo_dir, base_tip, head_sha)
    if base_sha == head_sha:
        pr_base = ((pr or {}).get("base") or {}).get("sha")
        if pr_base and gitctx.has_commit(repo_dir, pr_base):
            base_tip = pr_base
            base_sha = gitctx.merge_base(repo_dir, base_tip, head_sha)
    return base_tip, base_sha


def build_context(repo_dir, base_ref, head_sha, pr, prior, cfg=None):
    base_tip, base_sha = resolve_base(repo_dir, base_ref, head_sha, pr)
    since = prior.get("last_sha")
    if since and (since == head_sha or not gitctx.is_ancestor(repo_dir, since, head_sha)):
        since = None if since != head_sha else since
    files = gitctx.changed_files(repo_dir, base_sha, head_sha)
    return {"base_sha": base_sha, "head_sha": head_sha, "base_tip": base_tip,
            "diff": gitctx.diff(repo_dir, base_sha, head_sha, unified=5),
            # GitHub only accepts comments inside its own 3-line-context hunks.
            "hunk_diff": gitctx.diff(repo_dir, base_sha, head_sha),
            "files": files,
            "rules": gitctx.rules(repo_dir, base_tip),
            "context": context.gather(repo_dir, base_tip, files, pr, cfg or config.DEFAULTS),
            "title": pr.get("title") or "",
            "body": pr.get("body") or "", "prior_open": prior.get("findings", []), "since_sha": since}


def job_deadline(job, started):
    """When the review must stop: JOB_BUDGET_S after start, or 10 min before the token expires if sooner."""
    deadline = started + JOB_BUDGET_S
    try:
        expires = datetime.fromisoformat(job["expires_at"].replace("Z", "+00:00")).timestamp()
    except (KeyError, TypeError, ValueError, AttributeError):
        return deadline
    return min(deadline, expires - 600)


def run_job(job, log=print, gh=None, st=None):
    """Run one job and record it in the store (when configured), whatever the exit path."""
    run_id = job.get("run_id")
    rec = {"started": time.time(),
           "run_id": run_id if isinstance(run_id, str) and re.fullmatch(r"[0-9a-f]{12}", run_id) else uuid.uuid4().hex[:12]}
    st = st or store.from_env(log)
    status = "failed"
    try:
        status = _run_job(job, log, gh, rec, st)
        return status
    finally:
        try:
            record_file = os.environ.get("SR_RECORD_FILE")
            if st is None and record_file:
                # On Modal the store key stays with root, which records this file after the job exits.
                with open(record_file, "w") as fh:
                    json.dump({"status": status, "rec": rec}, fh, default=str)
            else:
                store.record_job(st, job, status, rec)
        except Exception as e:  # noqa: BLE001 - recording must never fail the review
            log("store: " + redact(str(e))[:300])


def _run_job(job, log, gh, rec, st=None):
    started = rec["started"]
    gh = gh or GitHub(job["token"], job["repo"])
    check_id = job["check_run_id"]
    os.environ["SR_RUN_ID"] = run_id = rec["run_id"]
    try:
        gh.check(check_id, status="in_progress", output={"title": "Reviewing", "summary": "Finding and verifying issues."})
        pr = gh.pr(job["number"])
        if pr.get("head", {}).get("sha") != job["head_sha"]:
            gh.check(check_id, status="completed", conclusion="skipped",
                     output={"title": "Superseded", "summary": "A newer commit will be reviewed."})
            return "superseded"
        with tempfile.TemporaryDirectory(prefix="sr-") as workdir:
            fetch(job, workdir)
            base_tip, _ = resolve_base(workdir, job["base_ref"], job["head_sha"], pr)
            cfg = rec["cfg"] = config.load(gitctx.show(workdir, base_tip, ".stationed/review.yml"))
            rec["store"] = cfg["store"]
            prior, sticky_id = load_state(gh, job["number"])
            if cfg["mode"] == "off":
                gh.check(check_id, status="completed", conclusion="skipped",
                         output={"title": "Off for this repo", "summary": "`.stationed/review.yml` sets `mode: off`."})
                return "off"
            ctx = build_context(workdir, job["base_ref"], job["head_sha"], pr, prior, cfg)
            rec.update(diff_lines=store.diff_lines(ctx["hunk_diff"]), files=len(ctx["files"]))
            if not chunk.split(ctx["diff"], paths_ignore=cfg["paths_ignore"], max_lines=cfg["chunk_max_lines"]):
                summary = ("No changed files in diff." if not ctx["files"]
                           else "Only ignored, generated, lock or vendored files changed.")
                human = post.needs_human_review(
                    process.sensitive_files(ctx["files"], cfg.get("sensitive_paths") or []))
                gh.check(check_id, status="completed", conclusion="neutral" if human else "success",
                         output={"title": "Nothing to review",
                                 "summary": f"{summary}\n\n**{human}**" if human else summary})
                return "ignored"
            if ctx["since_sha"] == job["head_sha"]:
                gh.check(check_id, status="completed",
                         conclusion=process.conclusion(cfg["check_policy"], prior.get("findings", [])),
                         output={"title": "Already reviewed",
                                 "summary": clean(f"`{job['head_sha'][:7]}` was reviewed.", 500)})
                return "duplicate"
            ctx["deadline"] = job_deadline(job, started)
            if cfg.get("learned_rules", True) and st is not None:
                ctx["learned_rules"] = learn.load_active_rules(st, job["repo"], limit=cfg.get("max_learned_rules"))
            elif cfg.get("learned_rules", True) and isinstance(job.get("learned_rules"), list):
                # Prefetched by root on Modal, where the job runs without the store key.
                cap = cfg.get("max_learned_rules")
                ctx["learned_rules"] = job["learned_rules"] if cap is None else job["learned_rules"][:max(0, int(cap))]
            if cfg["skip_devin_duplicates"]:
                # Leave the review itself at least 30 minutes before the deadline.
                wait_s = max(0, min(600, ctx["deadline"] - time.time() - 1800))
                log(f"devin review: {devin.wait(gh, job['head_sha'], job['number'], appear_s=min(120, wait_s), total_s=wait_s)}")
                ctx["external"] = rec["external"] = devin.findings(gh, job["number"])
            result = rec["result"] = engine.review(ctx, cfg, workdir, log)
            meta = {"run_id": run_id, "engine": "stationed-review", "model": cfg["model"], "effort": cfg["effort"],
                    "head_sha": job["head_sha"], "files": ctx["files"], "duration_s": int(time.time() - started),
                    "cost_usd": sum(m.get("cost_usd") or 0 for m in result["metas"]) or None}
            rec["meta"] = meta
            if gh.pr(job["number"]).get("head", {}).get("sha") != job["head_sha"]:
                gh.check(check_id, status="completed", conclusion="skipped",
                         output={"title": "Superseded", "summary": "A newer commit will be reviewed."})
                return "superseded"
            post.publish(gh, job["number"], job["head_sha"], check_id, result, prior, sticky_id, cfg, meta, rec)
            log(f"posted: {len(result['new'])} new, {len(result['fixed'])} fixed, {len(result['refuted'])} refuted")
            return "posted"
    except Exception as e:  # noqa: BLE001 - always close the check
        rec["error"] = redact("".join(traceback.format_exception_only(type(e), e))).strip()
        log("failed: " + rec["error"])
        try:
            gh.check(check_id, status="completed", conclusion="neutral",
                     output={"title": clean("Review failed", 255), "summary": clean(str(e), 500) +
                             "\n\nRe-run with `/bridge review` once fixed. This check never blocks merging."})
        except Exception:  # noqa: BLE001
            pass
        return "failed"
