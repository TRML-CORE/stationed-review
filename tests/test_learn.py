import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from sr import claude, config, engine, learn, run, store


class FakeStore(store.Store):
    """In-memory PostgREST fake for learning and lifecycle tests."""

    def __init__(self, responses=None):
        super().__init__("https://x.supabase.co", "sb_secret_test", log=self.logs_append)
        self.calls, self.logs, self.responses = [], [], responses or {}
        self._next_id = 100

    def logs_append(self, msg):
        self.logs.append(msg)

    def call(self, method, path, body=None, prefer=None):
        self.calls.append((method, path, body, prefer))
        table = path.split("?")[0]
        out = self.responses.get((method, table))
        if callable(out):
            return out(method, path, body, prefer)
        if isinstance(out, Exception):
            raise out
        if method == "POST" and table == "rules" and out is None:
            rows = []
            for r in body or []:
                self._next_id += 1
                rows.append(dict(r, id=self._next_id))
            return rows
        return out

    def table(self, method, name):
        return [c for c in self.calls if c[0] == method and c[1].split("?")[0] == name]


NOW = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)


def iso_ago(days=0, hours=0):
    return (NOW - timedelta(days=days, hours=hours)).isoformat()


class ConfigDefaults(unittest.TestCase):
    def test_learn_defaults_and_clamping(self):
        cfg = config.load("")
        self.assertNotIn("learn_model", cfg)
        self.assertTrue(cfg["learned_rules"])
        self.assertEqual(cfg["max_learned_rules"], 20)

        for bad in (".inf", "true", "-1", "lots"):
            self.assertEqual(config.load(f"max_learned_rules: {bad}")["max_learned_rules"], 20, bad)
        self.assertEqual(config.load("max_learned_rules: 5")["max_learned_rules"], 5)
        cfg2 = config.load("learned_rules: false\nmax_learned_rules: 99\n")
        self.assertFalse(cfg2["learned_rules"])
        self.assertEqual(cfg2["max_learned_rules"], 20)


class CollectSignals(unittest.TestCase):
    def test_collects_reactions_replies_dismissals_and_human_comments(self):
        findings = [
            {"repo": "o/r", "pr": 1, "fp": "fp1", "comment_id": 10, "file": "csv.py", "start_line": 5,
             "title": "CSV quoting", "posted": True, "outcome": "dismissed", "resolved_at": iso_ago(1)},
            {"repo": "o/r", "pr": 1, "fp": "fp2", "comment_id": 11, "file": "a.py", "start_line": 9,
             "title": "Null check", "posted": True, "outcome": "fixed", "resolved_at": iso_ago(1)},
            {"repo": "o/r", "pr": 2, "fp": "fp3", "comment_id": 12, "file": "b.py", "start_line": 2,
             "title": "Retry", "posted": True, "outcome": "dismissed", "resolved_at": iso_ago(2)},
        ]
        feedback = [
            {"external_id": "reaction:1", "repo": "o/r", "pr": 1, "source": "stationed", "fp": "fp1",
             "comment_id": 10, "kind": "reaction", "sentiment": "negative", "body": "THUMBS_DOWN",
             "created_at": iso_ago(1)},
            {"external_id": "reaction:2", "repo": "o/r", "pr": 1, "source": "stationed", "fp": "fp2",
             "comment_id": 11, "kind": "reaction", "sentiment": "positive", "body": "THUMBS_UP",
             "created_at": iso_ago(1)},
            {"external_id": "reply:1", "repo": "o/r", "pr": 1, "source": "stationed", "fp": "fp1",
             "comment_id": 10, "kind": "reply", "sentiment": "negative",
             "body": "Intended behaviour; token ghp_" + "x" * 36, "created_at": iso_ago(1)},
            {"external_id": "resolve:1", "repo": "o/r", "pr": 1, "source": "stationed", "fp": "fp1",
             "comment_id": 10, "kind": "resolve", "sentiment": None, "body": None, "created_at": iso_ago(1)},
            {"external_id": "resolve:2", "repo": "o/r", "pr": 1, "source": "stationed", "fp": "fp2",
             "comment_id": 11, "kind": "resolve", "sentiment": None, "body": None, "created_at": iso_ago(1)},
            {"external_id": "human:1", "repo": "o/r", "pr": 2, "source": "human", "fp": None,
             "comment_id": 20, "kind": "human_comment", "sentiment": None,
             "body": "Always pass utc=True to export_csv", "created_at": iso_ago(2)},
        ]
        sigs = {s["external_id"]: s for s in learn.collect_signals(feedback, findings)}
        self.assertEqual(sigs["reaction:1"]["sentiment"], "negative")
        self.assertEqual(sigs["reaction:2"]["sentiment"], "positive")
        self.assertEqual(sigs["reply:1"]["kind"], "reply")
        self.assertNotIn("ghp_", sigs["reply:1"]["body"])
        self.assertEqual(sigs["resolve:1"]["kind"], "resolved_without_change")
        self.assertNotIn("resolve:2", sigs)  # fixed finding resolved is not a dismissal
        self.assertEqual(sigs["human:1"]["kind"], "human_missed")
        self.assertIn("dismissed:o/r:2:fp3", sigs)  # dismissed finding without resolve feedback row


class ExtractBatch(unittest.TestCase):
    def test_calls_haiku_once_and_validates_output(self):
        seen = {}

        def fake_claude(prompt, cwd, tools, schema, **kw):
            seen.update(prompt=prompt, tools=tools, kw=kw)
            return ({
                "candidates": [
                    {"text": "In this repo, CSV export uses strict quoting. sk-ant-" + "z" * 30,
                     "signal_ids": ["s1", "s999", "s1"]},
                    {"text": "Invented rule", "signal_ids": ["s404"]},
                ],
                "matches": [
                    {"rule_id": 7, "polarity": "supports", "signal_ids": ["s1"]},
                    {"rule_id": 999, "polarity": "supports", "signal_ids": ["s1"]},
                ],
            }, {"cost_usd": 0.002})

        batch = [{"external_id": "reply:1", "pr": 3, "kind": "reply", "sentiment": "negative",
                  "body": "intended in CSV export", "created_at": iso_ago(1),
                  "finding": {"file": "csv.py", "start_line": 4, "title": "CSV quoting"}}]
        cands, matches, _ = learn.extract_batch("o/r", batch, [{"id": 7, "status": "candidate", "text": "old"}],
                                                run_claude=fake_claude)
        self.assertEqual(seen["tools"], [])
        self.assertEqual(seen["kw"]["model"], "haiku")
        self.assertIn("<<<FEEDBACK", seen["prompt"])
        self.assertEqual(len(cands), 1)
        self.assertNotIn("sk-ant-", cands[0]["text"])
        self.assertEqual([s["external_id"] for s in cands[0]["signals"]], ["reply:1"])
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["rule_id"], 7)


TWO_PEOPLE = [{"external_id": e, "pr": 1, "sentiment": "positive", "author": a}
              for e, a in (("a", "alice"), ("b", "bob"), ("c", "alice"))]
ONE_PERSON = [{"external_id": e, "pr": 1, "sentiment": "positive", "author": "mallory"} for e in ("x", "y", "z")]


class LifecycleAndReplayGate(unittest.TestCase):
    def test_candidate_activation_thresholds(self):
        st = FakeStore()
        logs = []
        rules = [
            # Eligible: 3 signals across 2 PRs, 0 against
            {"id": 1, "repo": "o/r", "text": "In this repo, rule 1.", "status": "candidate",
             "evidence_for": 3, "evidence_against": 0, "evidence_prs": [10, 11], "feedback_ids": ["a", "b", "c"]},
            # Enough signals, but all from one person
            {"id": 5, "repo": "o/r", "text": "In this repo, rule 5.", "status": "candidate",
             "evidence_for": 3, "evidence_against": 0, "evidence_prs": [10, 11], "feedback_ids": ["x", "y", "z"]},
            # Too few PRs (only 1 PR)
            {"id": 2, "repo": "o/r", "text": "In this repo, rule 2.", "status": "candidate",
             "evidence_for": 4, "evidence_against": 0, "evidence_prs": [10]},
            # Too few signals
            {"id": 3, "repo": "o/r", "text": "In this repo, rule 3.", "status": "candidate",
             "evidence_for": 2, "evidence_against": 0, "evidence_prs": [10, 11]},
            # Has contradicting signal
            {"id": 4, "repo": "o/r", "text": "In this repo, rule 4.", "status": "candidate",
             "evidence_for": 5, "evidence_against": 1, "evidence_prs": [10, 11, 12]},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            out = learn.evaluate_lifecycle(st, rules, TWO_PEOPLE + ONE_PERSON, now=NOW, log=logs.append,
                                           eval_dir=Path(tmp) / "missing_eval")
        self.assertEqual(out["activated"], [1])
        self.assertEqual(out["blocked"], [5])
        self.assertIn("needs feedback from 2 people, has 1", rules[1]["status_reason"])
        self.assertTrue(any("replay gate skipped" in m for m in logs))
        transitions = st.table("POST", "rule_transitions")
        self.assertEqual(len(transitions), 1)
        tr = transitions[0][2][0]
        self.assertEqual((tr["rule_id"], tr["from_status"], tr["to_status"]), (1, "candidate", "active"))
        self.assertIn("3 supporting signals across 2 PRs", tr["reason"])

    def test_replay_gate_blocks_when_recall_drops_and_passes_otherwise(self):
        with tempfile.TemporaryDirectory() as tmp:
            eval_dir = Path(tmp) / "eval"
            eval_dir.mkdir()
            (eval_dir / "__init__.py").write_text(
                "def replay_rule(rule):\n"
                "    if 'drop' in rule['text']:\n"
                "        return {'baseline_recall': 0.80, 'rule_recall': 0.70}\n"
                "    return {'baseline_recall': 0.80, 'rule_recall': 0.85}\n"
            )
            st = FakeStore()
            logs = []
            rules = [
                {"id": 10, "repo": "o/r", "text": "In this repo, drop recall.", "status": "candidate",
                 "evidence_for": 3, "evidence_against": 0, "evidence_prs": [1, 2], "feedback_ids": ["a", "b", "c"]},
                {"id": 11, "repo": "o/r", "text": "In this repo, keep recall.", "status": "candidate",
                 "evidence_for": 3, "evidence_against": 0, "evidence_prs": [1, 2], "feedback_ids": ["a", "b", "c"]},
            ]
            # Ensure fresh import of temp eval package
            import sys
            sys.modules.pop("eval", None)
            try:
                out = learn.evaluate_lifecycle(st, rules, TWO_PEOPLE, now=NOW, log=logs.append, eval_dir=eval_dir)
            finally:
                sys.modules.pop("eval", None)
            self.assertEqual(out["blocked"], [10])
            self.assertEqual(out["activated"], [11])
            self.assertEqual(rules[0]["status"], "candidate")
            self.assertIn("activation blocked", rules[0]["status_reason"])
            self.assertEqual(rules[1]["status"], "active")
            self.assertEqual(len(st.table("POST", "rule_transitions")), 1)

    def test_active_disabled_after_two_negative_signals_in_14_days(self):
        st = FakeStore()
        rules = [
            # 2 contradicting signals within 14 days (one via [rule:20] citation, one stored contradiction)
            {"id": 20, "repo": "o/r", "text": "Rule 20", "status": "active",
             "activated_at": iso_ago(10), "feedback_ids": ["neg:stored", "neg:support"],
             "contradict_ids": ["neg:stored"]},
            # 2 negative signals, but one is 20 days old (outside 14d window) -> stays active
            {"id": 21, "repo": "o/r", "text": "Rule 21", "status": "active",
             "activated_at": iso_ago(30), "feedback_ids": ["neg:old", "neg:recent"],
             "contradict_ids": ["neg:old", "neg:recent"]},
            # A negative reaction linked as support and a cited neutral reply never count against the rule
            {"id": 22, "repo": "o/r", "text": "Rule 22", "status": "active",
             "activated_at": iso_ago(10), "feedback_ids": ["neg:support"]},
        ]
        signals = [
            {"external_id": "neg:stored", "pr": 5, "sentiment": "negative", "created_at": iso_ago(3), "finding": None,
             "author": "alice"},
            {"external_id": "neg:cited", "pr": 6, "sentiment": "negative", "created_at": iso_ago(1),
             "finding": {"title": "Broken rule [rule:20]", "anchor": ""}, "author": "bob"},
            {"external_id": "neg:old", "pr": 7, "sentiment": "negative", "created_at": iso_ago(20), "finding": None},
            {"external_id": "neg:recent", "pr": 8, "sentiment": "negative", "created_at": iso_ago(2), "finding": None},
            {"external_id": "neg:support", "pr": 9, "sentiment": "negative", "created_at": iso_ago(2), "finding": None},
        ]
        out = learn.evaluate_lifecycle(st, rules, signals, now=NOW, log=lambda m: None)
        self.assertEqual(out["disabled"], [20])
        self.assertEqual(rules[0]["status"], "disabled")
        self.assertEqual(rules[1]["status"], "active")
        tr = st.table("POST", "rule_transitions")[0][2][0]
        self.assertEqual((tr["rule_id"], tr["from_status"], tr["to_status"]), (20, "active", "disabled"))
        self.assertIn("2 negative signals in last 14 days", tr["reason"])


    def test_negatives_from_one_person_do_not_disable_a_rule(self):
        st = FakeStore()
        rules = [{"id": 30, "repo": "o/r", "text": "Rule 30", "status": "active", "activated_at": iso_ago(10),
                  "contradict_ids": ["n1", "n2"]}]
        signals = [{"external_id": n, "pr": i, "sentiment": "negative", "created_at": iso_ago(1), "finding": None,
                    "author": "mallory"} for i, n in enumerate(["n1", "n2"])]
        out = learn.evaluate_lifecycle(st, rules, signals, now=NOW, log=lambda m: None)
        self.assertEqual(out["disabled"], [])

    def test_supporters_older_than_the_lookback_still_count(self):
        st = FakeStore({("GET", "feedback"): [{"external_id": "old", "author": "bob"}]})
        rules = [{"id": 9, "repo": "o/r", "text": "In this repo, rule 9.", "status": "candidate",
                  "evidence_for": 3, "evidence_against": 0, "evidence_prs": [10, 11],
                  "feedback_ids": ["old", "x", "y"]}]
        authors = learn.older_authors(st, rules, ONE_PERSON)
        self.assertEqual(authors, {"old": "bob"})
        self.assertIn("external_id=in.(%22old%22)", st.table("GET", "feedback")[0][1])
        with tempfile.TemporaryDirectory() as tmp:
            out = learn.evaluate_lifecycle(st, rules, ONE_PERSON, now=NOW, log=lambda m: None,
                                           eval_dir=Path(tmp) / "missing", authors=authors)
        self.assertEqual(out["activated"], [9])

    def test_select_all_pages_past_the_row_cap(self):
        class Paged(FakeStore):
            def select(self, table, filters=None, columns="*", limit=None):
                start = filters["offset"]
                return [{"id": i} for i in range(start, min(start + limit, 5))]
        self.assertEqual(len(learn.select_all(Paged(), "feedback", {}, page=2)), 5)


class RunRepoAndBatching(unittest.TestCase):
    def test_batches_unprocessed_signals_and_preserves_human_edits(self):
        existing = [
            {"id": 1, "repo": "o/r", "text": "Human-edited rule text", "status": "candidate",
             "evidence_for": 2, "evidence_against": 0, "evidence_prs": [1], "feedback_ids": ["reaction:old"]},
            {"id": 2, "repo": "o/r", "text": "Human-disabled rule", "status": "disabled",
             "evidence_for": 3, "evidence_against": 2, "evidence_prs": [1, 2], "feedback_ids": []},
        ]
        feedback = [
            {"external_id": "reaction:old", "repo": "o/r", "pr": 1, "source": "stationed", "fp": "f1",
             "kind": "reaction", "sentiment": "negative", "body": "THUMBS_DOWN", "created_at": iso_ago(5),
             "author": "alice"},
            {"external_id": "reply:new1", "repo": "o/r", "pr": 2, "source": "stationed", "fp": "f2",
             "kind": "reply", "sentiment": "negative", "body": "intended", "created_at": iso_ago(2),
             "author": "bob"},
            {"external_id": "human:new2", "repo": "o/r", "pr": 3, "source": "human", "fp": None,
             "kind": "human_comment", "sentiment": None, "body": "use UTC", "created_at": iso_ago(1)},
            {"external_id": "human:new3", "repo": "o/r", "pr": 4, "source": "human", "fp": None,
             "kind": "human_comment", "sentiment": None, "body": "check tenant id", "created_at": iso_ago(1)},
        ]
        st = FakeStore({
            ("GET", "feedback"): feedback,
            ("GET", "findings"): [],
            ("GET", "rules"): existing,
        })
        batch_calls = []

        def fake_claude(prompt, cwd, tools, schema, **kw):
            batch_calls.append(prompt)
            if len(batch_calls) == 1:
                return ({"candidates": [{"text": "In this repo, always use UTC timestamps.", "signal_ids": ["s2"]}],
                         "matches": [{"rule_id": 1, "polarity": "supports", "signal_ids": ["s1"]},
                                     {"rule_id": 2, "polarity": "supports", "signal_ids": ["s1"]}]}, {})
            return ({"candidates": [], "matches": []}, {})

        logs = []
        summary = learn.run_repo(st, "o/r", thresholds={"batch_size": 2}, log=logs.append,
                                 run_claude=fake_claude, gate=lambda r: (True, "ok"), now=NOW)
        self.assertEqual(summary["batches"], 2)  # 3 unprocessed signals with batch_size=2 -> 2 batches
        self.assertEqual(summary["created"], 1)
        self.assertEqual(summary["activated"], [1])
        # Rule 1 text was never overwritten and rule 2 stayed disabled
        self.assertEqual(existing[0]["text"], "Human-edited rule text")
        self.assertEqual(existing[1]["status"], "disabled")
        for _, path, body, _ in st.table("PATCH", "rules"):
            if "id=eq.1" in path:
                self.assertNotIn("text", body)

    def test_model_error_degrades_gracefully(self):
        st = FakeStore({
            ("GET", "feedback"): [{"external_id": "human:1", "repo": "o/r", "pr": 1, "source": "human",
                                   "kind": "human_comment", "body": "check null", "created_at": iso_ago(1)}],
            ("GET", "findings"): [],
            ("GET", "rules"): [],
        })
        logs = []

        def boom(*a, **k):
            raise claude.ClaudeError("claude missing")

        summary = learn.run_repo(st, "o/r", log=logs.append, run_claude=boom, now=NOW)
        self.assertEqual(summary["created"], 0)
        self.assertTrue(any("model batch 1 failed" in m for m in logs))

    def test_repo_pass_never_changes_global_rules(self):
        glob = [{"id": 9, "repo": "*", "text": "Global rule", "status": "candidate", "evidence_for": 2,
                 "evidence_prs": [1], "feedback_ids": []}]
        st = FakeStore({
            ("GET", "feedback"): [{"external_id": f"human:{i}", "repo": "x/pub", "pr": i, "source": "human",
                                   "kind": "human_comment", "body": "flag X", "created_at": iso_ago(1)}
                                  for i in (1, 2, 3)],
            ("GET", "findings"): [],
            ("GET", "rules"): glob,
        })

        def fake_claude(prompt, cwd, tools, schema, **kw):
            return ({"candidates": [], "matches": [{"rule_id": 9, "polarity": "supports",
                                                    "signal_ids": ["s1", "s2", "s3"]}]}, {})

        summary = learn.run_repo(st, "x/pub", run_claude=fake_claude, gate=lambda r: (True, "ok"),
                                 log=lambda m: None, now=NOW)
        self.assertEqual(summary["activated"], [])
        self.assertEqual(st.table("PATCH", "rules"), [])

    def test_old_findings_join_recent_feedback_on_their_pr(self):
        st = FakeStore({("GET", "findings"): lambda m, path, b, p: (
            [{"id": 1, "repo": "o/r", "pr": 5, "fp": "a"}] if "pr=in.%285%29" in path or "pr=in.(5)" in path else [])})
        rows = learn.recent_findings(st, "o/r", iso_ago(30), [{"pr": 5}])
        self.assertEqual([r["id"] for r in rows], [1])

    def test_cron_skips_without_store(self):
        logs = []
        self.assertEqual(learn.cron(log=logs.append, environ={}), {})
        self.assertIn("store not configured", logs[0])


def by_repo(rows):
    """PostgREST-like GET: filter rows on the repo=eq. value and honour limit."""
    from urllib.parse import parse_qs, urlsplit

    def respond(method, path, body, prefer):
        q = parse_qs(urlsplit(path).query)
        repo = q["repo"][0].removeprefix("eq.")
        got = [r for r in rows if r["repo"] == repo]
        return got[:int(q["limit"][0])] if "limit" in q else got
    return respond


class Transitions(unittest.TestCase):
    def test_promotion_skips_rule_disabled_since_load(self):
        st = FakeStore({("PATCH", "rules"): []})
        self.assertFalse(learn.record_transition(st, 7, "candidate", "active", "ok", now=NOW))
        self.assertIn("status=eq.candidate", st.table("PATCH", "rules")[0][1])
        self.assertEqual(st.table("POST", "rule_transitions"), [])


class ActiveRulesAndPrompts(unittest.TestCase):
    def test_older_repo_rules_not_displaced_by_global_rules(self):
        rows = [{"id": i, "repo": "*", "text": f"Global rule {i}"} for i in range(1, 30)] + \
               [{"id": 100, "repo": "o/r", "text": "Repo rule"}]
        got = learn.load_active_rules(FakeStore({("GET", "rules"): by_repo(rows)}), "o/r")
        self.assertEqual((len(got), got[0]["id"]), (20, 100))

    def test_load_active_rules_prefers_repo_and_caps_at_20(self):
        rows = [{"id": i, "repo": "*", "text": f"Global rule {i}"} for i in range(1, 15)] + \
               [{"id": 100 + i, "repo": "o/r", "text": f"Repo rule {i}"} for i in range(1, 12)]
        st = FakeStore({("GET", "rules"): by_repo(rows)})
        got = learn.load_active_rules(st, "o/r", limit=50)
        self.assertEqual(len(got), 20)
        self.assertEqual(got[0]["repo"], "o/r")
        self.assertEqual(got[10]["repo"], "o/r")
        self.assertEqual(got[11]["repo"], "*")
        self.assertIn("status=eq.active", st.table("GET", "rules")[0][1])

    def test_load_active_rules_degrades_on_store_error(self):
        st = FakeStore({("GET", "rules"): store.StoreError("table missing")})
        self.assertEqual(learn.load_active_rules(st, "o/r"), [])
        self.assertEqual(learn.load_active_rules(None, "o/r"), [])

    def test_finder_and_verifier_prompts_include_learned_rules_capped_to_20(self):
        learned = [{"id": i, "text": f"In this repo, rule {i}."} for i in range(1, 26)]
        ctx = {"base_sha": "a" * 40, "head_sha": "b" * 40, "rules": {}, "prior_open": [],
               "diff": "", "title": "t", "body": "b", "learned_rules": learned}
        fp = engine.find_prompt("correctness", ctx)
        vp = engine.verify_prompt([{"id": "c1", "category": "bug", "severity": "severe", "file": "a.py",
                                    "start_line": 1, "end_line": 1, "title": "t", "explanation": "e"}],
                                  ctx, config.load(""))
        for prompt in (fp, vp):
            self.assertIn("LEARNED RULES (", prompt)
            self.assertIn("[rule:1] In this repo, rule 1.", prompt)
            self.assertIn("[rule:20] In this repo, rule 20.", prompt)
            self.assertNotIn("[rule:21]", prompt)

        ctx_empty = dict(ctx, learned_rules=[])
        self.assertNotIn("LEARNED RULES", engine.find_prompt("correctness", ctx_empty))
        self.assertNotIn("LEARNED RULES", engine.verify_prompt([], ctx_empty, config.load("")))

    def test_run_job_loads_active_rules_into_ctx(self):
        st = FakeStore({
            ("GET", "rules"): by_repo([{"id": 5, "repo": "o/r", "text": "In this repo, use utc."}]),
            ("POST", "reviews"): [{"id": 1}],
        })
        seen_ctx = {}

        class FakeGH:
            def check(self, *a, **k):
                pass

            def pr(self, n):
                return {"head": {"sha": "a" * 40}, "title": "t", "body": ""}

            def issue_comments(self, n):
                return []

        def fake_review(ctx, cfg, workdir, log):
            seen_ctx.update(ctx)
            return {"overview": "", "sections": [], "new": [], "fixed": [], "still_open": [],
                    "refuted": [], "dropped": [], "devin_dupes": [], "metas": []}

        job = {"repo": "o/r", "number": 3, "head_sha": "a" * 40, "base_ref": "main",
               "check_run_id": 1, "token": "t" * 30}
        with mock.patch.object(run, "fetch"), \
             mock.patch.object(run, "resolve_base", return_value=("refs/remotes/origin/main", "b" * 40)), \
             mock.patch.object(run.gitctx, "show", return_value="skip_devin_duplicates: false\n"), \
             mock.patch.object(run, "build_context", return_value={"files": ["a.py"], "hunk_diff": "+x\n",
                                                                   "diff": "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -0,0 +1 @@\n+x\n",
                                                                   "since_sha": None, "rules": {}, "prior_open": []}), \
             mock.patch.object(run.engine, "review", side_effect=fake_review), \
             mock.patch.object(run.post, "publish"):
            status = run.run_job(job, log=lambda m: None, gh=FakeGH(), st=st)
        self.assertEqual(status, "posted")
        self.assertEqual(seen_ctx["learned_rules"], [{"id": 5, "repo": "o/r", "text": "In this repo, use utc."}])


if __name__ == "__main__":
    unittest.main()


class RepoDiscovery(unittest.TestCase):
    def test_repo_with_only_a_fresh_dismissal_is_learned(self):
        st = FakeStore({("GET", "feedback"): [], ("GET", "rules"): [],
                        ("GET", "findings"): [{"repo": "o/late"}]})
        with mock.patch.object(learn, "run_repo", return_value={}) as rr:
            learn.run(st, log=lambda *_: None, now=NOW)
        self.assertEqual([c.args[1] for c in rr.call_args_list], ["o/late"])
