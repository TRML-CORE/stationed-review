"""Container images: the reviewer (has secrets) and the verify sandbox (has none)."""
import modal

CLAUDE_CODE = "2.1.328"
CODEX_CLI = "0.172.0"
CODE_PROOF_REPO = "https://github.com/facebookresearch/code-proof.git"
CODE_PROOF_COMMIT = "cfc4616452dbd273e2a14286441f40b89d174c9f"
LEAN_TOOLCHAIN = "leanprover/lean4:v4.35.0"


def reviewer_image():
    return (modal.Image.debian_slim(python_version="3.12")
            .apt_install("git", "curl", "ca-certificates")
            .run_commands("curl -fsSL https://deb.nodesource.com/setup_22.x | bash -", "apt-get install -y nodejs",
                          f"npm install -g @anthropic-ai/claude-code@{CLAUDE_CODE} @openai/codex@{CODEX_CLI}",
                          "useradd -m -s /bin/bash sr")
            .pip_install("pyyaml==6.0.2", "modal==1.6.4", "fastapi[standard]==0.115.12")
            .add_local_dir(".", "/opt/stationed-review", copy=True, ignore=[".git", "tests", "**/__pycache__"])
            .run_commands("install -m 755 /opt/stationed-review/bin/sr-run /usr/local/bin/sr-run",
                          "install -m 755 /opt/stationed-review/bin/sr-prove /usr/local/bin/sr-prove")
            .env({"PYTHONPATH": "/opt/stationed-review"}))


def sandbox_image():
    """Generic toolchain for running a PR's tests; repos install their own deps via verify.setup."""
    return (modal.Image.debian_slim(python_version="3.12")
            .apt_install("git", "curl", "ca-certificates", "build-essential", "postgresql", "postgresql-contrib")
            .run_commands("curl -fsSL https://deb.nodesource.com/setup_22.x | bash -", "apt-get install -y nodejs")
            .pip_install("pytest>=8", "uv"))


def proof_sandbox_image():
    """Verify sandbox plus Lean 4 (elan) and the pinned Code Proof Breeze lane (Python 3.12 inherited)."""
    return (sandbox_image()
            .apt_install("jq")
            .env({"ELAN_HOME": "/opt/elan", "CODE_PROOF_SKILL": "/opt/code-proof-skill",
                  "PATH": "/opt/elan/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"})
            .run_commands(
                f"curl -fsSL https://elan.lean-lang.org/elan-init.sh | sh -s -- -y --default-toolchain {LEAN_TOOLCHAIN}",
                f"git clone --no-checkout {CODE_PROOF_REPO} /tmp/code-proof",
                f"git -C /tmp/code-proof checkout {CODE_PROOF_COMMIT}",
                "cp -R /tmp/code-proof/skills/code-proof /opt/code-proof-skill",
                "rm -rf /tmp/code-proof",
                "cd /opt/code-proof-skill/breeze/lean && /opt/elan/bin/lake build",
                "chmod -R a+rX /opt/elan /opt/code-proof-skill",
            ))
