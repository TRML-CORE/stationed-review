"""Post-processing: filter, place in the diff, fingerprint, dedupe, rank, track rounds."""
import fnmatch
import hashlib
import re

SEV_RANK = {"critical": 0, "severe": 1, "warning": 2, "non_severe": 3, "investigate": 4, "informational": 5}
BLOCKING = {"severe", "critical"}
NIT_SEVERITIES = {"non_severe", "informational"}


def tag(f):
    """Classify a finding as Important, Nit, or Pre-existing."""
    if not f.get("introduced_by_pr", True):
        return "Pre-existing"
    if f.get("severity") in NIT_SEVERITIES:
        return "Nit"
    return "Important"


def norm(text, digits=False):
    text = re.sub(r"\s+", " ", str(text or "").strip().lower())
    return re.sub(r"\d+", "", text) if digits else text


def fingerprint(f):
    key = "|".join([f["category"], f["file"], norm(f.get("anchor")), norm(f["title"], digits=True)])
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def match_path(path, pattern):
    if fnmatch.fnmatch(path, pattern):
        return True
    return pattern.startswith("**/") and fnmatch.fnmatch(path, pattern[3:])


def ignored(path, patterns):
    return any(match_path(path, p) for p in patterns)


def sensitive_files(files, patterns):
    # Case-insensitive, so src/Auth/Login.ts and SessionStore.ts still need a human.
    return [p for p in files if any(match_path(p.lower(), pat.lower()) for pat in patterns)]


def place(f, file_hunks, slack=8):
    """Move a finding's range into one diff hunk; None if it isn't near any changed lines."""
    best = None
    for lo, hi in file_hunks or []:
        if f["start_line"] <= hi and f["end_line"] >= lo:
            dist = 0
        else:
            dist = min(abs(f["start_line"] - hi), abs(f["end_line"] - lo))
        if dist <= slack and (best is None or dist < best[0]):
            best = (dist, lo, hi)
    if not best:
        return None
    _, lo, hi = best
    start = min(max(f["start_line"], lo), hi)
    end = min(max(f["end_line"], start), hi)
    return start, end


def overlaps(a, b, slack=3):
    return (a["file"] == b["file"] and a["start_line"] - slack <= b.get("end_line", b["start_line"])
            and b["start_line"] - slack <= a["end_line"])


def select(findings, hunks_by_file, cfg):
    """Deterministic filter + rank. Returns (posted, dropped_reasons)."""
    kept, dropped, seen = [], [], set()
    for f in findings:
        if f["confidence"] < cfg["min_confidence"]:
            dropped.append((f, "low confidence"))
            continue
        if ignored(f["file"], cfg["paths_ignore"]):
            dropped.append((f, "ignored path"))
            continue
        placed = place(f, hunks_by_file.get(f["file"]))
        # Security and blocking findings outside the new-side diff (e.g. a deleted module's callers)
        # stay in the summary instead of being dropped.
        if placed is None and f["category"] != "security" and f["severity"] not in BLOCKING:
            dropped.append((f, "outside the diff"))
            continue
        f_tag = tag(f)
        summary_only = placed is None or (f_tag == "Pre-existing" and
                                          (f["severity"] in BLOCKING or f["category"] == "security"))
        orig = f.get("orig_lines") or (f["start_line"], f["end_line"])
        # A summary-only finding keeps its own lines (even if an earlier pass placed it in a hunk), so it is
        # in the diff only if they touch a hunk.
        in_diff = placed is not None and (not summary_only or any(
            orig[0] <= hi and orig[1] >= lo for lo, hi in hunks_by_file.get(f["file"]) or []))
        f = dict(f, tag=f_tag, inline=not summary_only, in_diff=in_diff, orig_lines=orig)
        f["start_line"], f["end_line"] = placed if placed and not summary_only else orig
        f["fp"] = fingerprint(f)
        if f["fp"] in seen or any(overlaps(f, k) and f["category"] == k["category"] and
                                  norm(f["title"]) == norm(k["title"]) for k in kept):
            dropped.append((f, "duplicate"))
            continue
        seen.add(f["fp"])
        kept.append(f)
    kept.sort(key=lambda f: (not f.get("introduced_by_pr", True), SEV_RANK[f["severity"]], -f["confidence"]))
    max_nits = cfg.get("max_nits", 3)
    capped, nits = [], 0
    for f in kept:
        if f["tag"] == "Nit":
            if nits >= max_nits:
                dropped.append((f, "over max_nits"))
                continue
            nits += 1
        capped.append(f)
    for f in capped[cfg["max_findings"]:]:
        dropped.append((f, "over max_findings"))
    return capped[:cfg["max_findings"]], dropped


def reconcile(prior_open, model_prior, new, anchor_present):
    """Split prior open findings into fixed / still open, and drop new findings that repeat them.

    prior_open: list of state findings; model_prior: {fp: status}; anchor_present(f) -> bool.
    A finding is fixed when the model says fixed/obsolete and its anchor is gone or moved,
    or when the model says obsolete. Model 'fixed' with the anchor untouched stays open, except for
    findings outside the diff: their anchor is unchanged code by definition.
    """
    def repeats(f, p):
        return f["fp"] == p["fp"] or (overlaps(f, p) and f["category"] == p["category"])

    fixed, still = [], []
    for p in prior_open:
        status = model_prior.get(p["fp"], "still_open")
        outside = p.get("in_diff") is False or (p.get("in_diff") is None and p.get("inline") is False)
        closed = status == "obsolete" or (status == "fixed" and (outside or not anchor_present(p)))
        # A finding found again this round is not fixed, whatever the model said about it.
        if closed and not any(repeats(f, p) for f in new):
            fixed.append(p)
        else:
            still.append(p)
    fresh = [f for f in new if not any(repeats(f, p) for p in still)]
    return fixed, still, fresh


def conclusion(policy, open_findings, open_threads=0):
    if policy == "no_open_severe" and any(f["severity"] in BLOCKING and f.get("tag", tag(f)) == "Important"
                                          for f in open_findings):
        return "failure"
    return "success" if not open_findings else "neutral"
