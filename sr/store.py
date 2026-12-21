"""Durable review data in Supabase (schema `stationed_review`) through PostgREST.

SR_STORE_URL (https://<ref>.supabase.co) and SR_STORE_KEY (service key) turn it on; unset, every call is a
no-op. A store failure is logged and never fails a review.
"""
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from .redact import redact

SCHEMA = "stationed_review"
STATUSES = {"posted", "failed", "ignored", "superseded", "off", "duplicate"}


class StoreError(RuntimeError):
    pass


class Store:
    def __init__(self, url, key, log=print, timeout=15):
        self.url, self.key, self.log, self.timeout = url.rstrip("/") + "/rest/v1", key, log, timeout

    def call(self, method, path, body=None, prefer=None):
        headers = {"apikey": self.key, "Content-Type": "application/json", "User-Agent": "stationed-review",
                   ("Accept-Profile" if method == "GET" else "Content-Profile"): SCHEMA}
        if self.key.startswith("eyJ"):  # legacy JWT keys also go in Authorization; sb_secret_ keys must not
            headers["Authorization"] = f"Bearer {self.key}"
        if prefer:
            headers["Prefer"] = prefer
        req = urllib.request.Request(f"{self.url}/{path}", method=method, headers=headers,
                                     data=json.dumps(body, default=str).encode() if body is not None else None)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                raw = r.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            raise StoreError(f"{method} {path.split('?')[0]} -> {e.code}: {redact(e.read()[:300])}") from None

    def safe(self, what, fn, *args, default=None):
        try:
            return fn(*args)
        except Exception as e:  # noqa: BLE001 - the store must never break a review
            self.log(f"store: {what} failed: {redact(str(e))[:300]}")
            return default

    def insert(self, table, rows, on_conflict=None, ignore=False, returning=False):
        rows = rows if isinstance(rows, list) else [rows]
        if not rows:
            return []
        q = f"?on_conflict={on_conflict}" if on_conflict else ""
        prefer = [f"resolution={'ignore' if ignore else 'merge'}-duplicates"] if on_conflict else []
        prefer.append("return=representation" if returning else "return=minimal")
        return self.call("POST", table + q, rows, ",".join(prefer)) or []

    def update(self, table, filters, values, returning=False):
        return self.call("PATCH", f"{table}?{query(filters)}", values,
                         "return=representation" if returning else "return=minimal")

    def select(self, table, filters=None, columns="*", limit=None):
        q = query(dict(filters or {}, select=columns, **({"limit": limit} if limit else {})), raw=True)
        return self.call("GET", f"{table}?{q}") or []

    def delete(self, table, filters):
        return self.call("DELETE", f"{table}?{query(filters)}", prefer="return=minimal")

    def rpc(self, fn, args=None):
        return self.call("POST", f"rpc/{fn}", args or {})


def query(filters, raw=False):
    """{"repo": "a/b"} -> repo=eq.a%2Fb; values starting with an operator (`in.(..)`, `is.null`) pass through."""
    ops = ("eq.", "neq.", "in.", "is.", "gt.", "gte.", "lt.", "lte.", "not.")
    out = {}
    for k, v in filters.items():
        v = str(v).lower() if isinstance(v, bool) else str(v)
        out[k] = v if raw and k in ("select", "limit", "order", "offset") or v.startswith(ops) else f"eq.{v}"
    return urllib.parse.urlencode(out, safe="(),.*:")


def from_env(log=print, environ=None):
    environ = os.environ if environ is None else environ
    url, key = environ.get("SR_STORE_URL"), environ.get("SR_STORE_KEY")
    return Store(url, key, log) if url and key else None


RULE_TAG = re.compile(r"\[rule:(\d+)\]")


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def diff_lines(diff):
    return sum(1 for ln in (diff or "").splitlines()
               if ln[:1] in "+-" and not ln.startswith(("+++", "---")))


def finding_row(f, repo, pr, head_sha, review_id, **extra):
    v = f.get("verified") if isinstance(f.get("verified"), dict) else None
    row = {"fp": f.get("fp"), "review_id": review_id, "repo": repo, "pr": pr, "head_sha": head_sha,
           "file": f.get("file"), "start_line": f.get("start_line"), "end_line": f.get("end_line"),
           "category": f.get("category"), "severity": f.get("severity"), "title": str(f.get("title") or "")[:300],
           "anchor": str(f.get("anchor") or "")[:300] or None, "confidence": f.get("confidence"),
           "lens": f.get("lens"), "verdict": "confirmed" if v else "unclear",
           "verified_method": v.get("method") if v and v.get("method") in ("ran", "traced") else None,
           "posted": False, "inline": f.get("inline"), "devin_duplicate": False, "comment_id": f.get("comment_id"),
           "state": None, "updated_at": now_iso(),
           "rule_ids": sorted(set(RULE_TAG.findall(f"{f.get('title') or ''} {f.get('explanation') or ''}")))}
    row.update(extra)
    return row


def finding_rows(result, repo, pr, head_sha, review_id):
    """Posted findings, refuted candidates and Devin duplicates, one row per fingerprint."""
    rows = {}
    for f in result.get("refuted") or []:
        rows[f.get("fp")] = finding_row(f, repo, pr, head_sha, review_id, verdict="refuted")
    for f in result.get("devin_dupes") or []:
        rows[f.get("fp")] = finding_row(f, repo, pr, head_sha, review_id, devin_duplicate=True)
    for f in result.get("new") or []:
        rows[f.get("fp")] = finding_row(f, repo, pr, head_sha, review_id, posted=True, state="open")
    return [r for fp, r in rows.items() if fp and r["file"]]


def devin_rows(external, repo, pr, head_sha):
    return [{"repo": repo, "pr": pr, "head_sha": head_sha, "file": e.get("file"), "start_line": e.get("start_line"),
             "end_line": e.get("end_line"), "title": str(e.get("title") or "")[:300], "severity": e.get("severity"),
             "comment_id": e["comment_id"], "updated_at": now_iso()} for e in external or [] if e.get("comment_id")]


def review_row(job, status, rec):
    meta, result, cfg = rec.get("meta") or {}, rec.get("result") or {}, rec.get("cfg") or {}
    counts = {k: len(result.get(k) or []) for k in ("new", "fixed", "still_open", "refuted", "dropped", "devin_dupes")}
    if rec.get("external") is not None:
        counts["devin"] = len(rec["external"])
    from . import VERSION
    return {"run_id": rec.get("run_id"), "repo": job.get("repo"), "pr": job.get("number"),
            "head_sha": job.get("head_sha"), "base_ref": job.get("base_ref"),
            "status": status if status in STATUSES else "failed", "mode": cfg.get("mode"),
            "effort": cfg.get("effort"), "model": cfg.get("model"),
            "duration_s": round(time.time() - rec["started"], 1) if rec.get("started") else None,
            "cost_usd": meta.get("cost_usd"), "diff_lines": rec.get("diff_lines"), "files": rec.get("files"),
            "counts": counts if result else {}, "error": redact(rec.get("error") or "")[:1000] or None,
            "engine_version": VERSION, "started_at": iso(rec["started"]) if rec.get("started") else now_iso()}


def record_job(st, job, status, rec):
    """Write one job's review row, its findings and Devin's findings. Never raises."""
    if st is None or rec.get("store") is False:
        return
    repo, pr, sha = job.get("repo"), job.get("number"), job.get("head_sha")
    rows = st.safe("review", st.insert, "reviews", review_row(job, status, rec), "run_id", False, True, default=[])
    if "store" in rec:  # the repo's config was read and did not opt out; a new review means the PR is open
        st.safe("pr", st.insert, "prs", {"repo": repo, "pr": pr, "state": "open", "last_review_at": now_iso()},
                "repo,pr")
        for table in ("findings", "devin_findings"):  # a reopened PR's findings get a merge outcome again
            st.safe("reopen", st.update, table, {"repo": repo, "pr": pr, "outcome": "pr_closed"}, {"outcome": None})
    result = rec.get("result")
    if not rows or not result:
        return
    if status != "posted" and not rec.get("published"):
        # A superseded or failed review published nothing: keep only Devin's findings.
        st.safe("devin findings", st.insert, "devin_findings", devin_rows(rec.get("external"), repo, pr, sha), "repo,pr,comment_id")
        return
    review_id = rows[0]["id"]
    st.safe("findings", st.insert, "findings", finding_rows(result, repo, pr, sha, review_id), "repo,pr,fp")
    for f in result.get("fixed") or []:
        st.safe("fixed", st.update, "findings", {"repo": repo, "pr": pr, "fp": f.get("fp")},
                {"state": "fixed", "resolved_at": now_iso(), "updated_at": now_iso()})
    st.safe("devin findings", st.insert, "devin_findings", devin_rows(rec.get("external"), repo, pr, sha), "repo,pr,comment_id")
