"""Seed corpus configuration and token resolution for eval."""
import copy
import json
import os
import subprocess

SEED_CONFIG = {
    "repos": [
        {
            "repo": "TRML-CORE/vcdossier-web",
            "prs": [223, 224, 226, 227, 228, 230, 231, 233, 235, 236, 237, 240, 243, 244, 245, 246, 247],
            "optional": False,
        },
        {
            "repo": "StationedAI/genius-ai",
            "prs": [],
            "token_env": "GITHUB_PAT_JADAN",
            "optional": True,
        },
    ],
    "incidents": [],
}


def load_config(path=None):
    """Load corpus config from JSON or YAML; defaults to SEED_CONFIG."""
    if not path:
        return copy.deepcopy(SEED_CONFIG)
    with open(path) as f:
        text = f.read()
    try:
        import yaml
        data = yaml.safe_load(text)
    except ImportError:
        data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError(f"invalid corpus config in {path}")
    return data


def resolve_token(entry=None, environ=None, gh_fallback=True):
    """Resolve a GitHub token for a repo entry without ever logging it."""
    env = os.environ if environ is None else environ
    token_env = (entry or {}).get("token_env")
    if token_env and env.get(token_env):
        return env[token_env]
    for key in ("GITHUB_TOKEN", "GH_TOKEN"):
        if env.get(key):
            return env[key]
    if gh_fallback:
        try:
            r = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True)
        except OSError:  # no gh: public repos still clone without a token
            return None
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    return None
