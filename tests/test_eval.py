import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sr import state
from eval import build, config as eval_config, replay, score


def _init_git_repo(path):
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)

    def g(*args):
        return subprocess.run(
            ["git", "-C", str(path), *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    g("init", "-q", "-b", "main")
    g("config", "user.email", "t@t")
    g("config", "user.name", "t")
    return g


class EvalConfigTests(unittest.TestCase):
    def test_seed_config_has_vcdossier_prs_and_optional_genius_ai(self):
        cfg = eval_config.load_config()
        by_repo = {r["repo"]: r for r in cfg["repos"]}
        self.assertEqual(
            by_repo["TRML-CORE/vcdossier-web"]["prs"],
            [223, 224, 226, 227, 228, 230, 231, 233, 235, 236, 237, 240, 243, 244, 245, 246, 247],
        )
        self.assertTrue(by_repo["StationedAI/genius-ai"]["optional"])
        self.assertEqual(by_repo["StationedAI/genius-ai"]["token_env"], "GITHUB_PAT_JADAN")

    def test_resolve_token_prefers_entry_env(self):
        tok = eval_config.resolve_token(
            {"token_env": "GITHUB_PAT_JADAN"},
            environ={"GITHUB_PAT_JADAN": "pat-j", "GITHUB_TOKEN": "gh-t"},
            gh_fallback=False,
        )
        self.assertEqual(tok, "pat-j")


    def test_resolve_token_without_gh_returns_none(self):
        with mock.patch.object(eval_config.subprocess, "run", side_effect=FileNotFoundError("gh")):
            self.assertIsNone(eval_config.resolve_token(None, environ={}))


class EvalBuildTests(unittest.TestCase):
    def _sample_pr(self, number, sticky_body=""):
        return {
            "number": number,
            "title": f"PR {number}",
            "body": "PR description",
            "state": "MERGED",
            "merged": True,
            "mergedAt": "2026-12-10T00:00:00Z",
            "baseRefName": "main",
            "baseRefOid": "a" * 40,
            "headRefOid": "b" * 40,
            "mergeCommit": {"oid": "c" * 40},
            "commits": {"nodes": [{"commit": {"oid": "1" * 40}}, {"commit": {"oid": "b" * 40}}]},
            "reviews": {"nodes": [{"author": {"login": "devin-ai-integration"}, "commit": {"oid": "1" * 40}, "state": "COMMENTED"}]},
            "reviewThreads": {
                "nodes": [
                    {
                        "id": "T1",
                        "isResolved": True,
                        "isOutdated": False,
                        "path": "app.py",
                        "line": 10,
                        "originalLine": 10,
                        "startLine": 10,
                        "originalStartLine": 10,
                        "comments": {
                            "nodes": [
                                {"databaseId": 1, "author": {"login": "devin-ai-integration[bot]"},
                                 "body": "<!-- devin-review-comment {\"id\":\"1\"} -->\n**Null deref**\nExplanation",
                                 "commit": {"oid": "1" * 40}, "originalCommit": {"oid": "1" * 40}},
                                {"databaseId": 2, "author": {"login": "alice"}, "body": "Fixed in latest commit!"},
                            ]
                        },
                    },
                    {
                        "id": "T2",
                        "isResolved": True,
                        "isOutdated": False,
                        "path": "app.py",
                        "line": 20,
                        "originalLine": 20,
                        "startLine": 20,
                        "originalStartLine": 20,
                        "comments": {
                            "nodes": [
                                {"databaseId": 3, "author": {"login": "devin-ai-integration"},
                                 "body": "**Style issue**\nNot real",
                                 "commit": {"oid": "1" * 40}, "originalCommit": {"oid": "1" * 40}},
                                {"databaseId": 4, "author": {"login": "alice"}, "body": "False positive, intended behavior."},
                            ]
                        },
                    },
                    {
                        "id": "T3",
                        "isResolved": False,
                        "isOutdated": False,
                        "path": "app.py",
                        "line": 30,
                        "originalLine": 30,
                        "startLine": 30,
                        "originalStartLine": 30,
                        "comments": {
                            "nodes": [
                                {"databaseId": 5, "author": {"login": "devin-ai-integration"},
                                 "body": "**Missing check**\nStill open",
                                 "commit": {"oid": "1" * 40}, "originalCommit": {"oid": "1" * 40}},
                            ]
                        },
                    },
                    {
                        "id": "T4",
                        "isResolved": False,
                        "isOutdated": False,
                        "path": "app.py",
                        "line": 40,
                        "originalLine": 40,
                        "startLine": 40,
                        "originalStartLine": 40,
                        "comments": {
                            "nodes": [
                                {"databaseId": 6, "author": {"login": "trml-bridge"},
                                 "body": "🔴 **Bug (severe): Race**\n<!-- stationed-review {\"v\":1,\"fp\":\"fp1\",\"cat\":\"bug\",\"sev\":\"severe\"} -->",
                                 "commit": {"oid": "1" * 40}, "originalCommit": {"oid": "1" * 40}},
                            ]
                        },
                    },
                    {
                        "id": "T5",
                        "isResolved": False,
                        "isOutdated": False,
                        "path": "app.py",
                        "line": 50,
                        "originalLine": 50,
                        "startLine": 50,
                        "originalStartLine": 50,
                        "comments": {
                            "nodes": [
                                {"databaseId": 7, "author": {"login": "bob"}, "body": "Please guard empty input here.",
                                 "commit": {"oid": "1" * 40}, "originalCommit": {"oid": "1" * 40}},
                            ]
                        },
                    },
                ]
            },
            "comments": {"nodes": [{"databaseId": 99, "author": {"login": "trml-bridge"}, "body": sticky_body}] if sticky_body else []},
        }

    def test_extract_pr_case_labels_outcomes_and_separates_answer_key(self):
        st = {
            "v": 1,
            "last_sha": "b" * 40,
            "findings": [
                {"fp": "fp1", "file": "app.py", "start_line": 40, "end_line": 40, "title": "Race", "category": "bug", "severity": "severe"},
                {"fp": "fp2", "file": "db.py", "start_line": 12, "end_line": 12, "title": "Leak", "category": "bug", "severity": "non_severe"},
            ],
            "runs": [],
        }
        sticky = state.STICKY + "\n" + state.dump(st)
        corpus, key = build.extract_pr_case("TRML-CORE/vcdossier-web", self._sample_pr(243, sticky_body=sticky))
        self.assertEqual(corpus["id"], "TRML-CORE/vcdossier-web#243")
        self.assertNotIn("devin_findings", corpus)
        self.assertNotIn("stationed_findings", corpus)
        self.assertEqual([d["outcome"] for d in key["devin_findings"]], ["fixed", "rejected", "open_at_merge"])
        self.assertEqual(key["devin_findings"][0]["title"], "Null deref")
        self.assertEqual(sorted(f["fp"] for f in key["stationed_findings"]), ["fp1", "fp2"])
        self.assertEqual(len(key["human_comments"]), 1)
        self.assertEqual(key["human_comments"][0]["author"], "bob")

    def test_batched_fetch_and_optional_404_skip(self):
        queries = []

        class FakeClient:
            def __init__(self, repo):
                self.repo = repo

            def query(self, text, variables=None):
                queries.append((self.repo, text))
                if self.repo == "StationedAI/genius-ai":
                    raise build.GraphQLError("not found", not_found=True, status=404)
                return {
                    "rateLimit": {"remaining": 4000, "resetAt": "2099-01-01T00:00:00Z", "cost": 1},
                    "repository": {
                        "pr_1": EvalBuildTests()._sample_pr(1),
                        "pr_2": EvalBuildTests()._sample_pr(2),
                        "pr_3": EvalBuildTests()._sample_pr(3),
                    },
                }, []

        with tempfile.TemporaryDirectory() as d:
            cfg_path = Path(d) / "cfg.json"
            cfg_path.write_text(json.dumps({
                "repos": [
                    {"repo": "TRML-CORE/vcdossier-web", "prs": [1, 2, 3], "optional": False},
                    {"repo": "StationedAI/genius-ai", "prs": [10], "optional": True},
                ]
            }))
            with mock.patch.object(build, "resolve_token", return_value="fake-tok"):
                info = build.build_corpus(
                    config_path=str(cfg_path),
                    out_dir=str(Path(d) / "out"),
                    page_size=2,
                    client_factory=lambda tok, repo: FakeClient(repo),
                    log=lambda m: None,
                )
            # Each sample PR has Devin findings on an earlier commit, so it splits into 2 rounds.
            self.assertEqual(info["count"], 6)
            # 3 PRs with page_size=2 => 2 batched queries for vcdossier-web + 1 for optional genius-ai
            vc_queries = [q for r, q in queries if r == "TRML-CORE/vcdossier-web"]
            self.assertEqual(len(vc_queries), 2)
            corpus_rows = build.read_jsonl(info["corpus"])
            key_rows = build.read_jsonl(info["answer_keys"])
            self.assertEqual([r["id"] for r in corpus_rows], [r["id"] for r in key_rows])

    def test_szz_incident_finds_introducing_commit(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / "repo"
            g = _init_git_repo(repo)
            (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n")
            g("add", ".")
            g("commit", "-qm", "init")

            # Introducing commit adds buggy line
            (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n\ndef div(a, b):\n    return a / b\n")
            g("add", ".")
            g("commit", "-qm", "add div without zero check")
            intro_sha = g("rev-parse", "HEAD")

            # Unrelated commit
            (repo / "readme.txt").write_text("hello\n")
            g("add", ".")
            g("commit", "-qm", "docs")
            fix_base = g("rev-parse", "HEAD")

            # Fix commit fixes line 5
            (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n\ndef div(a, b):\n    return 0 if b == 0 else a / b\n")
            g("add", ".")
            g("commit", "-qm", "fix div by zero")
            fix_sha = g("rev-parse", "HEAD")

            corpus, key = build.build_incident_case(
                "TRML-CORE/demo",
                {"fix_pr": 99, "fix_sha": fix_sha, "fix_base_sha": fix_base, "description": "Division by zero"},
                str(repo),
                client=None,
            )
            self.assertEqual(corpus["id"], "TRML-CORE/demo#incident-99")
            self.assertEqual(corpus["head_sha"], intro_sha)
            self.assertEqual(key["incident_findings"][0]["introducing_sha"], intro_sha)
            self.assertEqual(key["incident_findings"][0]["file"], "calc.py")


class EvalReplayTests(unittest.TestCase):
    def _make_source_repo(self, root):
        repo = Path(root) / "src"
        g = _init_git_repo(repo)
        (repo / "app.py").write_text("x = 1\n")
        g("add", ".")
        g("commit", "-qm", "base")
        base_sha = g("rev-parse", "HEAD")

        (repo / "app.py").write_text("x = 2\n")
        g("add", ".")
        g("commit", "-qm", "pr head")
        head_sha = g("rev-parse", "HEAD")

        (repo / "future.py").write_text("secret = 'later'\n")
        g("add", ".")
        g("commit", "-qm", "later commit after PR")
        g("remote", "add", "origin", "https://example.invalid/repo.git")
        return repo, base_sha, head_sha

    def test_frozen_repo_has_only_two_commits_no_remote_no_later_history(self):
        with tempfile.TemporaryDirectory() as d:
            src, base_sha, head_sha = self._make_source_repo(d)
            frozen = Path(d) / "frozen"
            b_commit, h_commit = replay.create_frozen_repo(src, base_sha, head_sha, frozen)
            count = subprocess.run(
                ["git", "-C", str(frozen), "rev-list", "--count", "HEAD"],
                check=True, capture_output=True, text=True,
            ).stdout.strip()
            remotes = subprocess.run(
                ["git", "-C", str(frozen), "remote"],
                check=True, capture_output=True, text=True,
            ).stdout.strip()
            self.assertEqual(count, "2")
            self.assertEqual(remotes, "")
            self.assertFalse((frozen / "future.py").exists())
            self.assertEqual((frozen / "app.py").read_text(), "x = 2\n")
            self.assertNotEqual(b_commit, h_commit)

    def test_local_and_modal_runners_and_bundle_sanitization(self):
        with tempfile.TemporaryDirectory() as d:
            src, base_sha, head_sha = self._make_source_repo(d)
            case = {
                "id": "TRML-CORE/demo#1",
                "repo": "TRML-CORE/demo",
                "pr_number": 1,
                "title": "Change x",
                "body": "Body",
                "base_sha": base_sha,
                "head_sha": head_sha,
                "devin_findings": [{"should": "never leak"}],
            }

            def fake_review(ctx, cfg, repo_dir, log=print):
                self.assertEqual(ctx["files"], ["app.py"])
                return {
                    "new": [
                        {"file": "app.py", "start_line": 1, "end_line": 1, "title": "Bug", "explanation": "e",
                         "category": "bug", "severity": "severe", "confidence": 0.9,
                         "verified": {"method": "ran"}},
                        {"file": "app.py", "start_line": 1, "end_line": 1, "title": "Bug2", "explanation": "e",
                         "category": "bug", "severity": "non_severe", "confidence": 0.8,
                         "verified": {"method": "traced"}},
                    ],
                    "refuted": [],
                    "dropped": [],
                    "metas": [{"step": "find:correctness", "cost_usd": 0.12}, {"step": "verify", "cost_usd": 0.08}],
                }

            local = replay.LocalRunner(review_fn=fake_review, log=lambda m: None)
            rec = local.run(src, case)
            self.assertEqual(rec["case_id"], "TRML-CORE/demo#1")
            self.assertAlmostEqual(rec["cost_usd"], 0.2)
            self.assertEqual(rec["verifier_methods"], {"ran": 1, "traced": 1, "unverified": 0})
            self.assertIsNone(rec["error"])

            # ModalRunner packs bundle (without leaked answer keys) and invokes remote_fn.
            seen = {}

            def fake_modal_remote(bundle_bytes, overrides):
                seen["overrides"] = overrides
                with tempfile.TemporaryDirectory() as td:
                    unpacked_case, _, _ = replay.unpack_bundle(bundle_bytes, Path(td) / "r")
                    seen["case"] = unpacked_case
                return replay.replay_bundle(bundle_bytes, cfg_overrides=overrides, review_fn=fake_review, log=lambda m: None)

            modal_runner = replay.ModalRunner(remote_fn=fake_modal_remote)
            mrec = modal_runner.run(src, case, cfg_overrides={"effort": "quick"})
            self.assertNotIn("devin_findings", seen["case"])
            self.assertEqual(seen["overrides"], {"effort": "quick"})
            self.assertEqual(len(mrec["findings"]), 2)


class EvalScoreTests(unittest.TestCase):
    def test_root_cause_matching_partial_and_fair_noise_arbiter(self):
        calls = []

        def fake_judge(prompt, schema_obj):
            calls.append(prompt)
            if "ANSWER KEY ITEM:" in prompt:
                if "Null deref" in prompt:
                    return {"verdict": "hit", "matched_finding_index": 0, "reason": "same root cause"}
                if "Cache leak" in prompt:
                    return {"verdict": "partial", "matched_finding_index": 1, "reason": "same area, partial"}
                if "Rejected style" in prompt:
                    return {"verdict": "hit", "matched_finding_index": 2, "reason": "same item"}
                if "Div by zero" in prompt:
                    return {"verdict": "hit", "matched_finding_index": 0, "reason": "exact match"}
                return {"verdict": "miss", "matched_finding_index": None, "reason": "missed"}
            # Engine-only findings: finding index 3 (disagreement -> arbiter says valid) and 4 (both say nit)
            if "Real race" in prompt:
                if "tie-breaking arbiter" in prompt:
                    return {"label": "valid", "reason": "confirmed race"}
                if "noise-averse" in prompt:
                    return {"label": "nit", "reason": "maybe unlikely"}
                return {"label": "valid", "reason": "real race"}
            return {"label": "nit", "reason": "minor naming"}

        with tempfile.TemporaryDirectory() as d:
            replay_path = Path(d) / "results.jsonl"
            keys_path = Path(d) / "keys.jsonl"
            out_json = Path(d) / "report.json"
            out_md = Path(d) / "report.md"

            build.write_jsonl(replay_path, [
                {
                    "case_id": "R#1",
                    "findings": [
                        {"file": "a.py", "start_line": 99, "end_line": 99, "title": "NPE on user"},
                        {"file": "a.py", "start_line": 50, "end_line": 50, "title": "Cache grows"},
                        {"file": "a.py", "start_line": 20, "end_line": 20, "title": "Rejected style"},
                        {"file": "b.py", "start_line": 10, "end_line": 10, "title": "Real race"},
                        {"file": "c.py", "start_line": 5, "end_line": 5, "title": "Rename var"},
                    ],
                    "duration_s": 10.0,
                    "cost_usd": 0.50,
                    "verifier_methods": {"ran": 3, "traced": 1, "unverified": 1},
                },
                {
                    "case_id": "R#inc",
                    "findings": [{"file": "calc.py", "start_line": 5, "end_line": 5, "title": "Zero division"}],
                    "duration_s": 30.0,
                    "cost_usd": 0.30,
                    "verifier_methods": {"ran": 1, "traced": 0, "unverified": 0},
                },
            ])
            build.write_jsonl(keys_path, [
                {
                    "id": "R#1",
                    "devin_findings": [
                        {"key_id": "k1", "outcome": "fixed", "file": "a.py", "start_line": 10, "end_line": 10, "title": "Null deref", "body": ""},
                        {"key_id": "k2", "outcome": "fixed", "file": "a.py", "start_line": 50, "end_line": 50, "title": "Cache leak", "body": ""},
                        {"key_id": "k3", "outcome": "rejected", "file": "a.py", "start_line": 20, "end_line": 20, "title": "Rejected style", "body": ""},
                    ],
                    "incident_findings": [],
                    "human_comments": [],
                },
                {
                    "id": "R#inc",
                    "devin_findings": [],
                    "incident_findings": [
                        {"key_id": "inc1", "outcome": "incident", "file": "calc.py", "start_line": 5, "end_line": 5, "title": "Div by zero", "body": ""},
                    ],
                    "human_comments": [],
                },
            ])

            judge = score.JudgeClient(call_fn=fake_judge)
            report, md = score.score_run(str(replay_path), str(keys_path), judge=judge, out_json=str(out_json), out_md=str(out_md))

            # Devin fixed recall: (1.0 + 0.5) / 2 = 0.75
            self.assertEqual(report["recall_devin_fixed"], 0.75)
            # Incident recall: 1.0 / 1 = 1.0
            self.assertEqual(report["recall_incidents"], 1.0)
            # Valid-only precision:
            #   R#1: idx 0 (valid hit), idx 1 (valid partial), idx 2 (rejected -> NOT valid), idx 3 (arbiter valid), idx 4 (nit -> NOT valid) => 3/5
            #   R#inc: idx 0 (valid hit) => 1/1
            #   Total: 4/6 = 0.6667
            self.assertEqual(report["valid_only_precision"], round(4 / 6, 4))
            # Devin overlap: 3/6 = 0.5
            self.assertEqual(report["devin_overlap"], 0.5)
            self.assertEqual(report["median_time_s"], 20.0)
            self.assertEqual(report["cost_per_review_usd"], 0.4)
            self.assertEqual(report["verifier_ran_vs_traced"]["ran"], 4)
            self.assertEqual(report["verifier_ran_vs_traced"]["traced"], 1)
            self.assertTrue(out_json.exists() and out_md.exists())
            self.assertIn("| R#1 |", md)
            # Arbiter was called once (for "Real race") and skipped for "Rename var"
            self.assertEqual(sum(1 for p in calls if "tie-breaking arbiter" in p), 1)

    def test_judge_backend_prefers_openai_responses_api_and_falls_back_to_claude(self):
        c_claude = score.JudgeClient(openai_api_key="")
        self.assertEqual(c_claude.backend, "claude")

        c_openai = score.JudgeClient(openai_api_key="sk-test")
        self.assertEqual(c_openai.backend, "openai")

        fake_resp = mock.MagicMock()
        fake_resp.read.return_value = json.dumps(
            {"output": [{"content": [{"text": json.dumps({"label": "valid", "reason": "ok"})}]}]}
        ).encode()
        fake_resp.__enter__.return_value = fake_resp

        with mock.patch("urllib.request.urlopen", return_value=fake_resp) as m_open:
            out = c_openai.judge("test prompt", score.VERDICT_SCHEMA)
            self.assertEqual(out, {"label": "valid", "reason": "ok"})
            req = m_open.call_args[0][0]
            self.assertEqual(req.full_url, score.OPENAI_RESPONSES_API)
            sent = json.loads(req.data.decode())
            self.assertEqual(sent["text"]["format"]["type"], "json_schema")


class PreMergeBase(unittest.TestCase):
    def test_base_containing_head_uses_merge_parent(self):
        import tempfile
        from eval import replay
        with tempfile.TemporaryDirectory() as d:
            g = lambda *a: subprocess.run(["git", "-C", d, *a], check=True, capture_output=True, text=True).stdout.strip()
            g("init", "-q", "-b", "main"); g("config", "user.email", "t@t"); g("config", "user.name", "t")
            g("commit", "-q", "--allow-empty", "-m", "root"); root = g("rev-parse", "HEAD")
            g("checkout", "-q", "-b", "pr"); g("commit", "-q", "--allow-empty", "-m", "pr"); head = g("rev-parse", "HEAD")
            g("checkout", "-q", "main"); g("commit", "-q", "--allow-empty", "-m", "other"); other = g("rev-parse", "HEAD")
            g("merge", "-q", "--no-ff", "-m", "merge", "pr"); g("commit", "-q", "--allow-empty", "-m", "after")
            base = g("rev-parse", "HEAD")
            self.assertEqual(replay._resolve_base_commit(d, base, head), root)
            self.assertNotEqual(replay._resolve_base_commit(d, base, head), other)


class SplitRounds(unittest.TestCase):
    def test_one_case_per_devin_reviewed_commit(self):
        from eval import build
        corpus = {"id": "o/r#1", "head_sha": "c" * 40, "reviewed_commits": ["a" * 40, "b" * 40, "c" * 40]}
        key = {"id": "o/r#1", "devin_findings": [{"commit_oid": "b" * 40}, {"commit_oid": "a" * 40}],
               "stationed_findings": [{"fp": "x"}], "human_comments": []}
        out = build.split_rounds(corpus, key)
        self.assertEqual([c["id"] for c, _ in out], ["o/r#1@aaaaaaa", "o/r#1@bbbbbbb", "o/r#1"])
        self.assertEqual([c["head_sha"][0] for c, _ in out], ["a", "b", "c"])
        self.assertEqual([len(k["devin_findings"]) for _, k in out], [1, 1, 0])

    def test_current_head_is_last_round_after_a_rebase(self):
        from eval import build
        corpus = {"id": "o/r#1", "head_sha": "c" * 40, "reviewed_commits": ["c" * 40, "a" * 40]}
        key = {"id": "o/r#1", "devin_findings": [{"commit_oid": "a" * 40}, {"commit_oid": "c" * 40}],
               "stationed_findings": [{"fp": "x"}], "human_comments": []}
        out = build.split_rounds(corpus, key)
        self.assertEqual([c["id"] for c, _ in out], ["o/r#1@aaaaaaa", "o/r#1"])
        self.assertEqual(out[-1][1]["stationed_findings"], [{"fp": "x"}])
        self.assertEqual(out[-1][1]["stationed_findings"], [{"fp": "x"}])
        self.assertEqual(build.split_rounds(dict(corpus), {"devin_findings": [{"commit_oid": "c" * 40}]})[0][0]["id"], "o/r#1")


class ReviewThreadFixes(unittest.TestCase):
    def test_codex_replay_model_keeps_a_claude_fallback(self):
        from sr import config as sr_config, engine
        cfg = replay._apply_overrides(sr_config.load(""), {"model": "codex:gpt-5.4"})
        self.assertEqual(cfg["finder_models"], ["codex:gpt-5.4"])
        self.assertEqual(cfg["model"], "opus")
        self.assertEqual(engine.verifier_model(cfg), "opus")

    def test_szz_ignores_base_commits_after_the_fork(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / "repo"
            g = _init_git_repo(repo)
            (repo / "calc.py").write_text("def div(a, b):\n    return a / b\n")
            g("add", "."); g("commit", "-qm", "intro")
            intro = g("rev-parse", "HEAD")
            g("checkout", "-qb", "fix")
            (repo / "calc.py").write_text("def div(a, b):\n    return 0 if b == 0 else a / b\n")
            g("commit", "-qam", "fix")
            fix = g("rev-parse", "HEAD")
            g("checkout", "-q", "main")
            (repo / "other.py").write_text("".join(f"x{i} = {i}\n" for i in range(20)))
            g("add", "."); g("commit", "-qm", "unrelated")
            base_tip = g("rev-parse", "HEAD")
            sha, _ = build.szz_introducing_commit(str(repo), base_tip, fix)
            self.assertEqual(sha, intro)
            # An explicit baseline is used as given, even when it is not an ancestor of the fix.
            sha, _ = build.szz_introducing_commit(str(repo), base_tip, fix, fork_point=False)
            self.assertEqual(sha, base_tip)

    def test_one_judge_error_keeps_the_other_cases(self):
        calls = {"n": 0}

        def flaky(prompt, schema_obj):
            calls["n"] += 1
            if calls["n"] == 1:
                raise score.JudgeError("OpenAI HTTP 429")
            return {"label": "valid", "reason": "ok"}

        with tempfile.TemporaryDirectory() as d:
            rp, kp, oj = Path(d) / "r.jsonl", Path(d) / "k.jsonl", Path(d) / "o.json"
            build.write_jsonl(rp, [{"case_id": f"R#{i}", "findings": [{"file": "a.py", "start_line": 1,
                                    "end_line": 1, "title": "t"}], "duration_s": 1.0, "cost_usd": 0.1}
                                   for i in range(3)])
            build.write_jsonl(kp, [{"id": f"R#{i}"} for i in range(3)])
            report, _ = score.score_run(str(rp), str(kp), judge=score.JudgeClient(call_fn=flaky), out_json=str(oj))
            self.assertEqual(report["cases"], 2)
            self.assertEqual([f["case_id"] for f in report["failed_cases"]], ["R#0"])
            self.assertTrue(oj.exists())
            oj.write_text("previous")
            with self.assertRaisesRegex(RuntimeError, "no case scored"):
                score.score_run(str(rp), str(kp), judge=score.JudgeClient(call_fn=lambda *_: (_ for _ in ()).throw(
                    score.JudgeError("HTTP 401"))), out_json=str(oj))
            self.assertEqual(oj.read_text(), "previous")


class ExtractTar(unittest.TestCase):
    def _tar(self, members):
        import io, tarfile
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tf:
            for name, link in members:
                ti = tarfile.TarInfo(name)
                if link is None:
                    data = b"x"
                    ti.size = len(data)
                    tf.addfile(ti, io.BytesIO(data))
                else:
                    ti.type, ti.linkname = tarfile.SYMTYPE, link
                    tf.addfile(ti)
        return buf.getvalue()

    def test_relative_links_inside_the_repo_are_allowed(self):
        import tempfile
        from eval import replay
        with tempfile.TemporaryDirectory() as d:
            replay._extract_tar(self._tar([("README.md", None), ("docs/README.md", "../README.md")]), d)

    def test_links_leaving_the_repo_or_written_through_are_rejected(self):
        import tempfile
        from eval import replay
        for members in ([("docs/x", "../../etc/passwd")], [("abs", "/etc/passwd")],
                        [("a/b", ".."), ("a/b/c", "../../..")]):
            with tempfile.TemporaryDirectory() as d, self.assertRaises(RuntimeError, msg=members):
                replay._extract_tar(self._tar(members), d)

    def test_frozen_repo_keeps_tracked_files_that_gitignore_matches(self):
        base = self._tar([(".gitignore", None), ("README.md", None)])
        head = self._tar([(".gitignore", None), ("README.md", None), ("build/x.py", None)])
        with tempfile.TemporaryDirectory() as d:
            Path(d, "src").mkdir()
            import io, tarfile
            def with_ignore(raw):
                out = io.BytesIO()
                with tarfile.open(fileobj=io.BytesIO(raw)) as src, tarfile.open(fileobj=out, mode="w") as dst:
                    for m in src.getmembers():
                        data = b"build/\n" if m.name == ".gitignore" else src.extractfile(m).read()
                        m.size = len(data)
                        dst.addfile(m, io.BytesIO(data))
                return out.getvalue()
            b, h = replay.build_frozen_repo_from_tars(with_ignore(base), with_ignore(head), Path(d, "r"))
            files = subprocess.run(["git", "-C", str(Path(d, "r")), "diff", "--name-only", b, h],
                                   capture_output=True, text=True).stdout.split()
        self.assertEqual(files, ["build/x.py"])
