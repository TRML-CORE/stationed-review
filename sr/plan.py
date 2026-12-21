"""Size gates and cheap planner pass: choose perspectives and context files per chunk."""
import json
import re
from pathlib import Path

from . import config, models

PROMPTS = Path(__file__).parent / "prompts"
PLAN_TOOLS = ["Glob", "Grep", "Read", "Bash(git ls-files:*)"]
PLAN_SCHEMA = {
    "type": "object",
    "required": ["chunks"],
    "properties": {
        "chunks": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["id", "perspectives"],
                "properties": {
                    "id": {"type": "string"},
                    "perspectives": {"type": "array", "items": {"enum": config.PERSPECTIVES}},
                    "files_to_read": {"type": "array", "items": {"type": "string"}},
                    "reason": {"type": "string"},
                },
            },
        },
    },
}
VALID_PERSPECTIVES = set(config.PERSPECTIVES)
REQUIRED = {"deep": ["correctness", "security"]}


def _fence(label, text):
    return f"<<<{label}\n{str(text or '')}\n{label}>>>"


def is_tiny(chunks, cfg):
    """Quick effort or PRs below `small_pr_lines` skip planning and run one correctness pass."""
    if cfg.get("effort") == "quick":
        return True
    total = sum(c.get("changed_lines", 0) for c in chunks)
    return total < cfg.get("small_pr_lines", 30)


def default_plan(chunks, cfg):
    lenses = ["correctness"] if is_tiny(chunks, cfg) else list(config.LENSES.get(cfg.get("effort", "standard"), ["correctness"]))
    return {c["id"]: {"perspectives": list(lenses), "files_to_read": []} for c in chunks}


def _chunk_summary(chunk):
    headers = []
    for line in chunk.get("diff", "").splitlines():
        if line.startswith(("diff --git ", "--- ", "+++ ", "@@ ")):
            headers.append(line)
        if len(headers) >= 40:
            headers.append("... [truncated]")
            break
    files = ", ".join(chunk.get("files", []))
    return f"Chunk `{chunk['id']}` ({chunk.get('changed_lines', 0)} changed lines): {files}\n" + "\n".join(headers)


def plan_prompt(ctx, chunks):
    rules = "\n".join(f"- {p}" for p in (ctx.get("rules") or {})) or "(none)"
    summaries = "\n\n".join(_chunk_summary(c) for c in chunks)[:20000]
    return "\n\n".join([
        (PROMPTS / "planner.md").read_text(),
        "RULES FILES (trusted)\n" + rules,
        "UNTRUSTED PR TITLE\n" + _fence("TITLE", ctx.get("title", "")),
        "UNTRUSTED PR BODY\n" + _fence("BODY", (ctx.get("body") or "")[:3000]),
        "UNTRUSTED CHUNKS\n" + _fence("CHUNKS", summaries),
    ])


PATH_RE = re.compile(r"[\w@+.\-/]{1,200}")


def _is_path(p, repo_dir=None):
    """A file in the checkout (or path-shaped without one), never free text the planner was talked into."""
    if not isinstance(p, str) or not p or len(p) > 200 or p.startswith(("/", "..")) or "/../" in p:
        return False
    if repo_dir is None:
        return bool(PATH_RE.fullmatch(p))
    try:
        root = Path(repo_dir).resolve()
        f = (root / p).resolve()
        return f.is_file() and root in f.parents
    except (OSError, ValueError, RuntimeError):  # NUL byte, symlink loop, unreadable
        return False


def _clean_paths(paths, repo_dir=None):
    out = []
    for p in paths or []:
        if _is_path(p, repo_dir) and p not in out:
            out.append(p)
        if len(out) >= 8:
            break
    return out


def check_plan(data, chunks, cfg, repo_dir=None):
    """Normalise planner output, falling back to default lenses for any missing chunk."""
    fallback = default_plan(chunks, cfg)
    if not isinstance(data, dict) or not isinstance(data.get("chunks"), list):
        return fallback
    by_id = {c["id"]: c for c in data["chunks"] if isinstance(c, dict) and isinstance(c.get("id"), str)}
    out = {}
    for c in chunks:
        cid = c["id"]
        entry = by_id.get(cid)
        if not entry:
            out[cid] = fallback[cid]
            continue
        seen, persp = set(), []
        for p in entry.get("perspectives") or []:
            if isinstance(p, str) and p in VALID_PERSPECTIVES and p not in seen:
                seen.add(p)
                persp.append(p)
        if not persp:
            persp = fallback[cid]["perspectives"]
        # PR text reaches the planner: it may add lenses, never drop correctness or deep effort's security.
        required = REQUIRED.get(cfg.get("effort"), ["correctness"])  # first, so a budget cut skips extras
        persp = required + [p for p in persp if p not in required]
        out[cid] = {"perspectives": persp, "files_to_read": _clean_paths(entry.get("files_to_read"), repo_dir)}
    return out


def plan(ctx, chunks, cfg, repo_dir, log=print, timeout=180, budget=None):
    """Return `(plan_by_chunk_id, meta_or_none)`. Never raises on planner errors."""
    if not chunks:
        return {}, None
    if is_tiny(chunks, cfg) or not cfg.get("planner_model"):
        return default_plan(chunks, cfg), None
    if budget is not None and budget.exceeded():
        log("plan skipped: budget exceeded")
        return default_plan(chunks, cfg), {"step": "plan", "skipped": "budget", "error": "budget exceeded"}
    try:
        data, meta = models.run(plan_prompt(ctx, chunks), repo_dir, PLAN_TOOLS, PLAN_SCHEMA,
                                model=cfg["planner_model"], max_turns=8, timeout=timeout, effort="low",
                                fallback_model=cfg["model"], log=log)
    except (models.ModelError, json.JSONDecodeError) as e:
        log(f"plan error {e}; using default perspectives")
        meta = dict(getattr(e, "meta", None) or {}, step="plan", error=str(e))
        if budget is not None:
            budget.add(meta)
        return default_plan(chunks, cfg), meta
    meta = dict(meta, step="plan", error=None)
    if budget is not None:
        budget.add(meta)
    planned = check_plan(data, chunks, cfg, repo_dir)
    summary = ", ".join(f"{cid}:{'+'.join(v['perspectives'])}" for cid, v in planned.items())
    log(f"plan {summary}")
    return planned, meta
