import unittest

try:
    import modal_app
except ImportError:  # modal not installed
    modal_app = None


@unittest.skipIf(modal_app is None, "modal not installed")
class PickClaudeToken(unittest.TestCase):
    def test_picks_one_and_hides_the_rest(self):
        env = {"CLAUDE_OAUTH_TOKEN_1": "a", "CLAUDE_OAUTH_TOKEN_2": "b", "CLAUDE_OAUTH_TOKEN_3": "", "PATH": "/bin"}
        out = modal_app.pick_claude_token(env, shuffle=lambda pool: pool[::-1], blocked=lambda t: False)
        self.assertEqual(out, {"CLAUDE_CODE_OAUTH_TOKEN": "b", "PATH": "/bin", "CLAUDE_OAUTH_TOKEN_3": ""})

    def test_skips_tokens_whose_org_blocks_claude_code(self):
        env = {"CLAUDE_OAUTH_TOKEN_1": "a", "CLAUDE_OAUTH_TOKEN_2": "b"}
        out = modal_app.pick_claude_token(env, shuffle=lambda pool: pool[::-1], blocked=lambda t: t == "b")
        self.assertEqual(out, {"CLAUDE_CODE_OAUTH_TOKEN": "a"})

    def test_rate_limited_token_counts_as_unusable(self):
        import io
        import urllib.error
        from unittest import mock
        err = urllib.error.HTTPError("u", 429, "Too Many Requests", {}, io.BytesIO(b'{"error":{"type":"rate_limit_error"}}'))
        with mock.patch("urllib.request.urlopen", side_effect=err):
            self.assertTrue(modal_app.org_blocks("t"))

    def test_keeps_single_token_without_pool(self):
        env = {"CLAUDE_CODE_OAUTH_TOKEN": "x"}
        self.assertEqual(modal_app.pick_claude_token(env, blocked=lambda t: 1 / 0), {"CLAUDE_CODE_OAUTH_TOKEN": "x"})


@unittest.skipIf(modal_app is None, "modal not installed")
class ShareModalSocket(unittest.TestCase):
    def test_broker_replaces_modal_access_for_the_sr_user(self):
        import os
        from unittest import mock
        env = {"MODAL_SERVER_URL": "unix:/run/modal.sock", "MODAL_TASK_ID": "t", "PATH": "/bin"}
        with mock.patch("pwd.getpwnam", return_value=mock.Mock(pw_uid=os.getuid(), pw_gid=os.getgid())), \
                mock.patch("sr.sandbox.Broker.start", lambda self: self):
            broker = modal_app.start_broker(env)
        self.assertEqual(env, {"PATH": "/bin", "SR_SANDBOX_SOCK": broker.path})


@unittest.skipIf(modal_app is None, "modal not installed")
class RecordReview(unittest.TestCase):
    def test_root_records_the_job_file_with_its_own_store(self):
        import json, os, tempfile
        from unittest import mock
        from sr import store
        job = {"repo": "o/r", "number": 3, "run_id": "aaaaaaaaaaaa"}
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "r.json")
            json.dump({"status": "posted", "rec": {"run_id": "x", "store": True}}, open(path, "w"))
            with mock.patch.object(store, "record_job") as rj:
                modal_app.record_review(job, path, environ={"SR_STORE_URL": "https://s", "SR_STORE_KEY": "k"})
                modal_app.record_review(job, os.path.join(d, "missing.json"), environ={})
        # The record's own run_id is ignored: root's run_id is the upsert key.
        self.assertEqual(rj.call_args_list[0].args[2:], ("posted", {"run_id": "aaaaaaaaaaaa", "store": True}))
        self.assertEqual(rj.call_args_list[1].args[2], "failed")
        self.assertIsNone(rj.call_args_list[1].args[0])

    def test_record_file_must_be_a_regular_file(self):
        import os, tempfile
        from unittest import mock
        from sr import store
        with tempfile.TemporaryDirectory() as d:
            target = os.path.join(d, "t.json")
            open(target, "w").write('{"status": "posted", "rec": {"run_id": "x"}}')
            link, fifo = os.path.join(d, "link.json"), os.path.join(d, "fifo")
            os.symlink(target, link)
            os.mkfifo(fifo)
            with mock.patch.object(store, "record_job") as rj:
                modal_app.record_review({}, link, environ={})
                modal_app.record_review({}, fifo, environ={})
        self.assertEqual([c.args[2] for c in rj.call_args_list], ["failed", "failed"])

    def test_redacts_new_supabase_secret_keys(self):
        from sr.redact import redact
        self.assertNotIn("sb_secret_", redact("key sb_secret_" + "a" * 30))


@unittest.skipIf(modal_app is None, "modal not installed")
class ModuleNames(unittest.TestCase):
    def test_every_global_name_a_function_uses_exists(self):
        import ast, builtins, inspect
        tree = ast.parse(inspect.getsource(modal_app))
        missing = set()
        for fn in [n for n in tree.body if isinstance(n, ast.FunctionDef)]:
            local = {a.arg for a in ast.walk(fn.args) if isinstance(a, ast.arg)}
            local |= {n.id for n in ast.walk(fn) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
            local |= {a.asname or a.name.split(".")[0] for n in ast.walk(fn)
                      if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names}
            local |= {n.name for n in ast.walk(fn) if isinstance(n, ast.ExceptHandler) and n.name}
            for n in ast.walk(fn):
                if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) and n.id not in local \
                        and not hasattr(modal_app, n.id) and not hasattr(builtins, n.id):
                    missing.add(f"{fn.name}: {n.id}")
        self.assertEqual(missing, set())
