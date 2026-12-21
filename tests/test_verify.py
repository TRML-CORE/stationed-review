import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sr import config, engine, post, schema


def cand(**kw):
    c = {"id": "c1", "category": "bug", "severity": "non_severe", "file": "app/parser.py",
         "start_line": 3, "end_line": 4, "title": "Amount parser truncates commas",
         "explanation": "reads $1,500,000 as $1", "confidence": 0.8,
         "anchor": "return float(m.group(1))", "trigger": "parse('$1,500,000')"}
    c.update(kw)
    return c


def ev(verdict="confirmed", kind="traced", summary="checked", scope="unit", not_covered="io",
       command="", output="", native_replayed=None, duplicate_of=None, severity=None):
    e = {"kind": kind, "summary": summary, "scope": scope, "not_covered": not_covered}
    if command:
        e["command"] = command
    if output:
        e["output"] = output
    if native_replayed is not None:
        e["native_replayed"] = native_replayed
    v = {"verdict": verdict, "evidence": e}
    if duplicate_of:
        v["duplicate_of"] = duplicate_of
    if severity:
        v["severity"] = severity
    return v


class VerifyConfig(unittest.TestCase):
    def test_votes_default_by_effort_and_override(self):
        self.assertEqual(config.load("effort: quick")["verify"]["votes"], 1)
        self.assertEqual(config.load("effort: standard")["verify"]["votes"], 2)
        self.assertEqual(config.load("effort: deep")["verify"]["votes"], 3)
        self.assertEqual(config.load("effort: quick\nverify: {votes: 3}")["verify"]["votes"], 3)
        self.assertEqual(config.load("effort: deep\nverify: {votes: 0}")["verify"]["votes"], 3)
        self.assertEqual(config.load("effort: standard\nverify: {votes: true}")["verify"]["votes"], 2)

    def test_proof_default_and_validation(self):
        self.assertEqual(config.load("")["verify"]["proof"], "off")
        self.assertEqual(config.load("verify: {proof: weird}")["verify"]["proof"], "off")
        cfg_std = config.load("effort: standard\nverify: {proof: auto}")
        cfg_deep = config.load("effort: deep\nverify: {proof: auto}")
        self.assertFalse(engine.proof_enabled(cfg_std))
        self.assertTrue(engine.proof_enabled(cfg_deep))


class Votes(unittest.TestCase):
    def test_empty_or_false_verify_block_loads(self):
        self.assertTrue(config.load("mode: off\nverify:\n#  votes: 3\n")["verify"]["enabled"])
        self.assertFalse(config.load("mode: off\nverify: false\n")["verify"]["enabled"])

    def test_replay_effort_override_recomputes_default_votes(self):
        from sr import __main__ as cli
        seen = {}
        with mock.patch.object(cli.gitctx, "show", side_effect=lambda *a: "effort: quick"), \
                mock.patch.object(cli.engine, "review", side_effect=lambda ctx, cfg, *a, **k: seen.update(cfg) or {}), \
                mock.patch.object(cli, "build_context", return_value={}), mock.patch("builtins.print"):
            cli.main(["replay", "/tmp", "--base", "main", "--head", "h", "--effort", "deep"])
        self.assertEqual(seen.get("verify", {}).get("votes"), 3)

    def test_failed_pass_counts_as_unverified_vote(self):
        cs = [cand(id="c1")]
        agg = engine.aggregate_votes(cs, [{"c1": ev("confirmed", "ran", command="pytest", output="FAIL")}], total=2)
        self.assertEqual(agg["c1"]["verdict"], "unverified")

    def test_counterexample_needs_affirmative_native_replay(self):
        v = engine.normalize_verdict(dict(ev("confirmed", "counterexample_replayed", output="lean: x=1 fails"), id="c1"))
        self.assertEqual(v["verdict"], "unverified")

    def test_rejected_evidence_undoes_severity_upgrade(self):
        c = engine.apply_verdicts([cand(id="c1")], {"c1": ev("confirmed", "traced", severity="severe")})[0]
        self.assertEqual(c["severity"], "severe")
        with mock.patch.object(engine.gitctx, "show", return_value=None):
            out = engine.check_evidence([c], ".", "HEAD")[0]
        self.assertEqual((out["severity"], out["verified"]), ("non_severe", None))

    def test_rejected_evidence_keeps_downgrade_and_finder_confidence(self):
        c = engine.apply_verdicts([cand(id="c1", severity="severe", confidence=0.5)],
                                  {"c1": ev("confirmed", "ran", command="t", output="x", severity="non_severe")})[0]
        with mock.patch.object(engine.gitctx, "show", return_value=None):
            out = engine.check_evidence([c], ".", "HEAD")[0]
        self.assertEqual((out["severity"], out["confidence"]), ("non_severe", 0.4))

    def test_majority_required_to_confirm(self):
        cs = [cand(id="c1")]
        # 1 of 2 confirmed -> unverified
        agg = engine.aggregate_votes(cs, [{"c1": ev("confirmed", "ran", command="pytest", output="FAIL")},
                                          {"c1": ev("unverified", "traced")}])
        self.assertEqual(agg["c1"]["verdict"], "unverified")
        self.assertEqual(len(agg["c1"]["votes"]), 2)
        # 2 of 2 confirmed -> confirmed
        agg2 = engine.aggregate_votes(cs, [{"c1": ev("confirmed", "traced")},
                                           {"c1": ev("confirmed", "test_failed", command="pytest", output="FAIL")}])
        self.assertEqual(agg2["c1"]["verdict"], "confirmed")
        self.assertEqual(agg2["c1"]["kind"], "test_failed")
        # 2 of 3 confirmed -> confirmed
        agg3 = engine.aggregate_votes(cs, [{"c1": ev("confirmed", "traced")},
                                           {"c1": ev("confirmed", "traced")},
                                           {"c1": ev("unverified", "traced")}])
        self.assertEqual(agg3["c1"]["verdict"], "confirmed")
        self.assertEqual(len(agg3["c1"]["votes"]), 3)

    def test_ran_refutation_with_output_beats_traced_confirmations(self):
        cs = [cand(id="c1")]
        # 2 traced confirmations vs 1 concrete ran refutation -> refuted
        agg = engine.aggregate_votes(cs, [
            {"c1": ev("confirmed", "traced", summary="looks broken")},
            {"c1": ev("confirmed", "traced", summary="also looks broken")},
            {"c1": ev("refuted", "ran", command="python3 -m pytest", output="1 passed in 0.02s")},
        ])
        self.assertEqual(agg["c1"]["verdict"], "refuted")
        self.assertEqual(agg["c1"]["kind"], "ran")
        self.assertIn("1 passed", agg["c1"]["output"])

    def test_ran_refutation_without_output_does_not_override_majority(self):
        cs = [cand(id="c1")]
        agg = engine.aggregate_votes(cs, [
            {"c1": ev("confirmed", "traced")},
            {"c1": ev("confirmed", "traced")},
            {"c1": ev("refuted", "ran", command="pytest", output="   ")},
        ])
        self.assertEqual(agg["c1"]["verdict"], "confirmed")

    def test_native_confirmation_majority_not_overridden_by_minority_refutation(self):
        cs = [cand(id="c1")]
        agg = engine.aggregate_votes(cs, [
            {"c1": ev("confirmed", "ran", command="pytest", output="AssertionError")},
            {"c1": ev("confirmed", "traced")},
            {"c1": ev("refuted", "ran", command="pytest", output="passed on wrong input")},
        ])
        self.assertEqual(agg["c1"]["verdict"], "confirmed")
        self.assertEqual(agg["c1"]["kind"], "ran")

    def test_confirmed_finding_keeps_only_vote_summaries(self):
        agg = engine.aggregate_votes([cand(id="c1")], [{"c1": ev("confirmed")}, {"c1": ev("confirmed")}])
        v = engine.apply_verdicts([cand(id="c1")], agg)[0]["verified"]
        self.assertEqual([set(x) for x in v["votes"]], [{"vote", "verdict", "kind"}] * 2)

    def test_duplicate_of_majority_chains_and_cycles(self):
        cs = [cand(id="c1"), cand(id="c2"), cand(id="c3")]
        ctx = {"external": [{"file": "app/parser.py", "start_line": 1, "end_line": 5, "title": "Devin bug"}]}
        # Vote 1: c1->d1, c2->c1 (chain to d1); Vote 2: c1->d1, c2->d1; Vote 3: c1->d1, c2->c1
        agg = engine.aggregate_votes(cs, [
            {"c1": ev("confirmed", duplicate_of="d1"), "c2": ev("confirmed", duplicate_of="c1"), "c3": ev("confirmed")},
            {"c1": ev("confirmed", duplicate_of="d1"), "c2": ev("confirmed", duplicate_of="d1"), "c3": ev("confirmed")},
            {"c1": ev("confirmed", duplicate_of="d1"), "c2": ev("confirmed", duplicate_of="c1"), "c3": ev("confirmed")},
        ])
        self.assertEqual(agg["c1"]["duplicate_of"], "d1")
        self.assertEqual(agg["c2"]["duplicate_of"], "c1")
        self.assertEqual([c["id"] for c in engine.devin_duplicates(cs, agg, ctx)], ["c1", "c2"])
        # Passes agreeing that c2 duplicates c1 still agree when only one of them also links c1 to d1.
        split = engine.aggregate_votes(cs[:2], [
            {"c1": ev("confirmed"), "c2": ev("confirmed", duplicate_of="c1")},
            {"c1": ev("confirmed", duplicate_of="d1"), "c2": ev("confirmed", duplicate_of="c1")},
            {"c1": ev("confirmed"), "c2": ev("confirmed")},
        ])
        self.assertEqual(split["c2"]["duplicate_of"], "c1")
        self.assertEqual([c["id"] for c in engine.apply_verdicts(cs[:2], split)], ["c1"])
        # Passes that reach the same original through different links agree on it.
        cs3 = [cand(id="c1"), cand(id="c2"), cand(id="c3")]
        via = engine.aggregate_votes(cs3, [
            {"c1": ev("confirmed"), "c2": ev("confirmed", duplicate_of="c1"), "c3": ev("confirmed", duplicate_of="c2")},
            {"c1": ev("confirmed"), "c2": ev("confirmed", duplicate_of="c1"), "c3": ev("confirmed", duplicate_of="c1")},
        ])
        self.assertEqual(via["c3"]["duplicate_of"], "c1")
        # An original only one of two passes reached is not a majority.
        lone = engine.aggregate_votes(cs3, [
            {"c1": ev("confirmed"), "c2": ev("confirmed"), "c3": ev("confirmed", duplicate_of="c2")},
            {"c1": ev("confirmed"), "c2": ev("confirmed"), "c3": ev("confirmed", duplicate_of="c1")},
        ])
        self.assertIsNone(lone["c3"]["duplicate_of"])
        # Cycle across all votes must not drop candidates
        cyc = engine.aggregate_votes(cs[:2], [
            {"c1": ev("confirmed", duplicate_of="c2"), "c2": ev("confirmed", duplicate_of="c1")},
            {"c1": ev("confirmed", duplicate_of="c2"), "c2": ev("confirmed", duplicate_of="c1")},
        ])
        self.assertIsNone(cyc["c1"]["duplicate_of"])
        self.assertIsNone(cyc["c2"]["duplicate_of"])
        kept = engine.apply_verdicts(cs[:2], cyc)
        self.assertEqual([c["id"] for c in kept], ["c1", "c2"])

    def test_parallel_votes_use_independent_sandboxes(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d)
            g = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True)
            g("init", "-q")
            (repo / "a.py").write_text("x = 1\n")
            g("add", ".")
            g("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")
            head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
            seen_scratches = []

            def fake_run(prompt, cwd, tools, sch, **kw):
                seen_scratches.append(kw["extra_env"]["SR_SCRATCH"])
                return {"verdicts": [{"id": "c1", **ev("confirmed", "ran", command="pytest", output="FAIL")}]}, {"cost_usd": 0.1}

            cfg = config.load("effort: standard")  # 2 votes
            ctx = {"head_sha": head, "rules": {}}
            with mock.patch.object(engine.claude, "run", side_effect=fake_run):
                verdicts, metas = engine.verify([cand(id="c1")], ctx, cfg, str(repo), log=lambda *_: None)
            self.assertEqual(len(seen_scratches), 2)
            self.assertEqual(len(set(seen_scratches)), 2)
            self.assertEqual(verdicts["c1"]["verdict"], "confirmed")
            self.assertEqual(len(verdicts["c1"]["votes"]), 2)
            self.assertEqual(len(metas), 2)


class EvidenceChecks(unittest.TestCase):
    def _make_repo(self, files):
        d = tempfile.TemporaryDirectory()
        repo = Path(d.name)
        g = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True)
        g("init", "-q")
        for rel, content in files.items():
            p = repo / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content)
        g("add", ".")
        g("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")
        head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        return d, str(repo), head

    def test_file_lines_and_anchor_checks(self):
        d, repo, head = self._make_repo({"app/parser.py": "def parse(s):\n    m = re.match(r'\\d+', s)\n    return float(m.group(1))\n"})
        self.addCleanup(d.cleanup)
        good = cand(start_line=2, end_line=3, verified={"kind": "ran", "method": "ran", "evidence": "ok"})
        missing_file = cand(file="app/nope.py", verified={"kind": "ran", "method": "ran", "evidence": "ok"})
        bad_lines = cand(start_line=50, end_line=55, verified={"kind": "ran", "method": "ran", "evidence": "ok"})
        bad_anchor = cand(start_line=1, end_line=2, anchor="nonexistent_symbol()",
                          verified={"kind": "ran", "method": "ran", "evidence": "ok"})
        res = engine.check_evidence([good, missing_file, bad_lines, bad_anchor], repo, head)
        self.assertIsNotNone(res[0]["verified"])
        self.assertEqual(res[0]["confidence"], 0.8)
        for bad in res[1:]:
            self.assertIsNone(bad["verified"])
            self.assertLess(bad["confidence"], 0.8)

    def test_elsewhere_claim_requires_existing_caller_file_line(self):
        d, repo, head = self._make_repo({
            "app/parser.py": "def parse(s):\n    return float(s)\n",
            "app/caller.py": "from app.parser import parse\nx = parse('1,000')\n",
        })
        self.addCleanup(d.cleanup)
        base = dict(file="app/parser.py", start_line=1, end_line=2, anchor="return float(s)",
                    title="Breaks callers expecting int", explanation="other module callers fail")
        no_cite = cand(**base, verified={"kind": "traced", "method": "traced", "evidence": "breaks callers"})
        bad_cite = cand(**base, verified={"kind": "traced", "method": "traced", "evidence": "see app/missing.py:10"})
        bad_line = cand(**base, verified={"kind": "traced", "method": "traced", "evidence": "see app/caller.py:99"})
        good_cite = cand(**base, verified={"kind": "traced", "method": "traced", "evidence": "caller at app/caller.py:2"})
        res = engine.check_evidence([no_cite, bad_cite, bad_line, good_cite], repo, head)
        for bad in res[:3]:
            self.assertIsNone(bad["verified"])
            self.assertLess(bad["confidence"], 0.8)
        self.assertIsNotNone(res[3]["verified"])
        self.assertEqual(res[3]["confidence"], 0.8)
        scratch = cand(**base, verified={"kind": "traced", "method": "traced",
                                         "evidence": "caller at /tmp/sr-verify-ab12/tree/app/caller.py:2"})
        self.assertIsNotNone(engine.check_evidence([scratch], repo, head)[0]["verified"])
        own_anchor = cand(**base, verified={"kind": "traced", "method": "traced",
                                            "evidence": "see /tmp/sr-verify-ab12/tree/app/parser.py:2"})
        self.assertIsNone(engine.check_evidence([own_anchor], repo, head)[0]["verified"])
        singular = cand(**dict(base, title="Breaks the invoice caller", explanation="the caller gets a float"),
                        verified={"kind": "traced", "method": "traced", "evidence": "breaks it"})
        self.assertIsNone(engine.check_evidence([singular], repo, head)[0]["verified"])
        local = cand(**dict(base, title="Rejects valid amounts", explanation="a caller passes '1,000' and gets NaN"),
                     verified={"kind": "traced", "method": "traced", "evidence": "parse returns NaN"})
        self.assertIsNotNone(engine.check_evidence([local], repo, head)[0]["verified"])
        finder_cite = cand(**dict(base, evidence="caller at app/caller.py:2"),
                           verified={"kind": "traced", "method": "traced", "evidence": "breaks callers"})
        self.assertIsNone(engine.check_evidence([finder_cite], repo, head)[0]["verified"])


    def test_caller_check_skips_unverified_and_natively_reproduced_findings(self):
        d, repo, head = self._make_repo({"app/parser.py": "def parse(s):\n    return float(s)\n"})
        self.addCleanup(d.cleanup)
        base = dict(file="app/parser.py", start_line=1, end_line=2, anchor="return float(s)",
                    title="Parse fails", explanation="breaks callers", trigger="a caller passes '1,000'")
        unverified = cand(**base, confidence=0.72)
        ran = cand(**base, confidence=0.85, verified={"kind": "ran", "method": "ran", "evidence": "ValueError",
                                                      "output": "ValueError: could not convert"})
        no_output = cand(**base, confidence=0.85, verified={"kind": "test_failed", "method": "ran", "evidence": "fails"})
        res = engine.check_evidence([unverified, ran, no_output], repo, head)
        self.assertEqual(res[0]["confidence"], 0.72)
        self.assertIsNotNone(res[1]["verified"])
        self.assertEqual(res[1]["confidence"], 0.85)
        self.assertIsNone(res[2]["verified"])

class EvidenceLadderAndPost(unittest.TestCase):
    def test_schema_has_evidence_ladder(self):
        props = schema.VERIFY_SCHEMA["properties"]["verdicts"]["items"]["properties"]["evidence"]["properties"]
        self.assertEqual(set(props["kind"]["enum"]),
                         {"traced", "ran", "test_failed", "counterexample_replayed", "proved"})
        self.assertIn("scope", props)
        self.assertIn("not_covered", props)

    def test_code_proof_rules_enforced(self):
        # Counterexample not natively replayed -> unverified
        v1 = engine.normalize_verdict({"id": "c1", **ev("confirmed", "counterexample_replayed",
                                                        output="lean witness", native_replayed=False)})
        self.assertEqual(v1["verdict"], "unverified")
        # Counterexample natively replayed -> confirmed
        v2 = engine.normalize_verdict({"id": "c1", **ev("confirmed", "counterexample_replayed",
                                                        command="node replay.mjs", output="got $1", native_replayed=True)})
        self.assertEqual(v2["verdict"], "confirmed")
        self.assertEqual(v2["kind"], "counterexample_replayed")
        # Failed proof never confirms a bug
        v3 = engine.normalize_verdict({"id": "c1", **ev("confirmed", "proved", summary="Lean proof failed with sorry")})
        self.assertEqual(v3["verdict"], "unverified")
        # The verifier's prose can say "no sorry" or call the bug a failure; only checker output decides
        v4 = engine.normalize_verdict({"id": "c1", **ev("confirmed", "proved", output="PASS",
                                                        summary="spec failed for '$1,500,000'; proof complete, no sorry")})
        self.assertEqual(v4["verdict"], "confirmed")
        v5 = engine.normalize_verdict({"id": "c1", **ev("confirmed", "proved", output="declaration uses 'sorry'")})
        exited = engine.normalize_verdict({"id": "c1", **ev("confirmed", "proved", output="checking\n[exit 1]\n")})
        self.assertEqual(exited["verdict"], "unverified")
        native_then_proof = engine.normalize_verdict(
            {"id": "c1", **ev("confirmed", "proved", output="node repro.js\n[exit 1]\nlake build\n[exit 0]\n")})
        self.assertEqual(native_then_proof["verdict"], "confirmed")
        self.assertEqual(v5["verdict"], "unverified")
        from sr import claude
        env = claude.child_env({"CODE_PROOF_SKILL": "/srv/cp", "ELAN_HOME": "/srv/elan", "PATH": "/bin"})
        self.assertEqual((env["CODE_PROOF_SKILL"], env["ELAN_HOME"]), ("/srv/cp", "/srv/elan"))

    def test_verified_line_renders_all_kinds(self):
        self.assertIn("Not reproduced", post.verified_line({"verified": None}))
        self.assertIn("Reproduced by running `pytest`",
                      post.verified_line({"verified": {"kind": "ran", "command": "pytest", "output": "FAIL"}}))
        self.assertIn("Reproduced by failing test `npm test`",
                      post.verified_line({"verified": {"kind": "test_failed", "command": "npm test", "output": "1 failed"}}))
        self.assertIn("Counterexample replayed natively via `node replay.mjs`",
                      post.verified_line({"verified": {"kind": "counterexample_replayed", "command": "node replay.mjs",
                                                       "output": "$1", "scope": "comma amounts", "not_covered": "currency symbols"}}))
        proved = post.verified_line({"verified": {"kind": "proved", "scope": "LHL sequential model",
                                                  "not_covered": "termination", "evidence": "breeze_check PASS"}})
        self.assertIn("Proved under LHL sequential model; not covered: termination", proved)
        self.assertIn("Confirmed by tracing: line 3",
                      post.verified_line({"verified": {"kind": "traced", "evidence": "line 3"}}))


class ProofLane(unittest.TestCase):
    def test_proof_lane_activates_only_deep_auto_for_pure_candidates(self):
        pure = cand(id="c1", title="Amount parser reads $1,500,000 as $1")
        ui = cand(id="c2", file="app/button.tsx", title="Button hover color contrast",
                  explanation="CSS class is dark on dark", anchor="className='btn'", trigger="hover")
        cfg_deep = config.load("effort: deep\nverify: {proof: auto, votes: 1}")
        cfg_std = config.load("effort: standard\nverify: {proof: auto, votes: 1}")
        cfg_off = config.load("effort: deep\nverify: {proof: off, votes: 1}")
        self.assertEqual([c["id"] for c in engine.proof_candidates([pure, ui], cfg_deep)], ["c1"])
        self.assertEqual(engine.proof_candidates([pure, ui], cfg_std), [])
        self.assertEqual(engine.proof_candidates([pure, ui], cfg_off), [])

        with tempfile.TemporaryDirectory() as d:
            repo = Path(d)
            g = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True)
            g("init", "-q")
            (repo / "a.py").write_text("x = 1\n")
            g("add", ".")
            g("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")
            head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
            captured = {}

            def fake_run(prompt, cwd, tools, sch, **kw):
                captured["prompt"] = prompt
                captured["tools"] = tools
                captured["env"] = kw["extra_env"]
                return {"verdicts": []}, {}

            with mock.patch.object(engine.claude, "run", side_effect=fake_run):
                engine.verify([pure, ui], {"head_sha": head, "rules": {}}, cfg_deep, str(repo), log=lambda *_: None)
            self.assertIn("Bash(sr-prove)", captured["tools"])
            self.assertEqual(captured["env"].get("SR_PROOF"), "1")
            self.assertIn("PROOF LANE (Code Proof Breeze)", captured["prompt"])
            self.assertIn("c1", captured["prompt"])

    def test_sr_prove_modal_imports_installed_engine_and_local_degrades(self):
        sr_prove = Path(__file__).resolve().parents[1] / "bin" / "sr-prove"
        with tempfile.TemporaryDirectory() as d:
            home, scratch = Path(d, "home"), Path(d, "scratch")
            for root, who in ((home, "engine"), (scratch, "pr")):
                (root / "sr").mkdir(parents=True)
                (root / "sr" / "__init__.py").write_text("")
                (root / "sr" / "sandbox.py").write_text(
                    f"import os; print('{who}', os.environ.get('SR_SCRIPT'), os.environ.get('SR_PROOF'))\n")
            (scratch / ".sr").mkdir()
            (scratch / ".sr" / "prove.sh").write_text("true\n")
            env_modal = {"PATH": os.environ["PATH"], "SR_SANDBOX": "modal", "SR_HOME": str(home),
                         "SR_SCRATCH": str(scratch)}
            out = subprocess.run([str(sr_prove)], cwd=scratch, env=env_modal, capture_output=True, text=True)
            self.assertEqual(out.returncode, 0)
            self.assertEqual(out.stdout.strip(), "engine .sr/prove.sh 1")

            env_local = {"PATH": "/usr/bin:/bin", "HOME": d, "SR_SANDBOX": "local",
                         "CODE_PROOF_SKILL": str(Path(d, "missing")), "SR_SCRATCH": str(scratch)}
            out_local = subprocess.run([str(sr_prove)], cwd=scratch, env=env_local, capture_output=True, text=True)
            self.assertEqual(out_local.returncode, 0)
            self.assertIn("proof lane unavailable", out_local.stdout)


if __name__ == "__main__":
    unittest.main()
