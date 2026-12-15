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
    "finder_models": ["opus"],
    "planner_model": "haiku",
    "verify_model": "",
    "max_parallel": 4,
    "blind_spot": True,
    "chunk_max_lines": 1500,
    "small_pr_lines": 30,
    "budget": {"max_turns": None, "verify_max_turns": None, "timeout_s": 1500, "max_cost_usd": 6.0},
    "verify": {"enabled": True, "setup": [], "test": ""},
}
TURNS = {"quick": (25, 30), "standard": (50, 60), "deep": (90, 90)}
THINKING = {"quick": "medium", "standard": "high", "deep": "max"}
LENSES = {"quick": ["correctness"], "standard": ["correctness", "integration"],
          "deep": ["correctness", "integration", "security"]}
PERSPECTIVES = ["correctness", "integration", "security", "data", "concurrency", "api-contract"]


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
    if cfg["check_policy"] not in ("completed", "no_open_severe"):
        cfg["check_policy"] = "completed"
    return cfg
