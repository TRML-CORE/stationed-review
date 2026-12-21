"""Hourly outcome sync: thread state, reactions and replies on Stationed and Devin comments, and at merge
whether each finding was fixed, ignored or dismissed. Needs the store and SR_GITHUB_TOKEN; skips without them."""
import base64
import json
import os
import re
from urllib.parse import quote

from . import detectors, devin, process, store
from .github import GitHub, GitHubError
from .redact import redact

MARKER = re.compile(r"<!-- stationed-review (\{.*?\}) -->")
HUNK_OLD = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+\d+(?:,\d+)? @@", re.M)
THREADS = """query($o:String!,$n:String!,$pr:Int!,$after:String){repository(owner:$o,name:$n){pullRequest(number:$pr){
  state mergedAt headRefOid
  reviewThreads(first:50,after:$after){pageInfo{hasNextPage endCursor} nodes{id isResolved isOutdated path
    resolvedBy{login}
    comments(first:50){nodes{databaseId body createdAt line startLine originalLine originalStartLine
      author{login __typename} originalCommit{oid} reactions(first:50){nodes{id content createdAt user{login}}}}}}}}}}"""
REACTIONS = {"THUMBS_UP": "positive", "HEART": "positive", "HOORAY": "positive", "ROCKET": "positive",
             "THUMBS_DOWN": "negative", "CONFUSED": "negative"}
NEGATIVE = re.compile(r"false positive|not a bug|not an issue|incorrect|wrong|won'?t fix|intended|by design|"
                      r"doesn'?t apply|irrelevant|noise", re.I)
POSITIVE = re.compile(r"good catch|nice catch|thanks|thank you|fixed|great find|done|addressed", re.I)
MAX_PRS = 200


def pr_threads(gh, number):
    """The PR's state and its review threads (each a dict with the root comment and replies)."""
    owner, name = gh.repo.split("/")
    threads, after, pr = [], None, None
    while True:
        pr = gh.graphql(THREADS, o=owner, n=name, pr=number, after=after)["repository"]["pullRequest"]
        page = pr["reviewThreads"]
        threads += [t for t in page["nodes"] if t["comments"]["nodes"]]
        if not page["pageInfo"]["hasNextPage"]:
            return {"state": pr["state"], "merged_at": pr["mergedAt"], "head_sha": pr["headRefOid"]}, threads
        after = page["pageInfo"]["endCursor"]


def source(comment):
    author = comment.get("author") or {}
    if author.get("__typename") != "Bot":
        return "human"
    if (author.get("login") or "").startswith(devin.BOT):
        return "devin"
    return "stationed" if stationed_fp(comment.get("body")) else "bot"


def stationed_fp(body):
    m = MARKER.search(body or "")
    try:
        return json.loads(m.group(1)).get("fp") if m else None
    except (ValueError, AttributeError):
        return None


def sentiment(text):
    if NEGATIVE.search(text or ""):
        return "negative"
    return "positive" if POSITIVE.search(text or "") else "neutral"


def excerpt(text):
    return redact(text or "").strip()[:300]


def feedback_rows(repo, pr, threads):
    """Reactions, human replies and resolutions on bot threads; first comments of human threads."""
    rows = []

    def row(ext, src, fp, cid, kind, sent, author, body, at):
        rows.append({"external_id": ext, "repo": repo, "pr": pr, "source": src, "fp": fp, "comment_id": cid,
                     "kind": kind, "sentiment": sent, "author": author, "body": body, "created_at": at})
    for t in threads:
        root, *replies = t["comments"]["nodes"]
        src, cid = source(root), root.get("databaseId")
        if src == "human":
            row(f"human:{cid}", "human", None, cid, "human_comment", None, (root.get("author") or {}).get("login"),
                excerpt(root.get("body")), root.get("createdAt"))
            continue
        if src == "bot":
            continue
        fp = stationed_fp(root.get("body")) if src == "stationed" else None
        for r in (root.get("reactions") or {}).get("nodes") or []:
            row(f"reaction:{r['id']}", src, fp, cid, "reaction", REACTIONS.get(r.get("content"), "neutral"),
                (r.get("user") or {}).get("login"), r.get("content"), r.get("createdAt"))
        for c in replies:
            if source(c) == "human":
                row(f"reply:{c.get('databaseId')}", src, fp, cid, "reply", sentiment(c.get("body")),
                    (c.get("author") or {}).get("login"), excerpt(c.get("body")), c.get("createdAt"))
        if t.get("isResolved"):
            row(f"resolve:{t['id']}", src, fp, cid, "resolve", None, (t.get("resolvedBy") or {}).get("login"), None,
                store.now_iso())
    return rows


def devin_thread_rows(repo, pr, threads):
    rows = []
    for t in threads:
        root = t["comments"]["nodes"][0]
        if source(root) != "devin":
            continue
        head = devin.first_line(root.get("body"))
        # originalLine/originalStartLine are in originalCommit's coordinates, which head_sha names.
        end = root.get("originalLine") or root.get("line")
        rows.append({"repo": repo, "pr": pr, "head_sha": (root.get("originalCommit") or {}).get("oid"),
                     "file": t.get("path"), "start_line": root.get("originalStartLine") or root.get("startLine") or end,
                     "end_line": end, "title": head.strip("*# 🔴🟡🟢")[:300], "severity": devin.severity(head),
                     "comment_id": root.get("databaseId"), "thread_resolved": bool(t.get("isResolved")),
                     "outdated": bool(t.get("isOutdated")), "updated_at": store.now_iso()})
    return rows


def old_ranges(patch):
    """Old-side line ranges a compare patch changed."""
    out = []
    for m in HUNK_OLD.finditer(patch or ""):
        start, n = int(m.group(1)), int(m.group(2) if m.group(2) is not None else 1)
        out.append((start, start + max(n, 1) - 1))
    return out


def changed_since(gh, base, head):
    """{file: old-side ranges} changed between `base` and `head`; None when GitHub can't compare them."""
    if not base or base == head:
        return {}
    try:
        data = gh.call("GET", gh.repo_path(f"/compare/{base}...{head}"))
    except GitHubError:
        return None
    return {f["filename"]: old_ranges(f.get("patch")) or [(1, 10**9)] for f in data.get("files") or []}


def touched(row, changes, thread):
    if thread and thread.get("isOutdated"):
        return True
    if not changes:
        return False
    lo, hi = row.get("start_line") or 1, row.get("end_line") or row.get("start_line") or 1
    return any(a <= hi and lo <= b for a, b in changes.get(row.get("file"), []))


def anchor_present(gh, path, ref, anchor, cache):
    """False when the anchor text (or its file) is gone at `ref`; None when unknown."""
    if not anchor:
        return None
    if path not in cache:
        try:
            data = gh.call("GET", gh.repo_path(f"/contents/{quote(path)}?ref={quote(ref, safe='')}"))
            cache[path] = base64.b64decode(data["content"]).decode(errors="replace") if data.get("content") else None
        except GitHubError as e:
            cache[path] = "" if "-> 404" in str(e) else None
        except (KeyError, ValueError, TypeError):
            cache[path] = None
    text = cache[path]
    return None if text is None else process.norm(anchor) in process.norm(text)


def stationed_outcome(f, thread, was_touched, present):
    """fixed (anchor gone, or resolved after a commit touched it), dismissed (resolved, untouched), else ignored."""
    if f.get("state") in ("fixed", "obsolete"):
        return f["state"]
    resolved = bool(thread["isResolved"]) if thread else bool(f.get("thread_resolved"))
    if present is False:
        return "fixed"
    if resolved:
        return "fixed" if was_touched else "dismissed"
    return "ignored"


def devin_outcome(d, thread, was_touched):
    resolved = bool(thread["isResolved"]) if thread else bool(d.get("thread_resolved"))
    if was_touched:
        return "fixed"
    return "dismissed" if resolved else "ignored"


def resolution_rate(outcomes):
    """fixed / (fixed + ignored + dismissed); None when nothing has closed."""
    closed = [o for o in outcomes if o in ("fixed", "ignored", "dismissed")]
    return round(closed.count("fixed") / len(closed), 3) if closed else None


def sync_pr(st, gh, repo, number, log=print):
    info, threads = pr_threads(gh, number)
    by_comment = {t["comments"]["nodes"][0].get("databaseId"): t for t in threads}
    by_fp = {stationed_fp(t["comments"]["nodes"][0].get("body")): t for t in threads
             if source(t["comments"]["nodes"][0]) == "stationed"}
    # Unguarded: a failed write must stop the sync before the PR is marked merged, so the next run retries it.
    st.insert("feedback", feedback_rows(repo, number, threads), "external_id", True)
    st.insert("devin_findings", devin_thread_rows(repo, number, threads), "repo,pr,comment_id")
    for fp, t in by_fp.items():
        st.update("findings", {"repo": repo, "pr": number, "fp": fp},
                  {"comment_id": t["comments"]["nodes"][0].get("databaseId"),
                   "thread_resolved": bool(t["isResolved"]), "updated_at": store.now_iso()})
    pr_row = {"head_sha": info["head_sha"], "synced_at": store.now_iso()}
    if info["state"] == "OPEN":
        st.update("prs", {"repo": repo, "pr": number}, pr_row)
        return None
    merged = info["state"] == "MERGED"
    found = st.select("findings", {"repo": repo, "pr": number, "posted": True, "outcome": "is.null"})
    theirs = st.select("devin_findings", {"repo": repo, "pr": number, "outcome": "is.null"})
    outcomes, changes, files = [], {}, {}
    for f in found:
        t = by_fp.get(f["fp"]) or by_comment.get(f.get("comment_id"))
        if merged:
            sha = f.get("head_sha")
            if sha not in changes:
                changes[sha] = changed_since(gh, sha, info["head_sha"])
            out = stationed_outcome(f, t, touched(f, changes[sha], t),
                                    anchor_present(gh, f["file"], info["head_sha"], f.get("anchor"), files))
        else:
            out = "pr_closed"
        outcomes.append(out)
        st.update("findings", {"id": f["id"]}, {"outcome": out, "resolved_at": info["merged_at"] or store.now_iso(),
                                                 "updated_at": store.now_iso(),
                                                 **({"state": out} if out in ("fixed", "dismissed") else {})})
    for d in theirs:
        t = by_comment.get(d.get("comment_id"))
        if merged:
            sha = d.get("head_sha")
            if sha not in changes:
                changes[sha] = changed_since(gh, sha, info["head_sha"])
            out = devin_outcome(d, t, touched(d, changes[sha], t))
        else:
            out = "pr_closed"
        st.update("devin_findings", {"id": d["id"]}, {"outcome": out, "updated_at": store.now_iso(),
                                                       "resolved_at": info["merged_at"] or store.now_iso()})
    st.update("prs", {"repo": repo, "pr": number}, dict(pr_row, state="merged" if merged else "closed",
                                                        merged_at=info["merged_at"]))
    rate = resolution_rate(outcomes)
    log(f"outcomes {repo}#{number}: {info['state'].lower()}, {len(found)} Stationed / {len(theirs)} Devin closed"
        + (f", resolution {rate:.0%}" if rate is not None else ""))
    return rate


def sync_all(st, token, log=print, github=GitHub):
    # Least recently synced first, so PRs beyond MAX_PRS rotate in instead of starving.
    prs = st.select("prs", {"state": "open", "order": "synced_at.asc.nullsfirst"}, limit=MAX_PRS)
    clients = {}
    for p in prs:
        gh = clients.setdefault(p["repo"], github(token, p["repo"]))
        try:
            sync_pr(st, gh, p["repo"], p["pr"], log)
        except Exception as e:  # noqa: BLE001 - one PR must not stop the sync
            log(f"outcomes {p['repo']}#{p['pr']} failed: {redact(str(e))[:300]}")
    return len(prs)


def cron(log=print, environ=None):
    """Modal schedule entry: sync outcomes (when SR_GITHUB_TOKEN is set), then run the detectors."""
    environ = os.environ if environ is None else environ
    st = store.from_env(log, environ)
    if st is None:
        log("outcomes: store not configured; skipping")
        return
    token = environ.get("SR_GITHUB_TOKEN")
    if token:
        st.safe("outcome sync", sync_all, st, token, log)
    else:
        log("outcomes: SR_GITHUB_TOKEN not set; skipping the GitHub sync")
    st.safe("detectors", detectors.run, st, log)
    for row in st.safe("summary", st.rpc, "repo_summary", {"days": 30}, default=None) or []:
        log(f"summary {row['repo']}: resolution {row.get('resolution_rate')}, devin {row.get('devin_resolution_rate')}")
