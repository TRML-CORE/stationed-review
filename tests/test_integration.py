"""Cross-layer integration tests across post, store, learn, verify, finder, and eval."""
import unittest
from unittest import mock

from eval import replay as eval_replay
from sr import claude, config, engine, models, post, store


def _finding(fp="fp1", verified=None):
    return {
        "fp": fp, "category": "bug", "severity": "severe", "file": "a.py",
        "start_line": 10, "end_line": 12, "title": "Null deref",
        "explanation": "x can be None", "trigger": "x=None", "anchor": "x.foo()",
        "confidence": 0.9, "introduced_by_pr": True, "inline": True, "verified": verified,
    }


class StackIntegrationTests(unittest.TestCase):
    def test_evidence_ladder_in_summary_store_and_eval(self):
        findings = [
            _finding("f1", {"kind": "counterexample_replayed", "method": "ran", "command": "pytest", "output": "FAIL"}),
            _finding("f2", {"kind": "test_failed", "method": "ran", "command": "pytest", "output": "FAIL"}),
            _finding("f3", {"kind": "proved", "method": "proved", "scope": "ints", "evidence": "ok"}),
            _finding("f4", {"kind": "traced", "method": "traced", "evidence": "line 10"}),
            _finding("f5", None),
        ]
        st = {"v": 1, "mode": "on", "last_sha": "a" * 40, "findings": findings, "runs": []}
        result = {"overview": "ov", "sections": [], "new": findings, "fixed": [], "still_open": [],
                  "refuted": [], "dropped": [], "devin_dupes": []}
        meta = {"run_id": "r1", "engine": "sr", "model": "opus", "effort": "deep",
                "head_sha": "a" * 40, "duration_s": 10, "cost_usd": 0.5}
        body = post.summary_body(result, st, meta)
        self.assertEqual(body.count("✅ reproduced"), 2)
        self.assertEqual(body.count("✅ proved"), 1)

        ev_counts = eval_replay.verifier_summary(findings)
        self.assertEqual(ev_counts, {"ran": 2, "proved": 1, "traced": 1, "unverified": 1})

        # Store SQL schema constrains verified_method to ('ran', 'traced') or NULL.
        rows = {f["fp"]: store.finding_row(f, "o/r", 1, "a" * 40, 99) for f in findings}
        self.assertEqual(rows["f1"]["verified_method"], "ran")
        self.assertEqual(rows["f2"]["verified_method"], "ran")
        self.assertIsNone(rows["f3"]["verified_method"])
        self.assertEqual(rows["f4"]["verified_method"], "traced")
        self.assertIsNone(rows["f5"]["verified_method"])

    def test_votes_citing_different_devin_ids_still_drop_as_devin_duplicate(self):
        cands = [{"id": "c1", "file": "a.py", "start_line": 1, "end_line": 2, "title": "bug"}]
        ctx = {"external": [
            {"file": "a.py", "start_line": 1, "end_line": 2, "title": "Devin bug 1"},
            {"file": "a.py", "start_line": 5, "end_line": 6, "title": "Devin bug 2"},
        ]}
        agg = engine.aggregate_votes(cands, [
            {"c1": {"verdict": "confirmed", "duplicate_of": "d1"}},
            {"c1": {"verdict": "confirmed", "duplicate_of": "d2"}},
        ])
        self.assertIn(agg["c1"]["duplicate_of"], ("d1", "d2"))
        self.assertEqual([c["id"] for c in engine.devin_duplicates(cands, agg, ctx)], ["c1"])

    def test_prompts_combine_learned_rules_context_chunks_and_proof_lane(self):
        ctx = {
            "base_sha": "b" * 40, "head_sha": "a" * 40, "diff": "+x\n", "rules": {"REVIEW.md": "check nulls"},
            "prior_open": [], "title": "t", "body": "b",
            "learned_rules": [{"id": 7, "text": "Always validate tenant_id."}],
            "context": {
                "wiki": {"docs/arch.md": "arch notes"},
                "incidents": [{"sha": "1234567", "date": "2026-01-01", "subject": "fix outage"}],
                "linear": [{"id": "ENG-1", "title": "Fix bug"}],
            },
        }
        chunk_obj = {"id": "chunk1", "files": ["a.py"], "diff": "+x\n", "changed_lines": 1}
        fp = engine.find_prompt("correctness", ctx, chunk_obj=chunk_obj, files_to_read=["b.py"])
        for needle in ("LEARNED RULES", "[rule:7]", "REPO CONTEXT", "PAST INCIDENTS",
                       "CHUNK FILES: a.py", "SUGGESTED CONTEXT FILES TO READ: b.py", "LINEAR"):
            self.assertIn(needle, fp)

        bp = engine.blind_spot_prompt(ctx, chunk_obj, [], files_to_read=["b.py"])
        self.assertIn("[rule:7]", bp)
        self.assertIn("CHUNK FILES: a.py", bp)

        cfg = config.load("effort: deep\nverify:\n  proof: auto\n")
        cand = {"id": "c1", "category": "bug", "severity": "severe", "file": "parser.py",
                "start_line": 1, "end_line": 3, "title": "parse amount overflow", "explanation": "bad"}
        vp = engine.verify_prompt([cand], ctx, cfg, proof_cands=[cand])
        self.assertIn("PROOF LANE", vp)
        self.assertIn("LEARNED RULES", vp)
        self.assertIn("[rule:7]", vp)

    def test_eval_overrides_and_models_extra_env(self):
        base = config.load("")
        ov = eval_replay._apply_overrides(base, {"effort": "quick", "model": "sonnet"})
        self.assertEqual(ov["verify"]["votes"], 1)
        self.assertEqual(ov["finder_models"], ["sonnet"])
        self.assertEqual(ov["budget"]["max_turns"], config.TURNS["quick"][0])

        seen = {}
        def fake_claude_run(prompt, cwd, tools, schema, **kw):
            seen.update(kw)
            return {"verdicts": []}, {"cost_usd": 0.1}

        with mock.patch.object(claude, "run", side_effect=fake_claude_run):
            models.run("p", ".", [], {}, model="opus", extra_env={"SR_SCRATCH": "/tmp/x", "SR_PROOF": "1"})
        self.assertEqual(seen["extra_env"], {"SR_SCRATCH": "/tmp/x", "SR_PROOF": "1"})


if __name__ == "__main__":
    unittest.main()
