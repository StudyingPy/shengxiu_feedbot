"""Exercise webhook retries in a disposable checkout with no service or network access."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest


def test_deploy_retries_until_verified(tmp_path):
    git = shutil.which("git")
    if not git:
        pytest.skip("git required")
    bash = Path(git).parent.parent / "bin/bash.exe" if os.name == "nt" else shutil.which("bash")
    if not bash or not Path(bash).is_file():
        pytest.skip("bash required")

    def run(*args):
        return subprocess.check_output([git, *args], cwd=tmp_path, encoding="utf-8").strip()

    run("init", "-q", "-b", "main", "source")

    def commit(version):
        (tmp_path / "source/pyproject.toml").write_text(f'version = "{version}"\n', encoding="utf-8")
        run("-C", "source", "add", "pyproject.toml")
        run("-C", "source", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-qm", version)
        return run("-C", "source", "rev-parse", "HEAD")

    old = commit("1")
    run("clone", "-q", "source", "checkout")
    script = Path(__file__).resolve().parents[1] / "deploy/feed-bot-deploy.sh"
    (tmp_path / "deploy.sh").write_text(script.read_text(encoding="utf-8"), encoding="utf-8", newline="\n")
    state = tmp_path / "checkout/.git/feed-bot-deployed"
    state.write_text(old + "\n", encoding="utf-8")
    new = commit("2")
    # Git Bash lacks util-linux. Stub only this command on Windows.
    harness = r"""
        root=$PWD
        export REPO_DIR="$root/checkout" BRANCH=main VENV_PIP=mock_pip
        export BOT_CONFIG_YAML="$root/missing" ENV_FILE="$root/missing"
        unset TG_BOT_TOKEN TG_ADMIN_ID
        mock_pip() { echo pip >> "$root/events"; [[ $FAIL != pip ]]; }
        sudo() { echo restart >> "$root/events"; [[ $FAIL != restart ]]; }
        systemctl() { [[ $FAIL != health ]]; }
        journalctl() { :; }
        sleep() { :; }
        if ! command -v flock >/dev/null; then flock() { [[ $1 == -x && $2 == 9 ]]; }; fi
        source ./deploy.sh
    """

    def deploy(fail=""):
        result = subprocess.run(
            [str(bash), "-c", harness], cwd=tmp_path,
            env={**os.environ, "FAIL": fail}, capture_output=True, encoding="utf-8", errors="replace", timeout=60,
        )
        assert result.returncode == int(bool(fail)), result.stdout + result.stderr

    for stage in ("pip", "restart", "health"):
        deploy(stage)
        assert run("-C", "checkout", "rev-parse", "HEAD") == new
        assert state.read_text(encoding="utf-8").strip() == old
    deploy()
    assert state.read_text(encoding="utf-8").strip() == new
    assert not state.with_name("feed-bot-pending").exists()
    deploy()
    assert (tmp_path / "events").read_text(encoding="utf-8").splitlines() == [
        "pip", "pip", "restart", "pip", "restart", "pip", "restart",
    ]
