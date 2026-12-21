"""Run OpenAI Codex CLI headless in a read-only sandbox and return structured output."""
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

PASS_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "OPENAI_API_KEY", "OPENAI_BASE_URL",
            "OPENAI_ORG_ID", "CODEX_HOME")
EFFORT_MAP = {"low": "low", "medium": "medium", "high": "high", "max": "high"}
FENCE = re.compile(r"```json\s*(\{.*?\})\s*```", re.S)


class CodexError(RuntimeError):
    def __init__(self, msg="", meta=None):
        super().__init__(msg)
        self.meta = meta or {}


def child_env(environ=None):
    """Minimal environment for Codex CLI (never exposes GitHub or Anthropic tokens)."""
    environ = os.environ if environ is None else environ
    return {k: environ[k] for k in PASS_ENV if k in environ}


def available(binary="codex", environ=None):
    """True when the Codex CLI is on PATH and OPENAI_API_KEY is set."""
    environ = os.environ if environ is None else environ
    return bool(environ.get("OPENAI_API_KEY")) and bool(shutil.which(binary))


# USD per million tokens (input, cached input, output); override with SR_CODEX_PRICES='{"model": [in, cached, out]}'.
PRICES = {"default": (2.5, 0.25, 15.0)}


def _price(model, environ=None):
    environ = os.environ if environ is None else environ
    try:
        table = dict(PRICES, **json.loads(environ.get("SR_CODEX_PRICES") or "{}"))
    except (json.JSONDecodeError, TypeError):
        table = PRICES
    return tuple(table.get(model) or table["default"])


def usage_cost(usage, model, environ=None):
    """Cost of one Codex turn from its token usage; the CLI reports tokens, not dollars."""
    if not isinstance(usage, dict):
        return None
    p_in, p_cached, p_out = _price(model, environ)
    cached = usage.get("cached_input_tokens") or 0
    fresh = max(0, (usage.get("input_tokens") or 0) - cached)
    out = usage.get("output_tokens") or 0
    return (fresh * p_in + cached * p_cached + out * p_out) / 1e6


def strict_schema(node):
    """OpenAI strict mode: every object closed and every property required (optional ones become nullable)."""
    if isinstance(node, list):
        return [strict_schema(n) for n in node]
    if not isinstance(node, dict):
        return node
    node = {k: strict_schema(v) for k, v in node.items()}
    props = node.get("properties")
    if node.get("type") == "object" or isinstance(props, dict):
        props = props or {}
        required = set(node.get("required") or [])
        for k, v in props.items():
            if k not in required and isinstance(v, dict):
                t = v.get("type")
                if isinstance(t, str):
                    v["type"] = [t, "null"]
                elif isinstance(t, list) and "null" not in t:
                    v["type"] = t + ["null"]
                elif "enum" in v and None not in v["enum"]:
                    v["enum"] = v["enum"] + [None]
        node["properties"] = props
        node["required"] = list(props)
        node["additionalProperties"] = False
    return node


def drop_nulls(data):
    if isinstance(data, dict):
        return {k: drop_nulls(v) for k, v in data.items() if v is not None}
    if isinstance(data, list):
        return [drop_nulls(v) for v in data]
    return data


def _parse_jsonl(stdout, model=None):
    turns = 0
    cost_usd = None
    last_text = ""
    err_msg = None
    failed = False
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue
        etype = ev.get("type")
        if etype == "turn.completed":
            turns += 1
            cost = ev.get("cost_usd") if isinstance(ev.get("cost_usd"), (int, float)) else usage_cost(ev.get("usage"), model)
            if cost is not None:
                cost_usd = (cost_usd or 0.0) + float(cost)
        elif etype == "turn.failed":
            failed = True
            err = ev.get("error")
            err_msg = err.get("message") if isinstance(err, dict) else str(err)
        elif etype == "error":
            err_msg = str(ev.get("message") or ev.get("error") or "codex error")
        elif etype == "item.completed":
            item = ev.get("item")
            if isinstance(item, dict) and item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                last_text = item["text"]
    return turns, cost_usd, last_text, err_msg, failed


def _extract_json(text):
    if not text:
        return None
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else None
    except json.JSONDecodeError:
        m = FENCE.search(text)
        if not m:
            return None
        try:
            data = json.loads(m.group(1))
            return data if isinstance(data, dict) else None
        except json.JSONDecodeError:
            return None


def run(prompt, cwd, tools, schema, model="gpt-5.4", max_turns=40, timeout=1500, effort=None, binary="codex",
        extra_env=None):
    """Run `codex exec` in read-only sandbox mode with a JSON output schema."""
    env = child_env()
    if extra_env:
        env.update(extra_env)
    started = time.time()
    with tempfile.TemporaryDirectory(prefix="sr-codex-") as tmp:
        schema_file = Path(tmp) / "schema.json"
        out_file = Path(tmp) / "last_message.json"
        schema_file.write_text(json.dumps(strict_schema(schema)))
        cmd = [binary, "exec", "--sandbox", "read-only", "--skip-git-repo-check", "--ephemeral",
               "--model", model, "--output-schema", str(schema_file),
               "--output-last-message", str(out_file), "--json",
               # AGENTS.md in the PR checkout is untrusted; base-branch rules arrive in the prompt.
               "-c", "project_doc_max_bytes=0"]
        mapped = EFFORT_MAP.get(effort) if effort else None
        if mapped:
            cmd += ["-c", f"model_reasoning_effort={mapped}"]
        cmd.append("-")
        try:
            r = subprocess.run(cmd, input=prompt, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired as e:
            raise CodexError(f"timed out after {timeout}s",
                             {"duration_ms": int(timeout * 1000), "timed_out": True, "provider": "codex"}) from e
        except FileNotFoundError as e:
            raise CodexError(f"codex binary not found: {binary}") from e
        raw_out = out_file.read_text() if out_file.exists() else ""

    turns, cost_usd, last_text, err_msg, failed = _parse_jsonl(r.stdout, model)
    meta = {"duration_ms": int((time.time() - started) * 1000), "cost_usd": cost_usd,
            "turns": turns or None, "model": model, "provider": "codex"}
    data = drop_nulls(_extract_json(raw_out) or _extract_json(last_text))
    # Codex also emits "error" events it recovers from (stream reconnects); valid output still counts.
    if failed or (err_msg and not isinstance(data, dict)):
        raise CodexError((err_msg or "turn failed")[:400], meta)
    if not isinstance(data, dict):
        detail = (r.stderr or r.stdout).strip()[-400:]
        raise CodexError(f"exit {r.returncode}: {detail or 'no structured output'}", meta)
    return data, meta
