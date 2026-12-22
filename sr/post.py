"""Render and publish one review run: inline review (mode on), sticky summary, check run."""
import json

from . import VERSION, process, state
from .redact import clean

CHECK = "Stationed Review"
ICON = {"severe": "🔴", "non_severe": "🟡", "investigate": "🔍", "informational": "📝",
        "critical": "🟥", "warning": "🟨"}
LABEL = {"bug": "Bug", "flag": "Flag", "security": "Security"}
LEVEL = {"severe": "failure", "critical": "failure", "non_severe": "warning", "warning": "warning",
         "investigate": "warning", "informational": "notice"}


def header(f):
    sev = f["severity"].replace("_", "-")
    extra = f", {clean(f['cwe'], 30)}" if f.get("cwe") else ""
    tag = f.get("tag") or process.tag(f)
    return f"{ICON[f['severity']]} **[{tag}] {LABEL[f['category']]} ({sev}{extra}): {clean(f['title'], 140)}**"


def verified_line(f):
    v = f.get("verified")
    if not v:
        return "_Not reproduced: the verifier couldn't confirm or refute this._"
    kind = v.get("kind") or v.get("method") or "traced"
    scope = clean(v.get("scope", ""), 300)
    not_cov = clean(v.get("not_covered", ""), 300)
    limits = ""
    if scope and not_cov:
        limits = f" (scope: {scope}; not covered: {not_cov})"
    elif scope:
        limits = f" (scope: {scope})"
    elif not_cov:
        limits = f" (not covered: {not_cov})"
    out = f"\n```\n{clean(v.get('output', ''), 800)}\n```" if v.get("output") else ""
    cmd = clean(v.get("command", ""), 200)
    if kind == "proved":
        base = f"✅ Proved under {scope}" if scope else "✅ Proved"
        if not_cov:
            base += f"; not covered: {not_cov}"
        if v.get("evidence"):
            base += f" — {clean(v['evidence'], 400)}"
        return base + out
    if kind == "counterexample_replayed":
        lead = f"✅ Counterexample replayed natively via `{cmd}`" if cmd else "✅ Counterexample replayed natively"
        return f"{lead}{limits}{out}"
    if kind == "test_failed":
        lead = f"✅ Reproduced by failing test `{cmd}`" if cmd else "✅ Reproduced by failing test"
        return f"{lead}{limits}{out}"
    if kind == "ran":
        return f"✅ Reproduced by running `{cmd}`{limits}{out}"
    return f"✅ Confirmed by tracing: {clean(v.get('evidence', ''), 600)}{limits}"


def finding_body(f, run_id):
    parts = [header(f), clean(f["explanation"])]
    if f.get("trigger"):
        parts.append(f"**Trigger:** {clean(f['trigger'], 600)}")
    parts.append(verified_line(f))
    if f.get("suggested_fix"):
        parts.append(f"**Fix:** {clean(f['suggested_fix'], 1200)}")
    marker = {"v": 1, "fp": f["fp"], "cat": f["category"], "sev": f["severity"],
              "tag": f.get("tag") or process.tag(f),
              "conf": round(f.get("confidence") or 0, 2), "run": run_id}
    parts.append(f"<!-- stationed-review {json.dumps(marker)} -->")
    return "\n\n".join(parts)


def counts(findings):
    out = {}
    for f in findings:
        key = "pre_existing" if not f.get("introduced_by_pr", True) else f["severity"]
        out[key] = out.get(key, 0) + 1
    return out


def needs_human_review(paths):
    if not paths:
        return ""
    shown = ", ".join(clean(p, 200) for p in paths[:20])
    more = f" (+{len(paths) - 20} more)" if len(paths) > 20 else ""
    return f"Needs human review: {shown}{more}"


def review_reason(path):
    path = path.lower()
    if path.startswith(".github/workflows/"):
        return "CI config"
    if path.startswith(".github/"):
        return "GitHub config"
    if process.match_path(path, "**/migrations/**"):
        return "database migrations"
    if path.startswith("infra/"):
        return "infrastructure"
    if process.match_path(path, "**/*auth*") or process.match_path(path, "**/*session*"):
        return "login or session code"
    return "files this repo flags for review"


def verdict(count, sensitive):
    if not count:
        text = "I didn't find any bugs."
    else:
        text = "There's 1 open issue, listed below." if count == 1 else f"There are {count} open issues, listed below."
    if sensitive:
        reasons = {}
        for path in sensitive[:20]:
            reasons.setdefault(review_reason(path), []).append(f"`{clean(path, 200)}`")
        changes = "; ".join(f"{reason} ({', '.join(paths)})" for reason, paths in reasons.items())
        more = f"; and {len(sensitive) - 20} more files" if len(sensitive) > 20 else ""
        text += f" A person should still look at this because it changes {changes}{more}."
    return text


def _details_block(lines, findings, run_id, heading):
    lines.append(heading)
    for f in findings:
        if sum(map(len, lines)) > 40000:
            lines.append("_More findings are in the check annotations._")
            break
        lines.append(f"<details><summary>{header(f)} — <code>{clean(f['file'], 200)}:{f['start_line']}</code>"
                     f"</summary>\n\n{finding_body(f, run_id)}\n\n</details>")


def summary_body(result, st, meta, sensitive=()):
    open_f = st["findings"]
    changed = clean(result["overview"], 1200) or "No summary available."
    watch_for = clean(result.get("watch_for"), 1200) or "Nothing."
    lines = [state.STICKY, "## Stationed Review", f"**What changed:** {changed}",
             f"**Watch for:** {watch_for}", f"**Verdict:** {verdict(len(open_f), sensitive)}"]
    if result["sections"]:
        lines.append("<details><summary>Changes by area</summary>\n")
        for s in result["sections"]:
            files = ", ".join(f"`{clean(x, 200)}`" for x in s.get("files", [])[:12])
            lines.append(f"- **{clean(s['title'], 140)}**: {clean(s.get('summary', ''), 400)} {files}")
        lines.append("\n</details>")
    lines.append(f"### Open findings ({len(open_f)})")
    if open_f:
        for f in open_f:
            where = f"`{clean(f['file'], 200)}:{f['start_line']}`"
            ftag = f.get("tag") or process.tag(f)
            v = f.get("verified") if isinstance(f.get("verified"), dict) else None
            kind = (v.get("kind") or v.get("method")) if v else None
            if kind in ("ran", "test_failed", "counterexample_replayed"):
                rep = " ✅ reproduced"
            elif kind == "proved":
                rep = " ✅ proved"
            else:
                rep = ""
            lines.append(f"- {ICON[f['severity']]} **[{ftag}]** {clean(f['title'], 140)} ({where}){rep}")
    else:
        lines.append("None.")
    if result["fixed"]:
        lines.append("### Fixed this round")
        lines += [f"- ✅ {clean(f['title'], 140)} (`{clean(f['file'], 200)}`)" for f in result["fixed"]]
    if st["mode"] == "shadow" and result["new"]:
        _details_block(lines, result["new"], meta["run_id"], "### New this round (details)")
    elif st["mode"] == "on":
        summary_only = [f for f in open_f if not f.get("inline") and f.get("explanation")]
        if summary_only:
            _details_block(lines, summary_only, meta["run_id"], "### Summary-only findings")
    cost = meta.get("cost_usd")
    lines.append(f"<sub>{clean(meta['engine'], 100)} · {clean(meta['model'], 100)} · "
                 f"effort {clean(meta['effort'], 40)} · "
                 f"{meta['duration_s']}s{f' · ${cost:.2f}' if cost else ''} · "
                 f"{len(result['refuted'])} candidate(s) refuted by the verifier · "
                 f"{len(result.get('devin_dupes') or [])} skipped as already posted by Devin Review · "
                 f"commit `{clean(meta['head_sha'][:7], 20)}`</sub>")
    body = "\n\n".join(lines)
    block = state.dump(st, limit=40000)  # the saved state comes first: losing it forgets open findings
    room = min(55000, 65000 - len(block) - 80)
    if len(body) > room:
        body = body[:room] + "\n\n_Summary truncated; see the check annotations._"
    return body + "\n" + block


def annotations(findings):
    out = []
    for f in findings[:50]:
        out.append({"path": f["file"], "start_line": f["start_line"], "end_line": f["end_line"],
                    "annotation_level": LEVEL[f["severity"]], "title": clean(f["title"], 255),
                    "message": clean(f"{f['explanation']}\n\nTrigger: {f.get('trigger', '')}", 3500)})
    return out


def publish(gh, pr_number, head_sha, check_id, result, prev_state, sticky_id, cfg, meta, rec=None):
    """Post the run. Returns the new state."""
    run_id = meta["run_id"]
    mode = cfg["mode"]
    st = {"v": 1, "mode": mode, "last_sha": head_sha, "findings": [], "runs": prev_state.get("runs", [])}
    keep = {p["fp"]: p for p in result["still_open"]}

    sensitive = meta.get("sensitive_paths")
    if sensitive is None:
        sensitive = process.sensitive_files(meta.get("files") or [], cfg.get("sensitive_paths") or [])

    if mode == "on":
        for p in result["fixed"]:
            if p.get("comment_id"):
                try:
                    gh.reply(pr_number, p["comment_id"], clean(f"✅ Fixed in `{head_sha[:7]}`.", 200))
                    t = gh.thread_for_comment(pr_number, p["comment_id"])
                    if t and not t["isResolved"]:
                        gh.resolve_thread(t["id"])
                except Exception as e:  # noqa: BLE001 - a failed resolve must not lose the review
                    meta.setdefault("warnings", []).append(f"resolve {p['fp']}: {e}")
        max_inline = max(0, int(cfg.get("max_inline", 10)))
        inline = [f for f in result["new"] if f.get("inline")]
        for f in inline[max_inline:]:
            f["inline"] = False
        inline = inline[:max_inline]
        if inline:
            comments = [{"path": f["file"], "line": f["end_line"], "side": "RIGHT",
                         **({"start_line": f["start_line"], "start_side": "RIGHT"}
                            if f["end_line"] > f["start_line"] else {}),
                         "body": finding_body(f, run_id)} for f in inline]
            n = len(inline)
            body = clean(f"Stationed Review found {n} new potential issue{'s' if n != 1 else ''}.", 1000)
            rv = gh.review(pr_number, head_sha, body, comments)
            by_fp = {}
            for c in gh.review_comments(pr_number, rv["id"]):
                for f in inline:
                    if f'"fp": "{f["fp"]}"' in (c.get("body") or ""):
                        by_fp[f["fp"]] = c["id"]
            for f in inline:
                f["comment_id"] = by_fp.get(f["fp"])

    for f in list(keep.values()) + result["new"]:
        row = {k: f.get(k) for k in ("fp", "category", "severity", "file", "start_line",
                                     "end_line", "title", "anchor", "comment_id",
                                     "introduced_by_pr", "verified", "inline", "in_diff")}
        row["tag"] = f.get("tag") or process.tag(f)
        if not f.get("inline"):
            row.update({k: clean(f.get(k), 1500) if f.get(k) else f.get(k)
                        for k in ("explanation", "trigger", "suggested_fix")}, confidence=f.get("confidence"))
        st["findings"].append(row)
    st["runs"].append({"run": run_id, "sha": head_sha, "new": len(result["new"]), "fixed": len(result["fixed"]),
                       "open": len(st["findings"]), "refuted": len(result["refuted"]),
                       "cost_usd": meta.get("cost_usd"), "duration_s": meta["duration_s"]})
    body = summary_body(result, st, meta, sensitive=sensitive)
    gh.upsert_comment(pr_number, state.STICKY, body, sticky_id)
    if rec is not None:
        rec["published"] = True  # the sticky marks this commit reviewed, even if the check update below fails

    c = counts(st["findings"])
    concl = process.conclusion(cfg["check_policy"], st["findings"])
    n = len(result["new"])
    title = clean((f"{n} new potential issue{'s' if n != 1 else ''}" if n else "No new issues") +
                  f" · {len(st['findings'])} open · {len(result['fixed'])} fixed", 255)
    parts = [title]
    human = needs_human_review(sensitive)
    if human:
        parts.append(human)
    parts.append(f"<!-- stationed-review-severity {json.dumps(c)} -->")
    parts.append(clean(f"Engine {meta['engine']} v{VERSION}, mode `{mode}`, policy `{cfg['check_policy']}`.", 500))
    summary = "\n\n".join(parts)
    gh.check(check_id, status="completed", conclusion=concl,
             output={"title": title, "summary": summary, "annotations": annotations(result["new"])})
    return st
