"""`.stationed/review.yml`, read from the base branch."""
import copy

DEFAULTS = {
    "skip_devin_duplicates": True,  # wait for Devin Review and post only what it didn't
    "mode": "shadow",            # on: inline threads; shadow: summary + check annotations only; off
    "check_policy": "completed",  # completed | no_open_severe
    "effort": "standard",        # quick | standard | deep
    "min_confidence": 0.6,
    "max_findings": 15,
    "paths_ignore": ["**/*.lock", "docs/changes/**", "**/package-lock.json"],
    "model": "opus",
    "verify_model": "",
    "budget": {"max_turns": None, "verify_max_turns": None, "timeout_s": 1500},
    "verify": {"enabled": True, "setup": [], "test": ""},
}
TURNS = {"quick": (25, 30), "standard": (50, 60), "deep": (90, 90)}
THINKING = {"quick": "medium", "standard": "high", "deep": "max"}
LENSES = {"quick": ["correctness"], "standard": ["correctness", "integration"],
          "deep": ["correctness", "integration", "security"]}


def merge(base, extra):
    out = copy.deepcopy(base)
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = merge(out[k], v)
        elif k in out and isinstance(out[k], list) and isinstance(v, str):
            out[k] = [v]
        elif k in out and not (isinstance(out[k], (dict, list)) and not isinstance(v, type(out[k]))):
            out[k] = v
    return out


def load(text):
    data = {}
    if text:
        import yaml
        data = yaml.safe_load(text) or {}
    data = data if isinstance(data, dict) else {}
    if isinstance(data.get("verify"), bool):
        data["verify"] = {"enabled": data["verify"]}
    cfg = merge(DEFAULTS, data)
    if isinstance(cfg["mode"], bool):
        cfg["mode"] = "on" if cfg["mode"] else "off"
    if cfg["mode"] not in ("on", "shadow", "off"):
        cfg["mode"] = "shadow"
    if cfg["effort"] not in LENSES:
        cfg["effort"] = "standard"
    find_t, verify_t = TURNS[cfg["effort"]]
    cfg["budget"]["max_turns"] = cfg["budget"]["max_turns"] or find_t
    cfg["budget"]["verify_max_turns"] = cfg["budget"]["verify_max_turns"] or verify_t
    if cfg["check_policy"] not in ("completed", "no_open_severe"):
        cfg["check_policy"] = "completed"
    return cfg
