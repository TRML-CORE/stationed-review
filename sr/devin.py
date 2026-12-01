"""Devin Review on the same PR: wait for it, then read what it posted so we only add what it missed."""
import time

from .github import GitHubError

BOT = "devin-ai-integration"


def is_devin_check(run):
    app = (run.get("app") or {}).get("slug", "")
    return "devin" in app.lower() and run.get("name", "").lower().startswith("devin review")


def devin_runs(gh, sha):
    """Devin Review on `sha` as [{"status": ...}], from a check run or a commit status (it reports as either)."""
    runs = [r for r in gh.check_runs(sha) if is_devin_check(r)]
    try:
        statuses = gh.statuses(sha)
    except GitHubError:  # token without the statuses permission: rely on check runs alone
        statuses = []
    runs += [{"status": "in_progress" if s.get("state") == "pending" else "completed"}
             for s in statuses if s.get("context", "").lower().startswith("devin review")]
    return runs


def wait(gh, sha, appear_s=120, total_s=600, poll_s=20, sleep=time.sleep, clock=time.monotonic):
    """Wait for Devin Review on `sha` to complete. Returns its state, or None if it never ran."""
    start = clock()
    while True:
        runs = devin_runs(gh, sha)
        if runs and all(r.get("status") == "completed" for r in runs):
            return "completed"
        elapsed = clock() - start
        if (not runs and elapsed >= appear_s) or elapsed >= total_s:
            return "running" if runs else None
        sleep(poll_s)


def findings(gh, number):
    """Top-level review comments Devin posted on the PR, normalised for overlap checks."""
    out = []
    for c in gh.pr_review_comments(number):
        if not (c.get("user") or {}).get("login", "").startswith(BOT) or c.get("in_reply_to_id"):
            continue
        end = c.get("line")  # None when the comment is outdated
        if not c.get("path") or not end:
            continue
        start = c.get("start_line") or end
        title = next((ln.strip("*# 🔴🟡🟢") for ln in (c.get("body") or "").splitlines() if ln.strip()), "")
        out.append({"file": c["path"], "start_line": int(start), "end_line": int(end), "title": title[:200]})
    return out
