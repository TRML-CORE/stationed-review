"""Build an isolated evaluation corpus + separate answer keys from GitHub PRs and SZZ incidents."""
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from sr import devin, state
from .config import load_config, resolve_token

API = "https://api.github.com/graphql"
SR_INLINE = re.compile(r"<!--\s*stationed-review\s+(\{.*?\})\s*-->", re.S)
HTML_COMMENT = re.compile(r"<!--.*?-->", re.S)
HUNK_OLD = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+\d+(?:,\d+)? @@")
HUNK_NEW = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")

FIXED_RE = re.compile(
    r"\b(?:fixed|addressed|resolved|patched|updated to fix|remediated|resolved in)\b", re.I
)
NOT_FIXED_RE = re.compile(r"\b(?:not fixed|won'?t fix|didn'?t fix|unfixed)\b", re.I)
REJECTED_RE = re.compile(
    r"\b(?:won'?t fix|false positive|not a bug|intended|by design|dismiss(?:ed)?|rejected|"
    r"invalid|out of scope|incorrect|already handled|doesn'?t apply|not an issue|intentional)\b",
    re.I,
)
KNOWN_BOTS = {"trml-bridge", "vercel", "coderabbitai", "github-actions", "dependabot", "renovate"}

PR_FIELDS = """
  number title body state merged mergedAt
  baseRefName baseRefOid headRefOid
  mergeCommit { oid }
  commits(first: 100) { nodes { commit { oid committedDate } } }
  reviews(first: 50) { nodes { author { login } commit { oid } state } }
  reviewThreads(first: 100) {
    nodes {
      id isResolved isOutdated path line originalLine startLine originalStartLine
      comments(first: 20) {
        nodes {
          databaseId
          author { login }
          body
          commit { oid }
          originalCommit { oid }
          createdAt
        }
      }
    }
  }
  comments(first: 100) {
    nodes { databaseId author { login } body createdAt }
  }
"""


class GraphQLError(RuntimeError):
    def __init__(self, message, not_found=False, status=None):
        super().__init__(message)
        self.not_found = not_found
        self.status = status


class GraphQLClient:
    """Minimal GitHub GraphQL client with rate-limit handling (stdlib only)."""

    def __init__(self, token, api=API, sleep=time.sleep, clock=time.time):
        self.token, self.api, self.sleep, self.clock = token, api, sleep, clock

    def query(self, text, variables=None, retries=3):
        payload = json.dumps({"query": text, "variables": variables or {}}).encode()
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": "stationed-review-eval",
        }
        for attempt in range(retries):
            req = urllib.request.Request(self.api, data=payload, method="POST", headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=45) as resp:
                    body = json.loads(resp.read())
            except urllib.error.HTTPError as e:
                raw = e.read().decode(errors="replace")[:300]
                if e.code in (403, 429) and attempt + 1 < retries:
                    wait = _retry_wait(e.headers, self.clock)
                    self.sleep(min(wait, 120))
                    continue
                raise GraphQLError(f"HTTP {e.code}: {raw}", not_found=(e.code == 404), status=e.code) from None
            errors = body.get("errors") or []
            if errors and not body.get("data"):
                not_found = all(err.get("type") == "NOT_FOUND" for err in errors)
                raise GraphQLError(str(errors)[:300], not_found=not_found)
            data = body.get("data") or {}
            rl = data.get("rateLimit") or {}
            if isinstance(rl.get("remaining"), int) and rl["remaining"] < 50 and rl.get("resetAt"):
                wait = _iso_wait(rl["resetAt"], self.clock)
                if wait > 0:
                    self.sleep(min(wait, 120))
            return data, errors
        raise GraphQLError("exhausted GraphQL retries")


def _retry_wait(headers, clock):
    if headers and headers.get("Retry-After"):
        try:
            return max(1, float(headers["Retry-After"]))
        except ValueError:
            pass
    if headers and headers.get("X-RateLimit-Reset"):
        try:
            return max(1, float(headers["X-RateLimit-Reset"]) - clock() + 1)
        except ValueError:
            pass
    return 5


def _iso_wait(iso_str, clock):
    try:
        ts = datetime.fromisoformat(iso_str.replace("Z", "+00:00")).timestamp()
        return max(0, ts - clock() + 1)
    except (ValueError, TypeError):
        return 0


def build_batch_query(pr_numbers):
    """One batched GraphQL query fetching a page of PRs plus rateLimit."""
    aliases = "\n".join(f"    pr_{n}: pullRequest(number: {n}) {{{PR_FIELDS}}}" for n in pr_numbers)
    return (
        "query($owner:String!, $name:String!) {\n"
        "  rateLimit { remaining resetAt cost }\n"
        "  repository(owner: $owner, name: $name) {\n"
        f"{aliases}\n"
        "  }\n"
        "}"
    )


def fetch_prs(client, repo, pr_numbers, page_size=10):
    """Fetch PRs in batched GraphQL pages. Returns list of non-null PR dicts."""
    owner, name = repo.split("/", 1)
    out = []
    for i in range(0, len(pr_numbers), page_size):
        batch = pr_numbers[i:i + page_size]
        data, errors = client.query(build_batch_query(batch), {"owner": owner, "name": name})
        repo_data = data.get("repository")
        if repo_data is None:
            not_found = any(e.get("type") == "NOT_FOUND" for e in errors)
            raise GraphQLError(f"repository {repo} not accessible", not_found=not_found)
        for n in batch:
            pr = repo_data.get(f"pr_{n}")
            if pr:
                out.append(pr)
    return out


def clean_title(body):
    """Extract a readable single-line title from a review comment body."""
    text = HTML_COMMENT.sub("", body or "")
    for line in text.splitlines():
        s = line.strip().strip("*# 🔴🟡🟢🟥🟨🔍📝`").strip()
        if s and not s.startswith("<"):
            return s[:200]
    return ""


def _is_bot(login):
    low = (login or "").lower()
    return (
        not low
        or low.startswith(devin.BOT)
        or low.endswith("[bot]")
        or low in KNOWN_BOTS
    )


def _thread_lines(thread):
    end = thread.get("line") or thread.get("originalLine") or 1
    start = thread.get("startLine") or thread.get("originalStartLine") or end
    return int(start), int(end)


def touched_after(repo_dir, from_sha, head_sha, path, start_line, end_line, slack=3):
    """True when commits between from_sha and head_sha modified lines near [start_line, end_line]."""
    if not (repo_dir and from_sha and head_sha and from_sha != head_sha and path):
        return None
    r = subprocess.run(
        ["git", "-C", repo_dir, "diff", "-U0", "--no-color", f"{from_sha}..{head_sha}", "--", path],
        capture_output=True, text=True,
    )
    if r.returncode != 0:
        return None
    for line in r.stdout.splitlines():
        m = HUNK_OLD.match(line)
        if not m:
            continue
        s = int(m.group(1))
        c = int(m.group(2) if m.group(2) is not None else 1)
        e = s + max(c, 1) - 1
        if s - slack <= end_line and start_line <= e + slack:
            return True
    return False


def classify_devin_outcome(thread, pr_merged=True, later_touched=None):
    """Classify a Devin Review thread as fixed, rejected, or open_at_merge (or open)."""
    comments = (thread.get("comments") or {}).get("nodes") or []
    replies = [c.get("body") or "" for c in comments[1:]]
    reply_text = "\n".join(replies)
    says_rejected = bool(REJECTED_RE.search(reply_text))
    says_fixed = bool(FIXED_RE.search(reply_text)) and not bool(NOT_FIXED_RE.search(reply_text))

    if thread.get("isResolved"):
        if says_rejected and not says_fixed:
            return "rejected"
        if says_fixed or later_touched is True or (later_touched is None and thread.get("isOutdated")):
            return "fixed"
        return "rejected"
    if says_rejected:
        return "rejected"
    return "open_at_merge" if pr_merged else "open"


def extract_pr_case(repo, pr, repo_dir=None):
    """Split a GraphQL PR payload into (corpus_record, answer_key_record)."""
    number = int(pr["number"])
    case_id = f"{repo}#{number}"
    head_sha = pr["headRefOid"]
    base_sha = pr["baseRefOid"]
    pr_merged = bool(pr.get("merged") or pr.get("state") == "CLOSED")

    reviewed = []
    seen_commits = set()

    def add_commit(oid):
        if oid and oid not in seen_commits:
            seen_commits.add(oid)
            reviewed.append(oid)

    for node in (pr.get("commits") or {}).get("nodes") or []:
        add_commit(((node or {}).get("commit") or {}).get("oid"))
    for rev in (pr.get("reviews") or {}).get("nodes") or []:
        add_commit(((rev or {}).get("commit") or {}).get("oid"))

    devin_items, stationed_items, human_items = [], [], []
    stationed_fps = set()

    for idx, thread in enumerate((pr.get("reviewThreads") or {}).get("nodes") or []):
        comments = (thread.get("comments") or {}).get("nodes") or []
        if not comments:
            continue
        first = comments[0]
        author = ((first.get("author") or {}).get("login")) or ""
        body = first.get("body") or ""
        path = thread.get("path") or ""
        start, end = _thread_lines(thread)
        commit_oid = ((first.get("originalCommit") or first.get("commit") or {}).get("oid")) or head_sha
        add_commit(commit_oid)

        sr_match = SR_INLINE.search(body)
        if sr_match:
            try:
                meta = json.loads(sr_match.group(1))
            except json.JSONDecodeError:
                meta = {}
            fp = meta.get("fp") or f"inline-{idx}"
            if fp not in stationed_fps:
                stationed_fps.add(fp)
                stationed_items.append({
                    "key_id": f"{case_id}:stationed:{len(stationed_items) + 1}",
                    "source": "stationed",
                    "file": path,
                    "start_line": start,
                    "end_line": end,
                    "title": clean_title(body),
                    "body": HTML_COMMENT.sub("", body).strip()[:2000],
                    "fp": fp,
                    "category": meta.get("cat"),
                    "severity": meta.get("sev"),
                    "is_resolved": bool(thread.get("isResolved")),
                })
            continue

        if author.startswith(devin.BOT):
            touched = touched_after(repo_dir, commit_oid, head_sha, path, start, end)
            outcome = classify_devin_outcome(thread, pr_merged=pr_merged, later_touched=touched)
            devin_items.append({
                "key_id": f"{case_id}:devin:{len(devin_items) + 1}",
                "source": "devin",
                "file": path,
                "start_line": start,
                "end_line": end,
                "title": clean_title(body),
                "body": HTML_COMMENT.sub("", body).strip()[:2000],
                "commit_oid": commit_oid,
                "thread_id": thread.get("id"),
                "is_resolved": bool(thread.get("isResolved")),
                "is_outdated": bool(thread.get("isOutdated")),
                "outcome": outcome,
                "replies": [
                    {"author": ((c.get("author") or {}).get("login")) or "", "body": (c.get("body") or "")[:500]}
                    for c in comments[1:]
                ],
            })
            continue

        if not _is_bot(author):
            human_items.append({
                "key_id": f"{case_id}:human:{len(human_items) + 1}",
                "source": "human",
                "author": author,
                "file": path,
                "start_line": start,
                "end_line": end,
                "title": clean_title(body),
                "body": body.strip()[:2000],
                "is_resolved": bool(thread.get("isResolved")),
            })

    # Extract Stationed findings from its sticky summary state block too.
    for ic in (pr.get("comments") or {}).get("nodes") or []:
        body = ic.get("body") or ""
        if state.STICKY in body or state.MARK in body:
            parsed = state.parse(body)
            for f in parsed.get("findings") or []:
                fp = f.get("fp") or f"sticky-{len(stationed_items)}"
                if fp in stationed_fps:
                    continue
                stationed_fps.add(fp)
                stationed_items.append({
                    "key_id": f"{case_id}:stationed:{len(stationed_items) + 1}",
                    "source": "stationed",
                    "file": f.get("file", ""),
                    "start_line": int(f.get("start_line") or 1),
                    "end_line": int(f.get("end_line") or f.get("start_line") or 1),
                    "title": f.get("title", ""),
                    "body": f.get("title", ""),
                    "fp": fp,
                    "category": f.get("category"),
                    "severity": f.get("severity"),
                    "verified": f.get("verified"),
                })

    add_commit(head_sha)
    corpus = {
        "id": case_id,
        "kind": "pr",
        "repo": repo,
        "pr_number": number,
        "title": pr.get("title") or "",
        "body": (pr.get("body") or "")[:6000],
        "base_ref": pr.get("baseRefName") or "main",
        "base_sha": base_sha,
        "head_sha": head_sha,
        "reviewed_commits": reviewed,
        "merged_at": pr.get("mergedAt"),
    }
    answer_key = {
        "id": case_id,
        "repo": repo,
        "pr_number": number,
        "devin_findings": devin_items,
        "stationed_findings": stationed_items,
        "human_comments": human_items,
        "incident_findings": [],
    }
    return corpus, answer_key


def _changed_old_ranges(repo_dir, base_sha, fix_sha):
    """Return [(path, start, end)] of old-side lines modified/deleted by fix_sha relative to base_sha."""
    r = subprocess.run(
        ["git", "-C", repo_dir, "diff", "-U0", "--no-color", f"{base_sha}..{fix_sha}"],
        capture_output=True, text=True, check=True,
    )
    ranges, path = [], None
    for line in r.stdout.splitlines():
        if line.startswith("--- "):
            raw = line[4:]
            path = None if raw == "/dev/null" else raw.removeprefix("a/")
            continue
        m = HUNK_OLD.match(line)
        if m and path:
            start = int(m.group(1))
            count = int(m.group(2) if m.group(2) is not None else 1)
            if count > 0:
                ranges.append((path, start, start + count - 1))
    return ranges


def szz_introducing_commit(repo_dir, base_sha, fix_sha, fork_point=True):
    """SZZ: git blame old-side lines changed by a fix commit to find the introducing commit."""
    # A merged PR's base is the branch tip, which may be past the fork point: diff and blame from the fork.
    # An explicit fix_base_sha from the incident file is used as given (fork_point=False).
    if fork_point:
        mb = subprocess.run(["git", "-C", repo_dir, "merge-base", base_sha, fix_sha], capture_output=True, text=True)
        base_sha = mb.stdout.strip() if mb.returncode == 0 and mb.stdout.strip() else base_sha
    ranges = _changed_old_ranges(repo_dir, base_sha, fix_sha)
    counts = {}
    evidence = {}
    for path, start, end in ranges:
        r = subprocess.run(
            ["git", "-C", repo_dir, "blame", "--porcelain", "-w", f"-L{start},{end}", base_sha, "--", path],
            capture_output=True, text=True,
        )
        if r.returncode != 0:
            continue
        for ln in r.stdout.splitlines():
            parts = ln.split()
            if parts and len(parts[0]) == 40 and all(c in "0123456789abcdef" for c in parts[0]):
                sha = parts[0]
                if sha == "0" * 40:
                    continue
                counts[sha] = counts.get(sha, 0) + 1
                evidence.setdefault(sha, []).append((path, start, end))
    if not counts:
        return None, []
    winner = max(counts, key=lambda s: counts[s])
    return winner, evidence[winner]


def _associated_pr(client, repo, commit_sha):
    if client is None:
        return None
    owner, name = repo.split("/", 1)
    q = """query($o:String!, $n:String!, $oid:GitObjectID!) {
      rateLimit { remaining resetAt cost }
      repository(owner:$o, name:$n) {
        object(oid:$oid) {
          ... on Commit {
            associatedPullRequests(first: 5) {
              nodes { number title body baseRefName baseRefOid headRefOid mergedAt }
            }
          }
        }
      }
    }"""
    try:
        data, _ = client.query(q, {"o": owner, "n": name, "oid": commit_sha})
    except GraphQLError:
        return None
    nodes = (((data.get("repository") or {}).get("object") or {}).get("associatedPullRequests") or {}).get("nodes") or []
    return nodes[0] if nodes else None


def build_incident_case(repo, incident, repo_dir, client=None):
    """Build an incident corpus case + answer key from a fix PR or fix_sha using SZZ git blame."""
    fix_pr = incident.get("fix_pr")
    fix_sha = incident.get("fix_sha")
    fix_base = incident.get("fix_base_sha")
    if fix_pr and (not fix_sha or not fix_base) and client is not None:
        prs = fetch_prs(client, repo, [int(fix_pr)], page_size=1)
        if prs:
            fix_sha = fix_sha or prs[0]["headRefOid"]
            fix_base = fix_base or prs[0]["baseRefOid"]
    if not fix_sha:
        raise ValueError("incident requires fix_sha or fix_pr with GraphQL access")
    if not fix_base:
        fix_base = subprocess.run(
            ["git", "-C", repo_dir, "rev-parse", f"{fix_sha}^"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()

    intro_sha, locations = szz_introducing_commit(repo_dir, fix_base, fix_sha,
                                                  fork_point=not incident.get("fix_base_sha"))
    if not intro_sha:
        return None, None
    intro_pr = _associated_pr(client, repo, intro_sha)
    if intro_pr:
        case_base = intro_pr["baseRefOid"]
        case_head = intro_pr["headRefOid"]
        pr_number = int(intro_pr["number"])
        title = intro_pr.get("title") or ""
        body = (intro_pr.get("body") or "")[:6000]
        base_ref = intro_pr.get("baseRefName") or "main"
        merged_at = intro_pr.get("mergedAt")
    else:
        case_base = subprocess.run(
            ["git", "-C", repo_dir, "rev-parse", f"{intro_sha}^"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        case_head = intro_sha
        pr_number = None
        title = incident.get("title") or f"Introducing commit {intro_sha[:8]}"
        body = ""
        base_ref = "main"
        merged_at = None

    tag = f"incident-{fix_pr}" if fix_pr else f"incident-{fix_sha[:8]}"
    case_id = f"{repo}#{tag}"
    file_path, start_line, end_line = locations[0]
    corpus = {
        "id": case_id,
        "kind": "incident",
        "repo": repo,
        "pr_number": pr_number,
        "title": title,
        "body": body,
        "base_ref": base_ref,
        "base_sha": case_base,
        "head_sha": case_head,
        "reviewed_commits": [case_head],
        "merged_at": merged_at,
    }
    answer_key = {
        "id": case_id,
        "repo": repo,
        "pr_number": pr_number,
        "devin_findings": [],
        "stationed_findings": [],
        "human_comments": [],
        "incident_findings": [{
            "key_id": f"{case_id}:incident:1",
            "source": "incident",
            "outcome": "incident",
            "file": file_path,
            "start_line": start_line,
            "end_line": end_line,
            "title": incident.get("description") or f"Bug fixed in {fix_pr or fix_sha[:8]}",
            "body": incident.get("description") or f"Introduced by {intro_sha[:8]}, fixed in {fix_pr or fix_sha[:8]}",
            "introducing_sha": intro_sha,
            "fix_pr": fix_pr,
            "fix_sha": fix_sha,
        }],
    }
    return corpus, answer_key


def split_rounds(corpus, key):
    """One case per commit Devin reviewed, so each replay sees the code its findings were raised on.

    Findings fixed later in the PR are gone from the final head; replaying only the head would score
    bugs that no longer exist. Stationed and human items stay with the last round.
    """
    order = {sha: i for i, sha in enumerate(corpus.get("reviewed_commits") or [])}
    rounds = sorted({d.get("commit_oid") or corpus["head_sha"] for d in key.get("devin_findings") or []},
                    key=lambda sha: order.get(sha, len(order)))
    if not rounds or rounds == [corpus["head_sha"]]:
        return [(corpus, key)]
    # The current head is always the last round, even when a rebase left an obsolete commit later in the order.
    rounds = [sha for sha in rounds if sha != corpus["head_sha"]] + [corpus["head_sha"]]
    out = []
    for i, sha in enumerate(rounds):
        last = i == len(rounds) - 1
        cid = corpus["id"] if last and sha == corpus["head_sha"] else f"{corpus['id']}@{sha[:7]}"
        c = dict(corpus, id=cid, head_sha=sha)
        k = dict(key, id=cid,
                 devin_findings=[d for d in key.get("devin_findings") or []
                                 if (d.get("commit_oid") or corpus["head_sha"]) == sha],
                 stationed_findings=key.get("stationed_findings") if last else [],
                 human_comments=key.get("human_comments") if last else [])
        out.append((c, k))
    return out


def write_jsonl(path, records):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        for rec in records:
            f.write(json.dumps(rec, sort_keys=True) + "\n")


def read_jsonl(path):
    with open(path) as f:
        return [json.loads(line) for line in f if line.strip()]


def build_corpus(
    config_path=None,
    out_dir="eval_out",
    page_size=10,
    repo_dirs=None,
    client_factory=None,
    log=print,
):
    """Build corpus.jsonl and answer_keys.jsonl from config."""
    cfg = load_config(config_path)
    repo_dirs = repo_dirs or {}
    corpus_rows, key_rows = [], []

    for entry in cfg.get("repos") or []:
        repo = entry["repo"]
        pr_nums = entry.get("prs") or []
        optional = bool(entry.get("optional"))
        if not pr_nums:
            log(f"skip {repo}: no PR numbers configured")
            continue
        token = resolve_token(entry)
        if not token:
            if optional:
                log(f"skip optional {repo}: missing token ({entry.get('token_env') or 'GITHUB_TOKEN'})")
                continue
            raise RuntimeError(f"missing GitHub token for {repo}")
        client = client_factory(token, repo) if client_factory else GraphQLClient(token)
        try:
            prs = fetch_prs(client, repo, pr_nums, page_size=page_size)
        except GraphQLError as e:
            if optional and (e.not_found or e.status == 404):
                log(f"skip optional {repo}: 404 / not accessible")
                continue
            raise
        for pr in prs:
            for c, k in split_rounds(*extract_pr_case(repo, pr, repo_dir=repo_dirs.get(repo))):
                corpus_rows.append(c)
                key_rows.append(k)
        log(f"built {len(prs)} cases from {repo}")

    for inc in cfg.get("incidents") or []:
        repo = inc["repo"]
        local_dir = inc.get("repo_dir") or repo_dirs.get(repo)
        if not local_dir or not os.path.isdir(local_dir):
            if inc.get("optional"):
                log(f"skip optional incident for {repo}: missing local repo checkout")
                continue
            raise RuntimeError(f"incident for {repo} requires a local git checkout in repo_dirs")
        token = resolve_token(inc)
        client = (client_factory(token, repo) if client_factory else GraphQLClient(token)) if token else None
        c, k = build_incident_case(repo, inc, local_dir, client=client)
        if c and k:
            corpus_rows.append(c)
            key_rows.append(k)
            log(f"built incident case {c['id']}")

    out = Path(out_dir)
    corpus_path = out / "corpus.jsonl"
    keys_path = out / "answer_keys.jsonl"
    write_jsonl(corpus_path, corpus_rows)
    write_jsonl(keys_path, key_rows)
    return {"corpus": str(corpus_path), "answer_keys": str(keys_path), "count": len(corpus_rows)}
