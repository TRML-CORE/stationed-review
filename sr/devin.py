"""Devin Review on the same PR: wait for it, then read what it posted so we only add what it missed."""
import json
import time

from .github import GitHubError

BOT = "devin-ai-integration"
SEVERITY = {"🔴": "severe", "🟡": "non_severe", "🟢": "informational", "📝": "informational"}


def first_line(body):
    """A finding's heading: the first non-empty line after Devin's hidden metadata comment."""
    return next((ln.strip() for ln in (body or "").splitlines() if ln.strip() and not ln.strip().startswith("<!--")), "")


def severity(heading):
    """Devin Review marks severity with the emoji that opens a finding."""
    return next((v for k, v in SEVERITY.items() if heading.lstrip("*# ").startswith(k)), None)


def is_devin_check(run):
    app = (run.get("app") or {}).get("slug", "")
    return "devin" in app.lower() and run.get("name", "").lower().startswith("devin review")


def devin_runs(gh, sha, number=None):
    """Devin Review on `sha` as [{"status": ...}]: a check run, a commit status, or a review it posted on `sha`."""
    runs = [r for r in gh.check_runs(sha) if is_devin_check(r)]
    if number is not None and any((r.get("user") or {}).get("login", "").startswith(BOT) and r.get("commit_id") == sha
                                  for r in gh.pr_reviews(number)):
        runs.append({"status": "completed"})
    try:
        statuses = gh.statuses(sha)
    except GitHubError:  # token without the statuses permission: rely on check runs alone
        statuses = []
    runs += [{"status": "in_progress" if s.get("state") == "pending" else "completed"}
             for s in statuses if s.get("context", "").lower().startswith("devin review")]
    return runs


def wait(gh, sha, number=None, appear_s=120, total_s=600, poll_s=20, sleep=time.sleep, clock=time.monotonic):
    """Wait for Devin Review on `sha` to complete. Returns its state, or None if it never ran."""
    start = clock()
    while True:
        runs = devin_runs(gh, sha, number)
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
        first = first_line(c.get("body"))
        out.append({"file": c["path"], "start_line": int(start), "end_line": int(end), "title": first.strip("*# 🔴🟡🟢")[:200],
                    "comment_id": c.get("id"), "severity": severity(first)})
    return out


def format_for_prompt(items, cap=40):
    """JSON-encode Devin findings for fenced prompt inclusion (never raw text)."""
    rows = [{"id": f"d{i + 1}", "file": e.get("file", ""), "start_line": e.get("start_line"),
             "end_line": e.get("end_line", e.get("start_line")), "title": e.get("title", "")}
            for i, e in enumerate((items or [])[:cap])]
    return json.dumps(rows, ensure_ascii=True)
