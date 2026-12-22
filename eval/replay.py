"""Isolated replay of corpus cases in a frozen two-commit git-archive checkout."""
import io
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from sr import config, engine, gitctx, models, run as sr_run
from .build import read_jsonl, write_jsonl
from .config import load_config, resolve_token

SAFE_CASE_FIELDS = ("id", "kind", "repo", "pr_number", "title", "body", "base_ref", "base_sha", "head_sha")


def _safe_case(case):
    """Strip anything outside corpus fields so an answer key can never leak into a bundle."""
    return {k: case.get(k) for k in SAFE_CASE_FIELDS if k in case}


def _git(repo, *args, check=True):
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if check and r.returncode:
        raise RuntimeError(f"git {' '.join(args[:2])} failed: {r.stderr.strip()[:300]}")
    return r.stdout


def _git_archive(repo_dir, sha):
    r = subprocess.run(["git", "-C", str(repo_dir), "archive", "--format=tar", sha], capture_output=True)
    if r.returncode:
        raise RuntimeError(f"git archive {sha[:8]} failed: {r.stderr.decode(errors='replace')[:300]}")
    return r.stdout


def _resolve_base_commit(source_repo, base_sha, head_sha):
    r = subprocess.run(
        ["git", "-C", str(source_repo), "merge-base", base_sha, head_sha],
        capture_output=True, text=True,
    )
    mb = r.stdout.strip()
    if r.returncode == 0 and mb and mb != head_sha:
        return mb
    if r.returncode == 0 and mb == head_sha:
        return _pre_merge_base(source_repo, base_sha, head_sha)
    return base_sha


def _pre_merge_base(source_repo, base_sha, head_sha):
    """The recorded base already contains the PR: diff from the merge commit's first parent instead."""
    path = _git(source_repo, "rev-list", "--first-parent", "--ancestry-path", f"{head_sha}..{base_sha}").split()
    if path:
        before = _git(source_repo, "rev-parse", f"{path[-1]}^1").strip()
        mb = _git(source_repo, "merge-base", before, head_sha).strip()
        if mb and mb != head_sha:
            return mb
    raise RuntimeError(f"base {base_sha[:8]} already contains head {head_sha[:8]} and no merge commit separates them")


def _extract_tar(tar_bytes, dest):
    root = Path(dest).resolve()

    def inside(p):
        p = Path(os.path.normpath(p))
        return p == root or root in p.parents

    links = set()
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:*") as tf:
        for m in tf.getmembers():
            name = os.path.normpath(m.name)
            target = root / name
            # Links may point anywhere inside the checkout (docs/README.md -> ../README.md), but nothing may be
            # written through a link, since a link's real target is only known once it exists.
            through_link = any(str(parent) in links for parent in Path(name).parents)
            link_target = (target.parent / m.linkname) if m.issym() else (root / m.linkname)
            if not inside(target) or m.isdev() or through_link or (
                (m.issym() or m.islnk()) and (Path(m.linkname).is_absolute() or not inside(link_target))
            ):
                raise RuntimeError(f"unsafe archive member: {m.name[:200]}")
            if m.issym():
                links.add(name)
        tf.extractall(dest)


def _clear_worktree(dest):
    for item in Path(dest).iterdir():
        if item.name == ".git":
            continue
        if item.is_symlink() or item.is_file():
            item.unlink()
        else:
            shutil.rmtree(item)


def build_frozen_repo_from_tars(base_tar, head_tar, dest_dir):
    """Create a fresh git repo with ONLY two commits (base and head), no remote, no later history."""
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    _git(dest, "init", "-q", "-b", "base")
    _git(dest, "config", "user.email", "eval@stationed.local")
    _git(dest, "config", "user.name", "Stationed Eval")

    _extract_tar(base_tar, dest)
    # -f: the archive holds only tracked files, including ones a .gitignore pattern matches.
    _git(dest, "add", "-A", "-f")
    _git(dest, "commit", "-q", "--allow-empty", "-m", "base")
    base_commit = _git(dest, "rev-parse", "HEAD").strip()
    _git(dest, "update-ref", "refs/remotes/origin/base", base_commit)

    _clear_worktree(dest)
    _extract_tar(head_tar, dest)
    # Rehash every file: tar restores commit mtimes, so a same-size edit with the base's mtime looks unchanged.
    _git(dest, "read-tree", "--empty")
    _git(dest, "add", "-A", "-f")
    _git(dest, "commit", "-q", "--allow-empty", "-m", "head")
    head_commit = _git(dest, "rev-parse", "HEAD").strip()
    return base_commit, head_commit


def create_frozen_repo(source_repo, base_sha, head_sha, dest_dir):
    """Archive base (merge-base) and head from source_repo into a fresh two-commit repo."""
    resolved_base = _resolve_base_commit(source_repo, base_sha, head_sha)
    base_tar = _git_archive(source_repo, resolved_base)
    head_tar = _git_archive(source_repo, head_sha)
    return build_frozen_repo_from_tars(base_tar, head_tar, dest_dir)


def pack_bundle(source_repo, case):
    """Pack a case's two git-archive tarballs + sanitized case metadata into a .tar.gz bundle."""
    resolved_base = _resolve_base_commit(source_repo, case["base_sha"], case["head_sha"])
    base_tar = _git_archive(source_repo, resolved_base)
    head_tar = _git_archive(source_repo, case["head_sha"])
    meta = json.dumps(_safe_case(case), sort_keys=True).encode()

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in (("base.tar", base_tar), ("head.tar", head_tar), ("case.json", meta)):
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def unpack_bundle(bundle_bytes, dest_dir):
    """Unpack a replay bundle into a frozen two-commit repo. Returns (case, base_commit, head_commit)."""
    with tarfile.open(fileobj=io.BytesIO(bundle_bytes), mode="r:gz") as tf:
        base_tar = tf.extractfile("base.tar").read()
        head_tar = tf.extractfile("head.tar").read()
        case = json.loads(tf.extractfile("case.json").read())
    base_commit, head_commit = build_frozen_repo_from_tars(base_tar, head_tar, dest_dir)
    return case, base_commit, head_commit


def _apply_overrides(cfg, overrides):
    fallback = cfg["model"]
    cfg = config.merge(cfg, overrides or {})
    if overrides and overrides.get("effort"):
        find_t, verify_t = config.TURNS[cfg["effort"]]
        if not (overrides.get("budget") or {}).get("max_turns"):
            cfg["budget"]["max_turns"] = find_t
        if not (overrides.get("budget") or {}).get("verify_max_turns"):
            cfg["budget"]["verify_max_turns"] = verify_t
        if not (overrides.get("verify") or {}).get("votes"):
            cfg["verify"]["votes"] = config.VOTES[cfg["effort"]]
    if overrides and overrides.get("model") and not overrides.get("finder_models"):
        cfg["finder_models"] = [cfg["model"]]
    if models.parse_spec(cfg["model"])[0] != "claude":  # cfg["model"] is the Claude fallback, never a Codex spec
        cfg["model"] = fallback if models.parse_spec(fallback)[0] == "claude" else config.DEFAULTS["model"]
    return cfg


def verifier_summary(findings):
    counts = {"ran": 0, "traced": 0, "unverified": 0}
    for f in findings:
        v = f.get("verified")
        kind = (v.get("kind") or v.get("method")) if isinstance(v, dict) else None
        if kind in ("ran", "test_failed", "counterexample_replayed"):
            counts["ran"] += 1
        elif kind == "proved":
            counts["proved"] = counts.get("proved", 0) + 1
        elif kind == "traced":
            counts["traced"] += 1
        else:
            counts["unverified"] += 1
    return counts


def review_frozen_repo(repo_dir, case, head_commit, cfg_overrides=None, review_fn=None, log=print):
    """Run sr.engine.review on a frozen checkout and return the structured replay record."""
    started = time.time()
    cfg = config.load(gitctx.show(repo_dir, "refs/remotes/origin/base", ".stationed/review.yml"))
    cfg = _apply_overrides(cfg, cfg_overrides)
    ctx = sr_run.build_context(
        str(repo_dir), "base", head_commit,
        {"title": case.get("title") or "", "body": case.get("body") or ""}, {}, cfg,
    )
    fn = review_fn or engine.review
    try:
        result = fn(ctx, cfg, str(repo_dir), log=log)
        findings = result.get("new") or []
        metas = result.get("metas") or []
        return {
            "case_id": case["id"],
            "repo": case["repo"],
            "pr_number": case.get("pr_number"),
            "base_sha": case["base_sha"],
            "head_sha": case["head_sha"],
            "findings": findings,
            "refuted": result.get("refuted") or [],
            "dropped_count": len(result.get("dropped") or []),
            "duration_s": round(time.time() - started, 3),
            "cost_usd": round(sum(m.get("cost_usd") or 0 for m in metas), 6),
            "verifier_methods": verifier_summary(findings),
            "metas": metas,
            "error": None,
        }
    except Exception as e:  # noqa: BLE001 - isolate single-case failures
        return {
            "case_id": case["id"],
            "repo": case["repo"],
            "pr_number": case.get("pr_number"),
            "base_sha": case["base_sha"],
            "head_sha": case["head_sha"],
            "findings": [],
            "refuted": [],
            "dropped_count": 0,
            "duration_s": round(time.time() - started, 3),
            "cost_usd": 0.0,
            "verifier_methods": {"ran": 0, "traced": 0, "unverified": 0},
            "metas": [],
            "error": str(e)[:500],
        }


def replay_bundle(bundle_bytes, cfg_overrides=None, review_fn=None, log=print):
    """Unpack a bundle into a temp frozen repo and review it (used by modal_app.py:replay)."""
    with tempfile.TemporaryDirectory(prefix="sr-eval-") as tmp:
        repo_dir = Path(tmp) / "repo"
        case, _, head_commit = unpack_bundle(bundle_bytes, repo_dir)
        return review_frozen_repo(repo_dir, case, head_commit, cfg_overrides=cfg_overrides,
                                  review_fn=review_fn, log=log)


class LocalRunner:
    """Runs each case locally in a frozen two-commit checkout via sr.engine.review."""

    def __init__(self, review_fn=None, log=print):
        self.review_fn = review_fn
        self.log = log

    def run(self, source_repo, case, cfg_overrides=None):
        with tempfile.TemporaryDirectory(prefix="sr-eval-") as tmp:
            repo_dir = Path(tmp) / "repo"
            _, head_commit = create_frozen_repo(source_repo, case["base_sha"], case["head_sha"], repo_dir)
            return review_frozen_repo(
                repo_dir, case, head_commit,
                cfg_overrides=cfg_overrides, review_fn=self.review_fn, log=self.log,
            )


class ModalRunner:
    """Packs a frozen bundle and dispatches to modal_app.py:replay (needs no GitHub token on Modal)."""

    def __init__(self, remote_fn=None, app_name="stationed-review", fn_name="replay"):
        self.remote_fn = remote_fn
        self.app_name = app_name
        self.fn_name = fn_name

    def _get_remote(self):
        if self.remote_fn is not None:
            return self.remote_fn
        import modal
        fn = modal.Function.from_name(self.app_name, self.fn_name)
        return fn.remote

    def run(self, source_repo, case, cfg_overrides=None):
        bundle = pack_bundle(source_repo, case)
        return self._get_remote()(bundle, cfg_overrides or {})


def _git_env(token=None):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    if token:
        import base64
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env.update(
            GIT_CONFIG_COUNT="1",
            GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
            GIT_CONFIG_VALUE_0="AUTHORIZATION: basic " + basic,
        )
    return env


def ensure_repo_checkout(repo, cache_dir, token=None):
    """Ensure a local bare clone of `repo` exists under cache_dir."""
    slug = repo.replace("/", "__") + ".git"
    dest = Path(cache_dir) / slug
    if not dest.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        url = f"https://github.com/{repo}.git"
        r = subprocess.run(["git", "clone", "--bare", "-q", url, str(dest)], env=_git_env(token),
                           capture_output=True, text=True)
        if r.returncode:
            raise RuntimeError(f"git clone {repo} failed: {r.stderr.strip()[:300]}")
    return str(dest)


def ensure_case_commits(repo_dir, case, token=None):
    """Fetch base/head commits a cached clone lacks (newer pushes, deleted squash-merged PR heads)."""
    env = _git_env(token)
    for sha in (case.get("base_sha"), case.get("head_sha")):
        if not sha or not subprocess.run(["git", "-C", repo_dir, "cat-file", "-e", f"{sha}^{{commit}}"],
                                         capture_output=True).returncode:
            continue
        refs = [sha]
        if case.get("pr_number"):
            refs.append(f"+refs/pull/{case['pr_number']}/head:refs/pull/{case['pr_number']}/head")
        for ref in refs:
            subprocess.run(["git", "-C", repo_dir, "fetch", "-q", "origin", ref], env=env, capture_output=True)
            if not subprocess.run(["git", "-C", repo_dir, "cat-file", "-e", f"{sha}^{{commit}}"],
                                  capture_output=True).returncode:
                break


def replay_corpus(
    corpus_path,
    out_path,
    runner=None,
    repo_dirs=None,
    cache_dir=".eval_cache/repos",
    cfg_overrides=None,
    limit=None,
    case_ids=None,
    log=print,
    jobs=1,
    config_path=None,
):
    """Replay all (or selected) cases from corpus.jsonl and write results JSONL."""
    cases = read_jsonl(corpus_path)
    if case_ids:
        wanted = set(case_ids)
        cases = [c for c in cases if c["id"] in wanted]
    if limit is not None:
        cases = cases[:limit]
    runner = runner or LocalRunner(log=log)
    repo_dirs = dict(repo_dirs or {})
    cached = set()
    entries = {e["repo"]: e for e in load_config(config_path).get("repos") or []}
    for c in cases:
        if c["repo"] not in repo_dirs:
            token = resolve_token(entries.get(c["repo"]))
            repo_dirs[c["repo"]] = ensure_repo_checkout(c["repo"], cache_dir, token=token)
            cached.add(c["repo"])
        if c["repo"] in cached:
            ensure_case_commits(repo_dirs[c["repo"]], c, token=resolve_token(entries.get(c["repo"])))

    def one(c):
        log(f"replaying {c['id']} ...")
        try:
            return runner.run(repo_dirs[c["repo"]], c, cfg_overrides=cfg_overrides)
        except Exception as e:  # noqa: BLE001 - one failed case must not lose the others
            log(f"{c['id']} failed: {e}")
            return {"case_id": c["id"], "status": "failed", "error": str(e)[:500]}

    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        results = list(pool.map(one, cases))
    write_jsonl(out_path, results)
    return results
