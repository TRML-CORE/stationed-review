"""Extra review context from the base branch (wiki, past incidents) and Linear (Done when)."""
import json
import os
import re
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

from . import gitctx

LINEAR_API = "https://api.linear.app/graphql"
WIKI_ROOT = ".stationed/context.md"
DOCS_PREFIX = "docs/"
PER_FILE_CAP = 8000
LINEAR_CAP = 2000
SKIP_PREFIXES = {"CWE", "CVE", "UTF", "SHA", "RFC", "ISO", "HTTP"}
TITLE_ISSUE = re.compile(r"\b([A-Z]{2,10}-\d{1,6})\b")
BRANCH_ISSUE = re.compile(r"(?:^|[/_\-])([A-Za-z]{2,10}-\d{1,6})(?:$|[/_\-])")
DONE_WHEN = re.compile(r"^\s*#{0,6}\s*\*{0,2}Done when:?\*{0,2}\s*(.*)$", re.I)
NEXT_SECTION = re.compile(r"^\s*(?:#{1,6}\s+\S|---+\s*$|\*{0,2}[A-Z][A-Za-z ]{1,30}:\*{0,2}\s*$)")


def _safe_doc_path(path):
    p = str(path or "").strip().lstrip("/")
    if not p.startswith(DOCS_PREFIX) or ".." in Path(p).parts:
        return None
    return p


def load_wiki(repo_dir, base_ref, cfg):
    """Read `.stationed/context.md` and up to N `docs/` files from `base_ref`, size-capped."""
    max_files = max(0, int(cfg.get("context_max_files", 5)))
    remaining = max(0, int(cfg.get("context_max_chars", 20000)))
    paths = [WIKI_ROOT]
    added = 0
    for raw in cfg.get("context_files") or []:
        if added >= max_files:
            break
        p = _safe_doc_path(raw)
        if p and p not in paths:
            paths.append(p)
            added += 1
    out = {}
    for p in paths:
        if remaining <= 0:
            break
        text = gitctx.show(repo_dir, base_ref, p)
        if text and text.strip():
            chunk = text[:min(PER_FILE_CAP, remaining)]
            out[p] = chunk
            remaining -= len(chunk)
    return out


def past_incidents(repo_dir, base_ref, files, cfg):
    """Recent revert/fix commits touching `files` on `base_ref` (last N days, capped)."""
    days = max(1, int(cfg.get("incidents_days", 90)))
    cap = max(0, int(cfg.get("incidents_max", 10)))
    if not files or not cap:
        return []
    cmd = ["git", "-C", repo_dir, "log", base_ref, f"--since={days}.days.ago",
           "--regexp-ignore-case", "--extended-regexp", "--grep=revert|fix",
           f"--max-count={cap}", "--format=%h%x09%cs%x09%s", "--", *files[:50]]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0 or not r.stdout.strip():
        return []
    out = []
    for line in r.stdout.splitlines():
        parts = line.split("\t", 2)
        if len(parts) == 3:
            out.append({"sha": parts[0], "date": parts[1], "subject": parts[2][:200]})
    return out[:cap]


def extract_issue_id(title="", branch=""):
    for m in TITLE_ISSUE.finditer(str(title or "")):
        if m.group(1).split("-", 1)[0] not in SKIP_PREFIXES:
            return m.group(1)
    for m in BRANCH_ISSUE.finditer(str(branch or "")):
        ident = m.group(1).upper()
        if ident.split("-", 1)[0] not in SKIP_PREFIXES:
            return ident
    return None


def extract_done_when(description):
    """Extract the `Done when:` section from a Linear issue description."""
    lines = str(description or "").splitlines()
    out, inside = [], False
    for line in lines:
        if not inside:
            m = DONE_WHEN.match(line)
            if m:
                inside = True
                if m.group(1).strip():
                    out.append(m.group(1).strip())
            continue
        if NEXT_SECTION.match(line):
            break
        out.append(line.rstrip())
    return "\n".join(out).strip()[:LINEAR_CAP]


def fetch_linear(pr, cfg, api_key=None, endpoint=LINEAR_API):
    """Fetch the Linear issue's `Done when:` section (read-only GraphQL). Degrades to None."""
    if not cfg.get("linear_enabled", True):
        return None
    key = api_key if api_key is not None else os.environ.get("LINEAR_API_KEY", "")
    if not key:
        return None
    head_repo = ((pr.get("head") or {}).get("repo") or {}).get("full_name")
    base_repo = ((pr.get("base") or {}).get("repo") or {}).get("full_name")
    if head_repo != base_repo:  # a fork's author could name any private issue and have it quoted publicly
        return None
    branch = (pr.get("head") or {}).get("ref") or pr.get("head_ref") or ""
    ident = extract_issue_id(pr.get("title") or "", branch)
    if not ident:
        return None
    query = "query($id:String!){issue(id:$id){identifier title description}}"
    body = json.dumps({"query": query, "variables": {"id": ident}}).encode()
    req = urllib.request.Request(endpoint, data=body, method="POST", headers={
        "Authorization": key, "Content-Type": "application/json", "User-Agent": "stationed-review"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read() or b"{}")
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        return None
    issue = (data.get("data") or {}).get("issue")
    if not isinstance(issue, dict):
        return None
    done = extract_done_when(issue.get("description") or "")
    if not done:
        return None
    return {"id": str(issue.get("identifier") or ident)[:32],
            "title": str(issue.get("title") or "")[:200], "done_when": done}


def gather(repo_dir, base_ref, files, pr, cfg):
    """Collect extra review context; every source degrades cleanly on missing data or error."""
    out = {"wiki": {}, "incidents": [], "linear": None}
    try:
        out["wiki"] = load_wiki(repo_dir, base_ref, cfg)
    except Exception:  # noqa: BLE001
        pass
    try:
        out["incidents"] = past_incidents(repo_dir, base_ref, files, cfg)
    except Exception:  # noqa: BLE001
        pass
    try:
        out["linear"] = fetch_linear(pr or {}, cfg)
    except Exception:  # noqa: BLE001
        pass
    return out
