"""`sr-run` backend for Modal: run .sr/run.sh in a per-review Modal Sandbox with no secrets.

On Modal the review runs as the unprivileged `sr` user, which must never reach the Modal API (it could start
a sandbox with the app's secrets). Root runs a `Broker` on a Unix socket instead; `sr-run` sends it the
scratch tree path and gets the run's output back.
"""
import hashlib
import io
import json
import os
import socket
import stat
import sys
import tarfile
import threading
from pathlib import Path

SKIP = {".git", "node_modules", ".venv", "__pycache__"}
SOCK = "/run/sr-sandbox.sock"


def _read(path, uid=None):
    """(bytes, stat) of a regular file owned by `uid` when given, else None. Checks the opened file itself,
    so swapping in a symlink (or a root-only file) after a check can't make root read it."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or (uid is not None and st.st_uid != uid):
        os.close(fd)
        return None
    with os.fdopen(fd, "rb") as fh:
        return fh.read(), st


def _add(tar, path, arcname, uid=None):
    if os.path.islink(path):
        info = tarfile.TarInfo(arcname)
        info.type, info.linkname = tarfile.SYMTYPE, os.readlink(path)
        tar.addfile(info)
        return
    got = _read(path, uid)
    if got is None:
        return
    data, st = got
    info = tarfile.TarInfo(arcname)
    info.size, info.mode, info.mtime = len(data), stat.S_IMODE(st.st_mode), st.st_mtime
    tar.addfile(info, io.BytesIO(data))


def manifest(tree, uid=None):
    """{path: digest} for every file and symlink in the scratch tree."""
    out = {}
    for path in Path(tree).rglob("*"):
        rel = path.relative_to(tree)
        if SKIP & set(rel.parts) or rel.parts[0] == ".sr":
            continue
        if path.is_symlink():
            out[str(rel)] = "link:" + os.readlink(path)
        elif (got := _read(path, uid)) is not None:
            out[str(rel)] = hashlib.sha256(got[0]).hexdigest()
    return out


def tar_tree(tree, base=None, uid=None):
    """Tar .sr plus every file that differs from `base` (all files if None), listing deletions in .sr/.deleted."""
    tree, now = Path(tree), manifest(tree, uid)
    changed = [p for p, h in now.items() if base is None or base.get(p) != h]
    deleted = sorted(set(base or ()) - set(now))
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for rel in changed:
            _add(tar, tree / rel, rel, uid)
        for path in (tree / ".sr").rglob("*"):
            if path.name != ".deleted" and not path.is_symlink():
                _add(tar, path, str(path.relative_to(tree)), uid)
        data = "\0".join(deleted).encode()
        info = tarfile.TarInfo(".sr/.deleted")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


# The first run unpacks the whole checkout; /base then holds the tree as the setup run (SR_SETUP=1)
# left it, or as uploaded when there is no setup. Every later run starts from a fresh copy of /base,
# so files a repro wrote or changed don't reach the next one, and only the verifier's own edits
# (files that differ locally from the uploaded checkout) are laid on top.
APPLY = "tar -xz -C /w && cd /w && xargs -0 -r rm -rf -- < .sr/.deleted"
FIRST = "rm -rf /w && mkdir -p /w && " + APPLY
RESTORE = "rm -rf /w && cp -a /base /w && " + APPLY
SNAPSHOT = "rm -rf /base && cp -a /w /base"


def execute(tree, setup, slot, uid=None, proof=False, script=".sr/run.sh"):
    """Run .sr/run.sh for `tree` in the sandbox held in `slot` ({"sb", "base"}), creating it on first use."""
    import modal
    tree = Path(tree)
    if slot.get("sb") is None:
        app = modal.App.lookup("stationed-review", create_if_missing=False)
        from .modal_images import proof_sandbox_image, sandbox_image
        image = proof_sandbox_image() if proof else sandbox_image()
        slot["sb"] = modal.Sandbox.create("sleep", "3600", app=app, image=image, timeout=3600,
                                          cpu=2.0, memory=4096, workdir="/w")
        if slot.get("on_create"):
            slot["on_create"](slot["sb"])
        if slot.get("closed"):  # cleanup ran while this sandbox was being created
            slot["sb"].terminate()
            return "sr-run: refused (review finished)\n[exit 2]\n"
    sb, base = slot["sb"], slot.get("base")
    if base is None:
        slot["base"] = manifest(tree, uid)
    up = sb.exec("bash", "-c", FIRST if base is None else RESTORE, timeout=300)
    up.stdin.write(tar_tree(tree, base, uid))
    up.stdin.write_eof()
    up.stdin.drain()
    up.wait()
    if base is None:  # snapshot now too, so a setup run that is cut short still leaves a /base
        sb.exec("bash", "-c", SNAPSHOT, timeout=300).wait()
    if script not in (".sr/run.sh", ".sr/prove.sh"):
        script = ".sr/run.sh"
    p = sb.exec("bash", "-c", f"cd /w && timeout 600 bash {script} 2>&1 | tail -c 8000; "
                "echo \"[exit ${PIPESTATUS[0]}]\"", timeout=700)
    out = p.stdout.read()
    p.wait()
    if setup:
        sb.exec("bash", "-c", SNAPSHOT, timeout=300).wait()
    return out


def main(tree):
    """Direct mode (dev boxes with Modal credentials): the sandbox id and base manifest live next to the tree."""
    import modal
    tree = Path(tree)
    id_file, base_file = tree.parent / "sandbox_id", tree.parent / "sandbox_base.json"
    slot = {"sb": modal.Sandbox.from_id(id_file.read_text().strip()) if id_file.exists() else None,
            "base": json.loads(base_file.read_text()) if base_file.exists() else None,
            "on_create": lambda sb: id_file.write_text(sb.object_id)}  # before setup, which may get killed
    had_base = slot["base"] is not None
    try:
        sys.stdout.write(execute(tree, os.environ.get("SR_SETUP") == "1", slot, proof=os.environ.get("SR_PROOF") == "1",
                                 script=os.environ.get("SR_SCRIPT", ".sr/run.sh")))
    finally:
        if slot.get("sb") is not None:
            id_file.write_text(slot["sb"].object_id)
        if not had_base and slot.get("base") is not None:
            base_file.write_text(json.dumps(slot["base"]))


class Broker:
    """Root side of sr-run on Modal: runs requests for scratch trees owned by `uid` in no-secret sandboxes."""

    def __init__(self, uid, gid, path=SOCK, runner=execute):
        self.uid, self.gid, self.path, self.runner = uid, gid, path, runner
        self.slots, self.lock, self.sock, self.creating = {}, threading.Lock(), None, []

    def start(self):
        if os.path.exists(self.path):
            os.unlink(self.path)
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(self.path)
        os.chown(self.path, os.getuid(), self.gid)
        os.chmod(self.path, 0o660)
        self.sock.listen(16)
        threading.Thread(target=self._serve, daemon=True).start()
        return self

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def owned_dir(self, path):
        st = os.lstat(path)
        return stat.S_ISDIR(st.st_mode) and st.st_uid == self.uid

    def check(self, tree, parent=True):
        """The scratch tree (and its parent) must be real directories the sandbox user owns."""
        if not isinstance(tree, str) or not os.path.isabs(tree):
            return None
        tree = os.path.realpath(tree)
        try:
            ok = self.owned_dir(tree) and (not parent or self.owned_dir(os.path.dirname(tree)))
        except OSError:
            return None
        return tree if ok else None

    def _handle(self, conn):
        with conn:
            try:
                data = b""
                while not data.endswith(b"\n") and len(data) < 8192:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                req = json.loads(data or b"{}")
                tree = self.check(req.get("tree"), parent=not req.get("cleanup"))
                if tree is None:
                    conn.sendall(b"sr-run: refused (scratch tree not owned by the review user)\n[exit 2]\n")
                elif req.get("cleanup"):
                    self.cleanup(tree)
                else:
                    with self.lock:
                        slot = self.slots.setdefault(tree, {"lock": threading.Lock()})
                    with slot["lock"]:
                        out = ("sr-run: refused (review finished)\n[exit 2]\n" if slot.get("closed")
                               else self.runner(tree, bool(req.get("setup")), slot, uid=self.uid,
                                                proof=bool(req.get("proof")),
                                                script=str(req.get("script") or ".sr/run.sh")))
                    conn.sendall(out.encode() if isinstance(out, str) else out)
            except Exception as e:  # noqa: BLE001 - report to the verifier, never crash the broker
                conn.sendall(f"sr-run: sandbox error {type(e).__name__}\n[exit 2]\n".encode())

    def cleanup(self, under):
        with self.lock:
            done = [t for t in self.slots if t == under or t.startswith(under.rstrip("/") + "/")]
            slots = [self.slots.pop(t) for t in done]
        for slot in slots:  # no slot lock: terminating ends a running repro; a run still creating sees closed
            slot["closed"] = True
            if slot.get("sb") is None:
                self.creating.append(slot)
            try:
                if slot.get("sb") is not None:
                    slot["sb"].terminate()
            except Exception:  # noqa: BLE001 - the sandbox times out on its own
                pass

    def close(self):
        if self.sock is not None:
            self.sock.close()
        self.cleanup("/")
        for slot in self.creating:  # a run that was creating its sandbox: let it finish and kill it
            if slot["lock"].acquire(timeout=120):
                slot["lock"].release()
            try:
                if slot.get("sb") is not None:
                    slot["sb"].terminate()
            except Exception:  # noqa: BLE001 - the sandbox times out on its own
                pass
        if os.path.exists(self.path):
            os.unlink(self.path)


def request(payload, sock_path=None):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.connect(sock_path or os.environ.get("SR_SANDBOX_SOCK") or SOCK)
    with s:
        s.sendall(json.dumps(payload).encode() + b"\n")
        s.shutdown(socket.SHUT_WR)
        out = b""
        while True:
            chunk = s.recv(65536)
            if not chunk:
                return out.decode(errors="replace")
            out += chunk


def client(tree):
    sys.stdout.write(request({"tree": str(Path(tree).resolve()), "setup": os.environ.get("SR_SETUP") == "1",
                              "proof": os.environ.get("SR_PROOF") == "1",
                              "script": os.environ.get("SR_SCRIPT", ".sr/run.sh")}))


def cleanup(root):
    if os.environ.get("SR_SANDBOX_SOCK"):
        try:
            request({"tree": str(Path(root).resolve()), "cleanup": True})
        except OSError:
            pass
        return
    id_file = Path(root) / "sandbox_id"
    if id_file.exists():
        import modal
        try:
            modal.Sandbox.from_id(id_file.read_text().strip()).terminate()
        except Exception:  # noqa: BLE001 - the sandbox times out on its own
            pass


if __name__ == "__main__":
    if sys.argv[1] == "--client":
        client(sys.argv[2])
    else:
        main(sys.argv[1])
