"""Stationed Review on Modal.

  POST /job  (X-SR-Signature: sha256=HMAC(SR_JOB_SECRET, body)) -> 202, review runs in its own container.

Deploy: `modal deploy modal_app.py`. Secret `stationed-review` holds SR_JOB_SECRET and either
CLAUDE_CODE_OAUTH_TOKEN (or CLAUDE_OAUTH_TOKEN_1..n, one picked per review) or ANTHROPIC_API_KEY (optionally ANTHROPIC_BASE_URL/ANTHROPIC_AUTH_TOKEN for Manifest).
Secret `stationed-review-store`: SR_STORE_URL + SR_STORE_KEY (Supabase, schema stationed_review) record reviews; SR_GITHUB_TOKEN lets the
hourly `outcomes` cron sync thread outcomes. Without them both steps are skipped.
"""
import hashlib
import hmac
import json
import os
import random
import stat
import subprocess

import modal

try:
    from fastapi import Request
except ImportError:  # deploying from a machine without fastapi
    Request = object

from sr.modal_images import reviewer_image

app = modal.App("stationed-review", image=reviewer_image())
secret = modal.Secret.from_name("stationed-review")
store = modal.Secret.from_name("stationed-review-store")  # SR_STORE_URL, SR_STORE_KEY


BLOCKED_MARKERS = ("oauth_not_allowed", "oauth authentication is currently not allowed", "subscription access")


def org_blocks(token: str) -> bool:
    """True when Anthropic refuses this subscription token because its org turned off Claude Code."""
    import urllib.error
    import urllib.request
    req = urllib.request.Request("https://api.anthropic.com/v1/messages", method="POST", data=json.dumps(
        {"model": "claude-haiku-4-5", "max_tokens": 1, "messages": [{"role": "user", "content": "hi"}]}).encode(),
        headers={"Authorization": "Bearer " + token, "anthropic-version": "2023-06-01",
                 "anthropic-beta": "oauth-2025-04-20", "content-type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=20).close()
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode(errors="replace").lower()
        except Exception:  # a probe problem must never stop the review from starting
            return False
        # 429: this subscription hit its usage limit (e.g. the 5-hour window), so another one should run the review.
        return e.code == 429 or (e.code == 403 and any(m in body for m in BLOCKED_MARKERS))
    except Exception:
        pass
    return False


def pick_claude_token(env: dict, shuffle=lambda p: random.sample(p, len(p)), blocked=org_blocks) -> dict:
    """Spread reviews over the subscriptions in CLAUDE_OAUTH_TOKEN_<n>, skipping ones whose org blocks Claude Code;
    the reviewer only ever sees the one picked."""
    pool = sorted(k for k in env if k.startswith("CLAUDE_OAUTH_TOKEN_") and env[k])
    order = [env[k] for k in shuffle(pool)]
    if order:
        env["CLAUDE_CODE_OAUTH_TOKEN"] = next((t for t in order if not blocked(t)), order[0])
    for k in pool:
        env.pop(k)
    return env


def start_broker(env, user="sr"):
    """Start root's sandbox broker for sr-run and drop every MODAL_* setting from the `sr` environment:
    only root may reach the Modal API, which could start a sandbox with this app's secrets."""
    import pwd
    from sr.sandbox import Broker
    pw = pwd.getpwnam(user)
    broker = Broker(pw.pw_uid, pw.pw_gid).start()
    for k in [k for k in env if k.startswith("MODAL_")]:
        env.pop(k)
    env["SR_SANDBOX_SOCK"] = broker.path
    return broker


RECORD_MAX = 8 * 1024 * 1024


def prefetch_rules(repo, environ=os.environ, log=print):
    """Active learned rules for the repo, read as root so the job itself never needs the store key."""
    from sr import learn as sr_learn, store as sr_store
    try:
        return sr_learn.load_active_rules(sr_store.from_env(log, environ), repo)
    except Exception as e:  # noqa: BLE001 - a store outage must not block the review
        log(f"learned rules: {type(e).__name__}")
        return []


def record_review(job, path, environ=os.environ, log=print):
    """Store the job's record as root, so the `sr` user running the agent never holds the store key."""
    from sr import store as sr_store
    try:
        # The `sr` user controls this path: never follow a link, block on a FIFO or read an unbounded file.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as fh:
            st = os.fstat(fh.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_size > RECORD_MAX:
                raise ValueError("record is not a regular file under the size cap")
            data = json.loads(fh.read(RECORD_MAX))
        if not isinstance(data, dict):
            raise ValueError("record is not an object")
    except (OSError, ValueError):
        data = {"status": "failed", "rec": {"error": "the review exited without a record"}}
    rec = data.get("rec") if isinstance(data.get("rec"), dict) else {}
    # run_id is the reviews upsert key: only root picks it, so a forged record can't overwrite another PR's row.
    rec["run_id"] = job.get("run_id") or os.urandom(6).hex()
    try:
        sr_store.record_job(sr_store.from_env(log, environ), job, data.get("status") or "failed", rec)
    except Exception as e:  # noqa: BLE001 - recording must never fail the review
        log(f"store: {type(e).__name__}")


@app.function(secrets=[secret, store], timeout=3600, cpu=2.0, memory=4096, single_use_containers=True, max_containers=10)
def review(job: dict):
    """Runs as root only to hand the job to the unprivileged `sr` user."""
    job = dict(job, run_id=os.urandom(6).hex())
    job = dict(job, learned_rules=prefetch_rules(job.get("repo")))
    env = dict(os.environ, HOME="/home/sr", SR_SANDBOX="modal", PYTHONPATH="/opt/stationed-review")
    env.pop("SR_JOB_SECRET", None)
    env.pop("SR_GITHUB_TOKEN", None)
    env.pop("SR_STORE_URL", None)
    env.pop("SR_STORE_KEY", None)
    record = "/tmp/record.json"
    env["SR_RECORD_FILE"] = record
    pick_claude_token(env)
    broker = start_broker(env)
    try:
        subprocess.run(["runuser", "-u", "sr", "--preserve-environment", "--", "python3", "-m", "sr", "job", "-"],
                       cwd="/opt/stationed-review", env=env, check=False, input=json.dumps(job).encode())
    finally:
        broker.close()
    record_review(job, record)


@app.function(secrets=[secret, store], schedule=modal.Period(hours=1), timeout=1800)
def outcomes():
    """Hourly: sync PR outcomes and feedback into the store, then run the detectors."""
    from sr import outcomes as sync
    sync.cron()


@app.function(secrets=[secret, store], schedule=modal.Period(days=7), timeout=1800)
def learn():
    """Weekly: distil stored feedback into learned review rules and update their lifecycle."""
    pick_claude_token(os.environ)
    from sr import learn as learner
    learner.cron()


@app.function(secrets=[secret], timeout=3600, cpu=2.0, memory=4096, single_use_containers=True, max_containers=10)
def replay(bundle: bytes, cfg_overrides: dict | None = None) -> dict:
    """Run one isolated eval replay case from an uploaded bundle (no GitHub token needed)."""
    bundle_path, cfg_path, out_path = "/tmp/replay_bundle.tar.gz", "/tmp/replay_cfg.json", "/tmp/replay_out.json"
    with open(bundle_path, "wb") as f:
        f.write(bundle)
    with open(cfg_path, "w") as f:
        json.dump(cfg_overrides or {}, f)
    for p in (bundle_path, cfg_path):
        os.chmod(p, 0o600)
        subprocess.run(["chown", "sr", p], check=True)
    env = dict(os.environ, HOME="/home/sr", SR_SANDBOX="modal", PYTHONPATH="/opt/stationed-review")
    env.pop("SR_JOB_SECRET", None)
    env.pop("SR_GITHUB_TOKEN", None)
    pick_claude_token(env)
    broker = start_broker(env)
    try:
        subprocess.run(
            ["runuser", "-u", "sr", "--preserve-environment", "--",
             "python3", "-m", "eval", "replay-bundle", bundle_path, "--cfg", cfg_path, "--out", out_path],
            cwd="/opt/stationed-review", env=env, check=True,
        )
    finally:
        broker.close()
    with open(out_path) as f:
        return json.load(f)


@app.function(secrets=[secret], min_containers=0)
@modal.fastapi_endpoint(method="POST", label="stationed-review-job")
async def job(request: Request):
    from fastapi.responses import JSONResponse
    from sr.run import validate
    body = await request.body()
    want = "sha256=" + hmac.new(os.environ["SR_JOB_SECRET"].encode(), body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(want, request.headers.get("x-sr-signature", "")):
        return JSONResponse({"error": "bad signature"}, status_code=401)
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return JSONResponse({"error": "bad json"}, status_code=400)
    bad = validate(data)
    if bad:
        return JSONResponse({"error": "invalid fields", "fields": bad}, status_code=400)
    call = review.spawn(data)
    return JSONResponse({"queued": call.object_id}, status_code=202)
