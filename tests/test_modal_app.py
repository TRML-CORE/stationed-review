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
    def test_grants_the_sr_group_access_to_the_unix_socket(self):
        from unittest import mock
        with mock.patch.object(modal_app.subprocess, "run") as run, mock.patch.object(modal_app.os, "chmod") as chmod:
            modal_app.share_modal_socket({"MODAL_SERVER_URL": "unix:/run/modal.sock"})
            run.assert_called_once_with(["chgrp", "sr", "/run/modal.sock"], check=False)
            chmod.assert_called_once_with("/run/modal.sock", 0o770)
            modal_app.share_modal_socket({"MODAL_SERVER_URL": "https://api.modal.com"})
            run.assert_called_once()
