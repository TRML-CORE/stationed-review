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
    "verify": {"enabled": True, "setup": [], "test": "", "votes": None, "proof": "off"},
}
TURNS = {"quick": (25, 30), "standard": (50, 60), "deep": (90, 90)}
THINKING = {"quick": "medium", "standard": "high", "deep": "max"}
LENSES = {"quick": ["correctness"], "standard": ["correctness", "integration"],
          "deep": ["correctness", "integration", "security"]}
VOTES = {"quick": 1, "standard": 2, "deep": 3}


def merge(base, extra):
    out = copy.deepcopy(base)
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = merge(out[k], v)
        elif k in out:
            out[k] = v
    return out


def load(text):
    data = {}
    if text:
        import yaml
        data = yaml.safe_load(text) or {}
    cfg = merge(DEFAULTS, data if isinstance(data, dict) else {})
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
    raw_votes = cfg["verify"].get("votes")
    if isinstance(raw_votes, bool) or not isinstance(raw_votes, int) or raw_votes < 1:
        cfg["verify"]["votes"] = VOTES[cfg["effort"]]
    if cfg["verify"].get("proof") not in ("off", "auto"):
        cfg["verify"]["proof"] = "off"
    return cfg
