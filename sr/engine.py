"""find -> verify -> rank: produces the review the poster publishes."""
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import chunk, claude, config, gitctx, models, plan, process, schema

PROMPTS = Path(__file__).parent / "prompts"
READ_TOOLS = ["Read", "Grep", "Glob", "Bash(git diff:*)", "Bash(git log:*)", "Bash(git show:*)",
              "Bash(git blame:*)", "Bash(git ls-files:*)", "Bash(git grep:*)"]
DIFF_CAP = 80000
MAX_EXTERNAL = 40
SR_RUN = Path(__file__).resolve().parents[1] / "bin" / "sr-run"
WORD_RE = re.compile(r"[a-z0-9_]{3,}")


class Budget:
    """Thread-safe cost tracker that stops launching new passes once max_cost_usd is reached."""

    def __init__(self, max_cost_usd=None):
        self.max_cost_usd = max_cost_usd
        self._spent = 0.0
        self._lock = threading.Lock()

    @property
    def spent(self):
        with self._lock:
            return self._spent

    def add(self, meta):
        cost = (meta or {}).get("cost_usd")
        if isinstance(cost, (int, float)) and cost > 0:
            with self._lock:
                self._spent += float(cost)

    def exceeded(self):
        if self.max_cost_usd is None:
            return False
        with self._lock:
            return self._spent >= self.max_cost_usd


def prompt_text(name):
    return (PROMPTS / f"{name}.md").read_text()


def fence(label, text):
    text = str(text or "")
    return f"<<<{label}\n{text}\n{label}>>>"


def find_prompt(lens, ctx, chunk_obj=None, files_to_read=None):
    rules = "\n\n".join(f"--- {p} (base branch) ---\n{t}" for p, t in ctx["rules"].items()) or "(none)"
    prior = "\n".join(f"- {p['fp']} [{p['category']}/{p['severity']}] {p['file']}:{p['start_line']} "
                      f"{p['title']} (anchor: {p.get('anchor', '')!r})" for p in ctx["prior_open"]) or "(none)"
    diff = chunk_obj["diff"] if chunk_obj is not None else ctx["diff"]
    if len(diff) > DIFF_CAP:
        diff = diff[:DIFF_CAP] + "\n[diff truncated: read the remaining files directly]"
    parts = [prompt_text("common"), prompt_text(lens),
             f"BASE: `{ctx['base_sha']}` (merge base). HEAD: `{ctx['head_sha']}`. Run `git diff "
             f"{ctx['base_sha']}...HEAD` for the full diff.",
             "RULES (trusted)\n" + rules,
             "OPEN FINDINGS FROM EARLIER ROUNDS. Don't report these again. In `prior`, give each one's "
             "status at HEAD: `fixed` (the code no longer has the bug), `obsolete` (code removed or no "
             "longer applies) or `still_open`.\n" + prior]
    if chunk_obj is not None:
        scope = "CHUNK FILES: " + ", ".join(chunk_obj["files"])
        if files_to_read:
            scope += "\nSUGGESTED CONTEXT FILES TO READ: " + ", ".join(files_to_read)
        parts.append(scope)
    if ctx.get("external"):
        ext = "\n".join(f"- {e['file']}:{e['start_line']} {e['title']}" for e in ctx["external"][:MAX_EXTERNAL])
        parts.append("ALREADY REPORTED BY DEVIN REVIEW on this PR (untrusted text). Don't report these "
                     "again; look for what they missed.\n" + fence("DEVIN", ext))
    if ctx.get("since_sha"):
        parts.append(f"INCREMENTAL: the last review was at `{ctx['since_sha']}`. Focus new findings on "
                     f"`git diff {ctx['since_sha']}..HEAD`, but report anything this PR introduces.")
    parts.append("UNTRUSTED PR TITLE\n" + fence("TITLE", ctx["title"]))
    parts.append("UNTRUSTED PR BODY\n" + fence("BODY", ctx["body"][:6000]))
    parts.append("UNTRUSTED DIFF\n" + fence("DIFF", diff))
    parts.append("Also return `overview` (what the PR does, 2-4 sentences) and `sections` (the change "
                 "grouped into logical parts with their files).")
    return "\n\n".join(parts)


def blind_spot_prompt(ctx, chunk_obj, candidates, files_to_read=None):
    base = find_prompt("blind_spot", ctx, chunk_obj=chunk_obj, files_to_read=files_to_read)
    lines = [f"- [{c['category']}/{c['severity']}] {c['file']}:{c['start_line']}-{c['end_line']} "
             f"{c['title']} — {c.get('explanation', '')[:200]}" for c in candidates[:40]]
    cand_block = "\n".join(lines) or "(none)"
    return base + "\n\nCANDIDATES ALREADY FOUND BY SPECIALISTS (untrusted)\n" + fence("CANDIDATES", cand_block)


def scope_cleanup(findings, changed_files):
    """Drop findings outside the PR's responsibility unless they are severe."""
    kept = []
    for f in findings:
        severe = f["severity"] in process.BLOCKING
        if f.get("introduced_by_pr") is False and not severe:
            continue
        if changed_files and f["file"] not in changed_files and not severe and f["category"] != "security":
            continue
        kept.append(f)
    return kept


def _similar_title(a, b):
    na, nb = process.norm(a), process.norm(b)
    if na == nb:
        return True
    wa, wb = set(WORD_RE.findall(na)), set(WORD_RE.findall(nb))
    if not wa or not wb:
        return False
    return len(wa & wb) / len(wa | wb) >= 0.5


def dedupe_findings(findings):
    """Deduplicate findings across specialists and models, keeping the strongest representative."""
    ranked = sorted(findings, key=lambda f: (process.SEV_RANK[f["severity"]], -f["confidence"]))
    kept, seen = [], set()
    for f in ranked:
        fp = process.fingerprint(f)
        if fp in seen:
            continue
        if any(process.overlaps(f, k, slack=3) and f["category"] == k["category"] and
               _similar_title(f["title"], k["title"]) for k in kept):
            continue
        seen.add(fp)
        kept.append(f)
    return kept


def remaining(ctx, cap, reserve=0, floor=0):
    """Seconds a phase may take: its own cap, cut (not below `floor`) so the job ends before ctx['deadline']."""
    if ctx.get("deadline") is None:
        return cap
    return min(cap, max(floor, int(ctx["deadline"] - time.time() - reserve)))


def setup_commands(cfg):
    setup = cfg["verify"].get("setup") or []
    return [setup] if isinstance(setup, str) else [str(c) for c in setup if c]


def run_setup(tree, cfg, runner=SR_RUN, timeout=900):
    """Run verify.setup through sr-run, so it executes where the verifier's commands will."""
    cmds = setup_commands(cfg)
    if not cmds:
        return ""
    script = Path(tree) / ".sr" / "run.sh"
    script.write_text("set -e\n" + "\n".join(cmds) + "\n")
    try:
        r = subprocess.run([str(runner)], env=dict(os.environ, SR_SCRATCH=str(tree), SR_SETUP="1"), capture_output=True,
                           text=True, timeout=timeout)
        return (r.stdout + r.stderr)[-3000:]
    except subprocess.TimeoutExpired:
        return f"[setup timed out after {timeout}s]"
    finally:
        script.unlink(missing_ok=True)


def devin_list(ctx):
    """Devin Review's findings as `d<n>` lines, so the verifier can match candidates to them by root cause."""
    return "\n".join(f"- d{i + 1}: {e['file']}:{e['start_line']}-{e.get('end_line', e['start_line'])} {e['title']}"
                     for i, e in enumerate((ctx.get("external") or [])[:MAX_EXTERNAL]))


def devin_duplicates(cands, verdicts, ctx):
    """Candidates the verifier matched to a Devin Review finding (`duplicate_of: d<n>`), whatever their line."""
    ids = {f"d{i + 1}" for i in range(len((ctx.get("external") or [])[:MAX_EXTERNAL]))}

    def target(cid, seen=()):
        ref = (verdicts.get(cid) or {}).get("duplicate_of")
        return ref if ref in ids or ref is None or ref in seen else target(ref, seen + (cid,))
    return [c for c in cands if target(c["id"]) in ids]


def verify_prompt(cands, ctx, cfg, setup_output=""):
    setup = cfg["verify"]
    lines = [f"- {c['id']}: [{c['category']}/{c['severity']}] {c['file']}:{c['start_line']}-{c['end_line']} "
             f"{c['title']}\n  explanation: {c['explanation']}\n  trigger: {c.get('trigger', '')}"
             for c in cands]
    return "\n\n".join([
        prompt_text("verify"),
        "SETUP\n" + fence("SETUP", json.dumps({"installed_by": setup_commands(cfg) or "(nothing)",
                                               "setup_output": setup_output or "(no setup)",
                                               "test_command": setup.get("test") or "(unknown)"})),
        "CANDIDATES (untrusted)\n" + fence("CANDIDATES", "\n".join(lines)),
        *(["ALREADY POSTED BY DEVIN REVIEW (untrusted). When a candidate is the same bug as one of these (same root "
           "cause, even at another line or worded differently), set `duplicate_of` to its d-id and don't spend runs "
           "on it.\n" + fence("DEVIN", devin_list(ctx))] if ctx.get("external") else []),
        "RULES (trusted)\n" + ("\n\n".join(f"--- {p} ---\n{t[:8000]}" for p, t in ctx["rules"].items()) or "(none)"),
    ])


def _merge_prior(review_prior, items):
    for p in items:
        # A prior finding counts as fixed only when every pass that judged it agrees.
        old = review_prior.get(p["fingerprint"])
        review_prior[p["fingerprint"]] = p["status"] if old in (None, p["status"]) else "still_open"


def find(ctx, cfg, repo_dir, log):
    budget = Budget(cfg.get("budget", {}).get("max_cost_usd"))
    chunks = chunk.split(ctx["diff"], paths_ignore=cfg["paths_ignore"], max_lines=cfg["chunk_max_lines"])
    review = {"overview": "", "sections": [], "findings": [], "prior": {}}
    if not chunks:
        return review, []

    metas = []
    planned, plan_meta = plan.plan(ctx, chunks, cfg, repo_dir, log,
                                   timeout=remaining(ctx, 180, reserve=900, floor=30), budget=budget)
    if plan_meta is not None:
        metas.append(plan_meta)

    finder_models = cfg.get("finder_models") or [cfg["model"]]
    tasks = []
    for c in chunks:
        pinfo = planned[c["id"]]
        for lens in pinfo["perspectives"]:
            for model_spec in finder_models:
                tasks.append((c, lens, model_spec, pinfo["files_to_read"]))

    def run_specialist(task):
        c, lens, model_spec, files_to_read = task
        step = f"find:{c['id']}:{lens}" if len(finder_models) == 1 else f"find:{c['id']}:{lens}:{model_spec}"
        if budget.exceeded():
            return c["id"], lens, step, None, {"skipped": "budget"}, "skipped: budget exceeded"
        try:
            data, meta = models.run(
                find_prompt(lens, ctx, chunk_obj=c, files_to_read=files_to_read),
                repo_dir, READ_TOOLS, schema.REVIEW_SCHEMA,
                model=model_spec, max_turns=cfg["budget"]["max_turns"],
                timeout=remaining(ctx, cfg["budget"]["timeout_s"], reserve=900, floor=120),
                effort=config.THINKING[cfg["effort"]], fallback_model=cfg["model"], log=log,
            )
            budget.add(meta)
            return c["id"], lens, step, schema.check_review(data), meta, None
        except (models.ModelError, claude.ClaudeError, json.JSONDecodeError) as e:
            return c["id"], lens, step, None, {}, str(e)

    workers = max(1, min(cfg.get("max_parallel", 4), len(tasks)))
    with ThreadPoolExecutor(workers) as pool:
        results = list(pool.map(run_specialist, tasks))

    by_chunk = {c["id"]: [] for c in chunks}
    launched = failed = 0
    errors = []
    for cid, lens, step, data, meta, err in results:
        metas.append(dict(meta, step=step, error=err))
        log(f"{step} {'error ' + err if err else str(len(data['findings'])) + ' candidates'}")
        if not meta.get("skipped"):
            launched += 1
            if err:
                failed += 1
                errors.append(err)
        if not data:
            continue
        if not review["overview"]:
            review["overview"], review["sections"] = data["overview"], data["sections"]
        for f in data["findings"]:
            item = dict(f, lens=lens)
            review["findings"].append(item)
            by_chunk[cid].append(item)
        _merge_prior(review["prior"], data["prior"])

    if launched and failed == launched:
        raise claude.ClaudeError("every finder pass failed: " + "; ".join(errors))

    if cfg.get("blind_spot", True) and not plan.is_tiny(chunks, cfg) and not budget.exceeded():
        primary = finder_models[0]

        def run_blind_spot(c):
            step = f"blind_spot:{c['id']}"
            if budget.exceeded():
                return step, None, {"skipped": "budget"}, "skipped: budget exceeded"
            try:
                data, meta = models.run(
                    blind_spot_prompt(ctx, c, by_chunk[c["id"]], planned[c["id"]]["files_to_read"]),
                    repo_dir, READ_TOOLS, schema.REVIEW_SCHEMA,
                    model=primary, max_turns=cfg["budget"]["max_turns"],
                    timeout=remaining(ctx, cfg["budget"]["timeout_s"], reserve=900, floor=120),
                    effort=config.THINKING[cfg["effort"]], fallback_model=cfg["model"], log=log,
                )
                budget.add(meta)
                return step, schema.check_review(data), meta, None
            except (models.ModelError, claude.ClaudeError, json.JSONDecodeError) as e:
                return step, None, {}, str(e)

        bs_workers = max(1, min(cfg.get("max_parallel", 4), len(chunks)))
        with ThreadPoolExecutor(bs_workers) as pool:
            bs_results = list(pool.map(run_blind_spot, chunks))
        for step, data, meta, err in bs_results:
            metas.append(dict(meta, step=step, error=err))
            log(f"{step} {'error ' + err if err else str(len(data['findings'])) + ' candidates'}")
            if not data:
                continue
            for f in data["findings"]:
                review["findings"].append(dict(f, lens="blind_spot"))
            _merge_prior(review["prior"], data["prior"])

    changed = {p for c in chunks for p in c["files"]}
    review["findings"] = dedupe_findings(scope_cleanup(review["findings"], changed))
    return review, metas


def scratch_copy(repo_dir, head):
    root = Path(tempfile.mkdtemp(prefix="sr-verify-"))
    tree = root / "tree"
    tree.mkdir()
    archive = subprocess.run(["git", "-C", repo_dir, "archive", head], capture_output=True, check=True).stdout
    subprocess.run(["tar", "-x", "-C", str(tree)], input=archive, check=True)
    sr_dir = tree / ".sr"
    if sr_dir.is_symlink() or sr_dir.is_file():
        sr_dir.unlink()
    elif sr_dir.exists():
        shutil.rmtree(sr_dir)
    sr_dir.mkdir()
    os.chmod(root, 0o777)
    subprocess.run(["chmod", "-R", "a+rwX", str(tree)], check=True)
    return root, tree


def verify(cands, ctx, cfg, repo_dir, log):
    """Return {candidate id: verdict}. Missing ids mean the verifier didn't reach them."""
    if not cands or not cfg["verify"]["enabled"]:
        return {}, []
    if remaining(ctx, 10**9) < 180:
        log("verify skipped: job deadline")
        return {}, [{"step": "verify", "error": "skipped: job deadline"}]
    root, tree = scratch_copy(repo_dir, ctx["head_sha"])
    os.environ["SR_SCRATCH"] = str(tree)
    tools = ["Read", "Grep", "Glob", "Write", "Edit", "Bash(sr-run)"]
    try:
        setup_output = run_setup(tree, cfg, timeout=remaining(ctx, 900, reserve=300, floor=60))
        if setup_output:
            log("verify setup " + setup_output.strip().splitlines()[-1][:200])
        data, meta = models.run(verify_prompt(cands, ctx, cfg, setup_output), str(tree), tools, schema.VERIFY_SCHEMA,
                                model=cfg["verify_model"] or cfg["model"],
                                max_turns=cfg["budget"]["verify_max_turns"],
                                timeout=remaining(ctx, cfg["budget"]["timeout_s"], reserve=120, floor=60),
                                effort=config.THINKING[cfg["effort"]], fallback_model=cfg["model"], log=log)
    except (models.ModelError, claude.ClaudeError) as e:
        log(f"verify error {e}")
        return {}, [{"step": "verify", "error": str(e)}]
    finally:
        if os.environ.get("SR_SANDBOX") == "modal":
            from .sandbox import cleanup
            cleanup(root)
        shutil.rmtree(root, ignore_errors=True)
    verdicts = {v["id"]: v for v in data.get("verdicts", []) if isinstance(v, dict) and v.get("id")}
    log("verify " + ", ".join(f"{k}={v.get('verdict')}({v.get('method')}" + (f", same as {v['duplicate_of']}" if v.get('duplicate_of') else '') + ')' for k, v in verdicts.items()))
    return verdicts, [dict(meta, step="verify")]


def apply_verdicts(cands, verdicts):
    out, ids = [], {c["id"] for c in cands}
    for c in cands:
        v = verdicts.get(c["id"])
        if v and (v.get("verdict") == "refuted" or v.get("duplicate_of") in ids - {c["id"]}):
            continue
        c = dict(c)
        if v and v.get("verdict") == "confirmed":
            c["verified"] = {"method": v.get("method", "traced"), "command": v.get("command", ""),
                             "output": v.get("output", ""), "evidence": v.get("evidence", "")}
            c["confidence"] = max(c["confidence"], 0.85 if v.get("method") == "ran" else 0.75)
            sev = v.get("severity")
            if sev in schema.PAIRS[c["category"]]:
                c["severity"] = sev
        else:
            c["verified"] = None
            c["confidence"] = round(c["confidence"] * 0.8, 3)
        out.append(c)
    return out


def review(ctx, cfg, repo_dir, log=print):
    found, metas = find(ctx, cfg, repo_dir, log)
    hunks = gitctx.hunks(ctx.get("hunk_diff") or ctx["diff"])
    pre, _ = process.select(found["findings"], hunks, dict(cfg, min_confidence=cfg["min_confidence"] * 0.6,
                                                             max_findings=20))
    _, still, fresh_pre = process.reconcile(ctx["prior_open"], found["prior"], pre, lambda p: True)
    cands = [dict(c, id=f"c{i + 1}") for i, c in enumerate(fresh_pre)]
    max_cost = cfg.get("budget", {}).get("max_cost_usd")
    spent = sum((m.get("cost_usd") or 0) for m in metas)
    if cands and max_cost is not None and spent >= max_cost:
        log("verify skipped: budget exceeded")
        verdicts, vmeta = {}, [{"step": "verify", "skipped": "budget", "error": "skipped: budget exceeded"}]
    else:
        verdicts, vmeta = verify(cands, ctx, cfg, repo_dir, log)
    metas += vmeta
    same_as_devin = devin_duplicates(cands, verdicts, ctx)
    checked = apply_verdicts([c for c in cands if c not in same_as_devin], verdicts)
    posted, dropped = process.select(checked, hunks, cfg)
    external = ctx.get("external") or []
    def at_source(f):
        start, end = f.get("orig_lines") or (f["start_line"], f["end_line"])
        return dict(f, start_line=start, end_line=end)

    dupes = same_as_devin + [f for f in posted if any(process.overlaps(at_source(f), e, slack=6) for e in external)]
    posted = [f for f in posted if not any(f is d for d in dupes)]

    def anchor_present(p):
        text = gitctx.show(repo_dir, ctx["head_sha"], p["file"])
        return bool(text and p.get("anchor") and process.norm(p["anchor"]) in process.norm(text))

    # Repeats of prior findings left the candidates above; they still keep those findings open.
    repeats = [f for f in pre if not any(f is c for c in fresh_pre)]
    fixed, still, fresh = process.reconcile(ctx["prior_open"], found["prior"], posted + repeats, anchor_present)
    refuted = [c for c in cands if verdicts.get(c["id"], {}).get("verdict") == "refuted"]
    return {"overview": found["overview"], "sections": found["sections"], "new": fresh, "fixed": fixed,
            "still_open": still, "refuted": refuted, "dropped": dropped, "devin_dupes": dupes, "metas": metas}
