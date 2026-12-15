"""Provider interface for running review passes across model families."""
import threading

from . import claude, codex

CODEX_PREFIXES = ("gpt-", "o1", "o3", "o4", "codex")
_WARN_LOCK = threading.Lock()
_WARNED = set()


class ModelError(claude.ClaudeError):
    pass


def reset_warnings():
    with _WARN_LOCK:
        _WARNED.clear()


def _warn_once(key, msg, log):
    with _WARN_LOCK:
        if key in _WARNED:
            return
        _WARNED.add(key)
    if log:
        log(msg)


def parse_spec(spec):
    """Split a model spec like `codex:gpt-5.4` or `opus` into `(provider, model)`."""
    spec = str(spec or "").strip()
    if ":" in spec:
        prov, model = spec.split(":", 1)
        return prov.strip().lower(), model.strip()
    low = spec.lower()
    if any(low.startswith(p) for p in CODEX_PREFIXES):
        return "codex", spec
    return "claude", spec


def _claude_available():
    return True


PROVIDERS = {
    "claude": {"available": _claude_available, "run": lambda *a, **kw: claude.run(*a, **kw)},
    "codex": {"available": codex.available, "run": lambda *a, **kw: codex.run(*a, **kw)},
}


def resolve(spec, fallback_model="opus", log=None):
    """Return `(provider, model)`, falling back to claude if the requested provider is unavailable."""
    provider, model = parse_spec(spec)
    entry = PROVIDERS.get(provider)
    if entry is None:
        _warn_once(f"unknown:{provider}", f"models: unknown provider '{provider}', falling back to claude:{fallback_model}", log)
        return "claude", fallback_model
    if not entry["available"]():
        _warn_once(f"unavail:{provider}", f"models: provider '{provider}' unavailable (missing CLI or API key), falling back to claude:{fallback_model}", log)
        return "claude", fallback_model
    return provider, model or fallback_model


def run(prompt, cwd, tools, schema, model="opus", max_turns=40, timeout=1500, effort=None,
        fallback_model="opus", log=None, extra_env=None):
    """Run one structured pass through the resolved model provider."""
    provider, resolved = resolve(model, fallback_model=fallback_model, log=log)
    kwargs = {"model": resolved, "max_turns": max_turns, "timeout": timeout, "effort": effort}
    if extra_env is not None:
        kwargs["extra_env"] = extra_env
    try:
        data, meta = PROVIDERS[provider]["run"](prompt, cwd, tools, schema, **kwargs)
    except (claude.ClaudeError, codex.CodexError) as e:
        raise ModelError(str(e), getattr(e, "meta", None)) from e
    meta = dict(meta)
    meta.setdefault("provider", provider)
    meta.setdefault("model", resolved)
    return data, meta
