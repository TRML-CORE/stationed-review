import io
import json
import unittest
from unittest import mock

from sr import detectors, outcomes, run, store


class FakeStore(store.Store):
    """Records calls; `responses` maps (method, table) to a return value or an exception."""

    def __init__(self, responses=None):
        super().__init__("https://x.supabase.co", "sb_secret_test", log=self.logs_append)
        self.calls, self.logs, self.responses = [], [], responses or {}

    def logs_append(self, m):
        self.logs.append(m)

    def call(self, method, path, body=None, prefer=None):
        self.calls.append((method, path, body, prefer))
        out = self.responses.get((method, path.split("?")[0]))
        if isinstance(out, Exception):
            raise out
        return out

    def table(self, method, name):
        return [c for c in self.calls if c[0] == method and c[1].split("?")[0] == name]


JOB = {"repo": "o/r", "number": 3, "head_sha": "a" * 40, "base_ref": "main", "check_run_id": 1, "token": "t" * 30}


class GH:
    def __init__(self, head="a" * 40):
        self.head, self.checks = head, []

    def check(self, check_id, **fields):
        self.checks.append(fields)

    def pr(self, number):
        return {"head": {"sha": self.head}}


class Client(unittest.TestCase):
    def test_noop_without_env(self):
        self.assertIsNone(store.from_env(environ={"SR_STORE_URL": "https://x"}))
        store.record_job(None, JOB, "posted", {})

    def test_headers_profile_and_key(self):
        seen = {}

        class R(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def urlopen(req, timeout):
            seen.update(dict(req.header_items()), url=req.full_url, method=req.get_method())
            return R(b'[{"id": 1}]')
        with mock.patch("urllib.request.urlopen", urlopen):
            out = store.Store("https://x.supabase.co/", "sb_secret_k").insert("reviews", {"a": 1}, "run_id",
                                                                             returning=True)
        self.assertEqual(out, [{"id": 1}])
        self.assertEqual(seen["url"], "https://x.supabase.co/rest/v1/reviews?on_conflict=run_id")
        self.assertEqual(seen["Content-profile"], "stationed_review")
        self.assertEqual(seen["Prefer"], "resolution=merge-duplicates,return=representation")
        self.assertNotIn("Authorization", seen)
        with mock.patch("urllib.request.urlopen", urlopen):
            store.Store("https://x.supabase.co", "eyJabc").select("prs", {"state": "open"}, limit=5)
        self.assertEqual(seen["Accept-profile"], "stationed_review")
        self.assertEqual(seen["Authorization"], "Bearer eyJabc")
        self.assertIn("state=eq.open", seen["url"])

    def test_query(self):
        self.assertEqual(store.query({"repo": "o/r", "posted": True, "outcome": "is.null"}),
                         "repo=eq.o%2Fr&posted=eq.true&outcome=is.null")

    def test_safe_logs_and_returns_default(self):
        st = FakeStore({("POST", "reviews"): store.StoreError("boom sk-ant-" + "x" * 30)})
        self.assertEqual(st.safe("review", st.insert, "reviews", {"a": 1}, default=[]), [])
        self.assertIn("review failed", st.logs[0])
        self.assertNotIn("sk-ant-", st.logs[0])

    def test_diff_lines(self):
        self.assertEqual(store.diff_lines("--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n c\n"), 2)


def result():
    def f(fp, **kw):
        return dict({"fp": fp, "file": "a.py", "start_line": 3, "end_line": 4, "category": "bug",
                     "severity": "severe", "title": "t", "anchor": "x = 1", "confidence": 0.9, "lens": "correctness"},
                    **kw)
    return {"new": [f("n1", verified={"method": "ran"}, comment_id=55, inline=True)],
            "refuted": [f("r1")], "devin_dupes": [f("d1")], "fixed": [f("old")], "still_open": [], "dropped": [],
            "metas": []}


class Record(unittest.TestCase):
    def test_rows_and_flags(self):
        st = FakeStore({("POST", "reviews"): [{"id": 9}]})
        rec = {"started": 1.0, "run_id": "r", "cfg": {"mode": "on", "effort": "deep", "model": "opus"},
               "result": result(), "meta": {"cost_usd": 1.5}, "diff_lines": 40, "files": 2,
               "external": [{"file": "a.py", "start_line": 1, "end_line": 1, "title": "x", "comment_id": 7,
                             "severity": "severe"}, {"file": "b.py", "start_line": 1, "end_line": 1, "title": "y"}]}
        store.record_job(st, JOB, "posted", rec)
        review = st.table("POST", "reviews")[0][2][0]
        self.assertEqual((review["status"], review["cost_usd"], review["effort"], review["diff_lines"]),
                         ("posted", 1.5, "deep", 40))
        self.assertEqual(review["counts"]["devin_dupes"], 1)
        rows = {r["fp"]: r for r in st.table("POST", "findings")[0][2]}
        self.assertEqual((rows["n1"]["posted"], rows["n1"]["state"], rows["n1"]["verified_method"],
                          rows["n1"]["comment_id"], rows["n1"]["review_id"]), (True, "open", "ran", 55, 9))
        self.assertEqual((rows["r1"]["posted"], rows["r1"]["verdict"]), (False, "refuted"))
        self.assertTrue(rows["d1"]["devin_duplicate"])
        self.assertEqual(len({frozenset(r) for r in rows.values()}), 1)  # PostgREST bulk insert needs one key set
        fixed = st.table("PATCH", "findings")[0]
        self.assertIn("fp=eq.old", fixed[1])
        self.assertEqual(fixed[2]["state"], "fixed")
        devin_rows = st.table("POST", "devin_findings")[0][2]
        self.assertEqual([d["comment_id"] for d in devin_rows], [7])

    def test_store_disabled_by_repo_config(self):
        st = FakeStore()
        store.record_job(st, JOB, "posted", {"store": False, "started": 1.0})
        self.assertEqual(st.calls, [])

    def test_pr_row_reopens_only_once_the_config_is_known(self):
        st = FakeStore({("POST", "reviews"): [{"id": 1}]})
        store.record_job(st, JOB, "posted", {"store": True, "started": 1.0, "run_id": "r"})
        self.assertEqual(st.table("POST", "prs")[0][2][0]["state"], "open")
        st = FakeStore({("POST", "reviews"): [{"id": 1}]})
        store.record_job(st, JOB, "superseded", {"started": 1.0, "run_id": "r"})
        self.assertEqual(st.table("POST", "prs"), [])

    def test_run_job_writes_the_record_file_instead_of_the_store(self):
        import json, tempfile, os
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "record.json")
            with mock.patch.dict(os.environ, {"SR_RECORD_FILE": path, "SR_STORE_URL": "", "SR_STORE_KEY": ""}), \
                    mock.patch.object(store, "record_job") as rj:
                self.assertEqual(run.run_job(JOB, log=lambda m: None, gh=GH(head="b" * 40)), "superseded")
            rj.assert_not_called()
            data = json.load(open(path))
        self.assertEqual(data["status"], "superseded")
        self.assertIn("run_id", data["rec"])

    def test_failed_review_without_review_row_skips_findings(self):
        st = FakeStore({("POST", "reviews"): store.StoreError("down")})
        store.record_job(st, JOB, "posted", {"started": 1.0, "run_id": "r", "result": result()})
        self.assertEqual(st.table("POST", "findings"), [])


class RunJobHook(unittest.TestCase):
    def test_superseded_and_failed_are_recorded(self):
        st = FakeStore({("POST", "reviews"): [{"id": 1}]})
        self.assertEqual(run.run_job(JOB, log=lambda m: None, gh=GH(head="b" * 40), st=st), "superseded")
        self.assertEqual(st.table("POST", "reviews")[0][2][0]["status"], "superseded")

        class Broken(GH):
            def pr(self, number):
                raise RuntimeError("github down")
        st = FakeStore({("POST", "reviews"): [{"id": 1}]})
        self.assertEqual(run.run_job(JOB, log=lambda m: None, gh=Broken(), st=st), "failed")
        row = st.table("POST", "reviews")[0][2][0]
        self.assertEqual(row["status"], "failed")
        self.assertIn("github down", row["error"])

    def test_store_failure_never_fails_the_job(self):
        class Exploding(FakeStore):
            def call(self, *a, **k):
                raise OSError("network")
        st = Exploding()
        self.assertEqual(run.run_job(JOB, log=lambda m: None, gh=GH(head="b" * 40), st=st), "superseded")
        self.assertTrue(any("review failed: network" in m for m in st.logs))

    def test_record_job_crash_is_contained(self):
        with mock.patch.object(store, "record_job", side_effect=ValueError("bug")):
            logs = []
            self.assertEqual(run.run_job(JOB, log=logs.append, gh=GH(head="b" * 40), st=FakeStore()), "superseded")
        self.assertIn("store: bug", logs)


def comment(cid, login, body, typename="Bot", reactions=(), **kw):
    return dict({"databaseId": cid, "body": body, "createdAt": "2026-12-01T00:00:00Z", "line": 5, "startLine": 4,
                 "originalLine": 5, "originalStartLine": 4, "author": {"login": login, "__typename": typename},
                 "originalCommit": {"oid": "c" * 40}, "reactions": {"nodes": list(reactions)}}, **kw)


MARK = '<!-- stationed-review {"v": 1, "fp": "n1", "cat": "bug"} -->'
THREADS = [
    {"id": "T1", "isResolved": True, "isOutdated": False, "path": "a.py", "resolvedBy": {"login": "dev"},
     "comments": {"nodes": [comment(55, "trml-bridge", "🔴 **Bug**\n\n" + MARK,
                                    reactions=[{"id": "R1", "content": "THUMBS_DOWN", "createdAt": "2026-12-01T00:00:01Z",
                                                "user": {"login": "dev"}}]),
                            comment(56, "dev", "This is a false positive", typename="User")]}},
    {"id": "T2", "isResolved": False, "isOutdated": True, "path": "b.py", "resolvedBy": None,
     "comments": {"nodes": [comment(70, "devin-ai-integration", "<!-- devin-review-comment {} -->\n\n🔴 **Leak**")]}},
    {"id": "T3", "isResolved": False, "isOutdated": False, "path": "c.py", "resolvedBy": None,
     "comments": {"nodes": [comment(80, "alice", "why not use a lock? token ghp_" + "a" * 36, typename="User")]}},
    {"id": "T4", "isResolved": False, "isOutdated": False, "path": "c.py", "resolvedBy": None,
     "comments": {"nodes": [comment(90, "trml-bridge", "fake " + MARK.replace("n1", "zz"), typename="User")]}},
]


class Outcomes(unittest.TestCase):
    def test_feedback_rows(self):
        rows = {r["external_id"]: r for r in outcomes.feedback_rows("o/r", 3, THREADS)}
        self.assertEqual(rows["reaction:R1"]["sentiment"], "negative")
        self.assertEqual((rows["reply:56"]["sentiment"], rows["reply:56"]["fp"]), ("negative", "n1"))
        self.assertEqual(rows["resolve:T1"]["author"], "dev")
        self.assertEqual(rows["human:80"]["kind"], "human_comment")
        self.assertNotIn("ghp_", rows["human:80"]["body"])
        self.assertEqual(rows["human:90"]["source"], "human")  # a marker from a non-bot is not a Stationed finding
        self.assertEqual(len({frozenset(r) for r in rows.values()}), 1)

    def test_devin_rows(self):
        [d] = outcomes.devin_thread_rows("o/r", 3, THREADS)
        self.assertEqual((d["comment_id"], d["severity"], d["title"], d["outdated"], d["head_sha"]),
                         (70, "severe", "Leak", True, "c" * 40))

    def test_devin_rows_use_original_commit_lines(self):
        t = next(t for t in THREADS if outcomes.source(t["comments"]["nodes"][0]) == "devin")
        t = dict(t)
        root = dict(t["comments"]["nodes"][0], line=60, startLine=58, originalLine=50, originalStartLine=48)
        t["comments"] = {"nodes": [root]}
        [d] = outcomes.devin_thread_rows("o/r", 3, [t])
        self.assertEqual((d["start_line"], d["end_line"]), (48, 50))

    def test_review_of_a_reopened_pr_clears_pr_closed_outcomes(self):
        st = FakeStore({("POST", "reviews"): [{"id": 1}]})
        store.record_job(st, JOB, "posted", {"store": True, "started": 1.0, "run_id": "r"})
        cleared = st.table("PATCH", "findings") + st.table("PATCH", "devin_findings")
        self.assertEqual(len(cleared), 2)
        self.assertTrue(all("outcome=eq.pr_closed" in c[1] and c[2] == {"outcome": None} for c in cleared))

    def test_ranges_and_touched(self):
        self.assertEqual(outcomes.old_ranges("@@ -10,3 +10,4 @@\n x\n@@ -40 +41,0 @@"), [(10, 12), (40, 40)])
        self.assertTrue(outcomes.touched({"file": "a.py", "start_line": 12, "end_line": 12}, {"a.py": [(10, 12)]}, None))
        self.assertFalse(outcomes.touched({"file": "a.py", "start_line": 20, "end_line": 22}, {"a.py": [(10, 12)]}, None))
        self.assertTrue(outcomes.touched({"file": "z", "start_line": 1}, {}, {"isOutdated": True}))

    def test_outcome_rules(self):
        resolved, open_ = {"isResolved": True}, {"isResolved": False}
        self.assertEqual(outcomes.stationed_outcome({}, open_, True, False), "fixed")
        self.assertEqual(outcomes.stationed_outcome({}, resolved, True, True), "fixed")
        self.assertEqual(outcomes.stationed_outcome({}, resolved, False, True), "dismissed")
        self.assertEqual(outcomes.stationed_outcome({}, open_, True, True), "ignored")
        self.assertEqual(outcomes.stationed_outcome({"state": "fixed"}, open_, False, True), "fixed")
        self.assertEqual(outcomes.devin_outcome({}, open_, True), "fixed")
        self.assertEqual(outcomes.devin_outcome({}, resolved, False), "dismissed")
        self.assertEqual(outcomes.devin_outcome({}, open_, False), "ignored")
        self.assertEqual(outcomes.resolution_rate(["fixed", "ignored", "pr_closed", "fixed", "dismissed"]), 0.5)
        self.assertIsNone(outcomes.resolution_rate(["pr_closed"]))

    def test_sync_merged_pr(self):
        class G:
            repo = "o/r"

            def graphql(self, q, **v):
                return {"repository": {"pullRequest": {
                    "state": "MERGED", "mergedAt": "2026-12-02T00:00:00Z", "headRefOid": "f" * 40,
                    "reviewThreads": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": THREADS}}}}

            def repo_path(self, rest):
                return "/repos/o/r" + rest

            compares = 0

            def call(self, method, path):
                if "/compare/" in path:
                    G.compares += 1
                    return {"files": [{"filename": "a.py", "patch": "@@ -3,2 +3,2 @@"}]}
                import base64
                return {"content": base64.b64encode(b"x = 1\n").decode()}
        st = FakeStore({("GET", "findings"): [{"id": 1, "fp": "n1", "file": "a.py", "start_line": 3, "end_line": 4,
                                                "head_sha": "a" * 40, "anchor": "x = 1", "state": "open"},
                                               {"id": 2, "fp": "n2", "file": "a.py", "start_line": 30, "end_line": 30,
                                                "head_sha": "a" * 40, "anchor": "gone()", "state": "open"},
                                               {"id": 3, "fp": "n3", "file": "a.py", "start_line": 30, "end_line": 30,
                                                "head_sha": "a" * 40, "anchor": "x = 1", "state": "open"}],
                        ("GET", "devin_findings"): [{"id": 8, "comment_id": 70, "file": "b.py", "start_line": 4,
                                                     "end_line": 5, "head_sha": "c" * 40}]})
        rate = outcomes.sync_pr(st, G(), "o/r", 3, log=lambda m: None)
        got = {c[1]: c[2] for c in st.calls if c[0] == "PATCH"}
        self.assertEqual(got["findings?id=eq.1"]["outcome"], "fixed")   # resolved after a commit touched it
        self.assertEqual(got["findings?id=eq.2"]["outcome"], "fixed")   # anchor gone
        self.assertEqual(got["findings?id=eq.3"]["outcome"], "ignored")
        self.assertEqual(got["devin_findings?id=eq.8"]["outcome"], "fixed")  # outdated thread
        self.assertEqual(got["prs?repo=eq.o%2Fr&pr=eq.3"]["state"], "merged")
        self.assertEqual(got["findings?repo=eq.o%2Fr&pr=eq.3&fp=eq.n1"]["thread_resolved"], True)
        self.assertEqual(rate, round(2 / 3, 3))
        self.assertEqual(G.compares, 2)  # one per head SHA, not one per finding

    def test_cron_skips_without_store_or_token(self):
        logs = []
        outcomes.cron(log=logs.append, environ={})
        self.assertIn("store not configured", logs[0])
        st = FakeStore({("POST", "rpc/run_detectors"): [{"detector": "review_failed"}],
                        ("POST", "rpc/repo_summary"): []})
        with mock.patch.object(store, "from_env", return_value=st):
            outcomes.cron(log=logs.append, environ={})
        self.assertTrue(any("SR_GITHUB_TOKEN not set" in m for m in logs))
        self.assertIn("detectors: review_failed=1", logs)

    def test_sync_all_isolates_pr_failures(self):
        st = FakeStore({("GET", "prs"): [{"repo": "o/r", "pr": 1}, {"repo": "o/r", "pr": 2}]})
        done, logs = [], []
        with mock.patch.object(outcomes, "sync_pr", side_effect=lambda s, g, r, n, log: done.append(n) or 1 / (n - 1)):
            self.assertEqual(outcomes.sync_all(st, "tok", log=logs.append, github=lambda t, r: object()), 2)
        self.assertEqual(done, [1, 2])
        self.assertIn("o/r#1 failed", logs[0])


class Detectors(unittest.TestCase):
    def test_run_passes_thresholds(self):
        st = FakeStore({("POST", "rpc/run_detectors"): []})
        detectors.run(st, log=lambda m: None, thresholds={"large_diff": 500})
        args = st.calls[0][2]
        self.assertEqual((args["large_diff"], args["cost_factor"]), (500, 2))

    def test_report(self):
        out = detectors.report([{"repo": "o/r", "reviews": 4, "failures": 1, "median_duration_s": 312.0,
                                 "median_cost_usd": 1.234, "posted": 3, "resolution_rate": 0.667,
                                 "devin_resolution_rate": None, "duplicates_suppressed": 2, "refuted": 1,
                                 "open_signals": 0}])
        self.assertIn("o/r", out)
        self.assertIn("67%", out)
        self.assertIn("$1.23", out)
        self.assertEqual(detectors.report([]), "No reviews recorded.")


class Cli(unittest.TestCase):
    def test_report_requires_store(self):
        from sr.__main__ import main
        with mock.patch.dict("os.environ", {}, clear=True), self.assertRaises(SystemExit) as e:
            main(["report"])
        self.assertIn("SR_STORE_URL", str(e.exception))


if __name__ == "__main__":
    unittest.main()


class SupersededJob(unittest.TestCase):
    def test_superseded_review_saves_no_findings(self):
        st = mock.Mock()
        st.safe.side_effect = lambda what, fn, *a, **kw: fn(*a)
        st.insert.return_value = [{"id": 1}]
        store.record_job(st, JOB, "superseded", {"started": 1.0, "run_id": "r", "result": result()})
        tables = [c.args[0] for c in st.insert.call_args_list]
        self.assertNotIn("findings", tables)
        st.update.assert_not_called()

    def test_published_review_saves_findings_even_if_the_check_update_failed(self):
        st = mock.Mock()
        st.safe.side_effect = lambda what, fn, *a, **kw: fn(*a)
        st.insert.return_value = [{"id": 1}]
        store.record_job(st, JOB, "failed", {"started": 1.0, "run_id": "r", "result": result(), "published": True})
        self.assertIn("findings", [c.args[0] for c in st.insert.call_args_list])
