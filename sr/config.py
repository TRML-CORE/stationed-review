"""`.stationed/review.yml`, read from the base branch."""
import copy

DEFAULTS = {
    "skip_devin_duplicates": True,  # wait for Devin Review and post only what it didn't
    "mode": "on",                # on: inline threads; shadow: summary + check annotations only; off
    "check_policy": "completed",  # completed | no_open_severe
    "effort": "standard",        # quick | standard | deep
    "min_confidence": 0.6,
    "max_findings": 15,
    "max_nits": 3,
    "max_inline": 10,
    "paths_ignore": ["**/*.lock", "docs/changes/**", "**/package-lock.json"],
    "sensitive_paths": [".github/**", "**/migrations/**", "infra/**", "**/auth/**", "**/session/**",
                        "**/*auth*", "**/*session*"],
    "context_files": [],
    "context_max_files": 5,
    "context_max_chars": 20000,
    "incidents_days": 90,
    "incidents_max": 10,
    "linear_enabled": True,
    "model": "opus",
    "finder_models": ["opus"],
    "planner_model": "haiku",
    "verify_model": "",
    "learned_rules": True,        # load active learned rules from the store into finder/verifier prompts
    "max_learned_rules": 20,
    "max_parallel": 4,
    "blind_spot": True,
    "chunk_max_lines": 1500,
    "small_pr_lines": 30,
    "budget": {"max_turns": None, "verify_max_turns": None, "timeout_s": 1500, "max_cost_usd": 6.0},
    "verify": {"enabled": True, "setup": [], "test": "", "votes": None, "proof": "off"},
    "store": True,                # record reviews/findings when SR_STORE_URL + SR_STORE_KEY are set
    "eval": {"judge_openai_model": "gpt-4.1", "judge_claude_model": "sonnet"},
}
# Thresholds for the cross-repo detectors (sr/detectors.py -> stationed_review.run_detectors).
DETECTORS = {"large_diff": 200, "cost_factor": 2, "baseline_days": 14, "min_baseline": 5, "traced_max": 0.5,
             "traced_window": 20, "traced_min": 5, "dup_max": 0.5, "dup_window": 20, "dup_min": 5}
LEARN = {"min_signals": 3, "min_prs": 2, "min_authors": 2, "disable_negatives": 2, "disable_window_days": 14,
         "batch_size": 40, "lookback_days": 30, "max_rules": 20, "model": "haiku"}
TURNS = {"quick": (25, 30), "standard": (50, 60), "deep": (90, 90)}
THINKING = {"quick": "medium", "standard": "high", "deep": "max"}
LENSES = {"quick": ["correctness"], "standard": ["correctness", "integration"],
          "deep": ["correctness", "integration", "security"]}
VOTES = {"quick": 1, "standard": 2, "deep": 3}
PERSPECTIVES = ["correctness", "integration", "security", "data", "concurrency", "api-contract"]


def set_effort_votes(cfg):
    """Votes follow effort unless review.yml set them; call again after changing effort."""
    cfg["verify"]["votes"] = VOTES[cfg["effort"]]
    cfg["verify"]["votes_from_effort"] = True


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
        cfg["mode"] = DEFAULTS["mode"]
    if cfg["effort"] not in LENSES:
        cfg["effort"] = "standard"
    find_t, verify_t = TURNS[cfg["effort"]]
    cfg["budget"]["max_turns"] = cfg["budget"]["max_turns"] or find_t
    cfg["budget"]["verify_max_turns"] = cfg["budget"]["verify_max_turns"] or verify_t
    cfg["store"] = cfg["store"] is not False
    cfg["learned_rules"] = cfg["learned_rules"] is not False
    v = cfg["max_learned_rules"]
    if isinstance(v, str) and v.strip().isdigit():
        v = int(v)
    cfg["max_learned_rules"] = min(LEARN["max_rules"], v) if isinstance(v, int) and not isinstance(v, bool) and v >= 0 \
        else LEARN["max_rules"]
    raw_cost = cfg["budget"].get("max_cost_usd")
    if raw_cost is not None and (isinstance(raw_cost, bool) or not isinstance(raw_cost, (int, float)) or raw_cost <= 0):
        cfg["budget"]["max_cost_usd"] = DEFAULTS["budget"]["max_cost_usd"]
    raw = data if isinstance(data, dict) else {}
    if "model" in raw and "finder_models" not in raw:
        cfg["finder_models"] = [cfg["model"]]
    elif isinstance(cfg["finder_models"], str):
        cfg["finder_models"] = [cfg["finder_models"]] if cfg["finder_models"] else [cfg["model"]]
    elif not isinstance(cfg["finder_models"], list) or not [m for m in cfg["finder_models"] if isinstance(m, str) and m]:
        cfg["finder_models"] = [cfg["model"]]
    else:
        cfg["finder_models"] = [m for m in cfg["finder_models"] if isinstance(m, str) and m]
    if isinstance(cfg["max_parallel"], bool) or not isinstance(cfg["max_parallel"], int) or cfg["max_parallel"] < 1:
        cfg["max_parallel"] = DEFAULTS["max_parallel"]
    if isinstance(cfg["chunk_max_lines"], bool) or not isinstance(cfg["chunk_max_lines"], int) or cfg["chunk_max_lines"] < 1:
        cfg["chunk_max_lines"] = DEFAULTS["chunk_max_lines"]
    if isinstance(cfg["small_pr_lines"], bool) or not isinstance(cfg["small_pr_lines"], int) or cfg["small_pr_lines"] < 0:
        cfg["small_pr_lines"] = DEFAULTS["small_pr_lines"]
    cfg["blind_spot"] = bool(cfg["blind_spot"])
    from .models import parse_spec
    prov, name = parse_spec(cfg["model"])
    # cfg["model"] is the bare Claude fallback name, never a Codex spec or a "claude:" prefixed one
    cfg["model"] = name if prov == "claude" and name else DEFAULTS["model"]
    for k in ("max_nits", "max_inline"):
        v = cfg[k]
        if isinstance(v, str) and v.strip().isdigit():  # YAML may quote numbers: max_inline: "0"
            v = int(v)
        cfg[k] = v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else DEFAULTS[k]
    for k in ("context_max_files", "context_max_chars", "incidents_days", "incidents_max"):
        v = cfg[k]
        if isinstance(v, str) and v.strip().isdigit():
            v = int(v)
        cfg[k] = v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else DEFAULTS[k]
    for k in ("paths_ignore", "sensitive_paths", "context_files"):
        v = [cfg[k]] if isinstance(cfg[k], str) else cfg[k]
        cfg[k] = [p for p in v if isinstance(p, str)] if isinstance(v, list) else list(DEFAULTS[k])
    if cfg["check_policy"] not in ("completed", "no_open_severe"):
        cfg["check_policy"] = "completed"
    if not isinstance(cfg["verify"], dict):  # `verify:` with every child commented out, or `verify: false`
        cfg["verify"] = dict(copy.deepcopy(DEFAULTS["verify"]), enabled=cfg["verify"] is not False)
    raw_votes = cfg["verify"].get("votes")
    if isinstance(raw_votes, bool) or not isinstance(raw_votes, int) or raw_votes < 1:
        set_effort_votes(cfg)
    if cfg["verify"].get("proof") not in ("off", "auto"):
        cfg["verify"]["proof"] = "off"
    return cfg
