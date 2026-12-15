"""Deterministic detectors (SQL in supabase/migrations, `stationed_review.run_detectors`) and the report."""
from . import config


def run(st, log=print, thresholds=None):
    """Insert new signals; returns them. Each signal has a dedupe key, so re-running adds nothing new."""
    rows = st.rpc("run_detectors", dict(config.DETECTORS, **(thresholds or {}))) or []
    by = {}
    for r in rows:
        by[r["detector"]] = by.get(r["detector"], 0) + 1
    log("detectors: " + (", ".join(f"{k}={v}" for k, v in sorted(by.items())) or "no new signals"))
    return rows


def fmt(v, kind=""):
    if v is None:
        return "-"
    if kind == "%":
        return f"{float(v):.0%}"
    if kind == "$":
        return f"${float(v):.2f}"
    if kind == "s":
        return f"{float(v):.0f}s"
    return str(v)


COLUMNS = [("repo", "repo", ""), ("reviews", "reviews", ""), ("failed", "failures", ""),
           ("median time", "median_duration_s", "s"), ("median cost", "median_cost_usd", "$"),
           ("posted", "posted", ""), ("resolution", "resolution_rate", "%"),
           ("devin resolution", "devin_resolution_rate", "%"), ("dupes suppressed", "duplicates_suppressed", ""),
           ("refuted", "refuted", ""), ("open signals", "open_signals", "")]


def report(rows):
    """Per-repo summary table from `stationed_review.repo_summary`."""
    table = [[h for h, _, _ in COLUMNS]] + [[fmt(r.get(k), kind) for _, k, kind in COLUMNS] for r in rows]
    widths = [max(len(row[i]) for row in table) for i in range(len(COLUMNS))]
    lines = ["  ".join(c.ljust(w) for c, w in zip(row, widths)).rstrip() for row in table]
    return "\n".join(lines[:1] + ["  ".join("-" * w for w in widths)] + lines[1:]) if rows else "No reviews recorded."
