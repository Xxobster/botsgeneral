"""The server install script runs to its end (2026-12-24: a variable set inside a comment stopped it on the PC)."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FAKE_SSH = """#!/usr/bin/env bash
cmd="${@: -1}"
echo "$cmd" >> "$(dirname "$0")/calls.log"
case "$cmd" in
  "cat /opt/botsgeneral/"*) git -C "$REPO" show "HEAD:${cmd#cat /opt/botsgeneral/}" ;;
  *live_candles.reader*) echo /opt/botsgeneral/packages/live_candles/src/live_candles/reader.py ;;
  *"is-active"*) echo active ;;
  *) echo "unexpected: $cmd" >&2; exit 9 ;;
esac
"""


@pytest.mark.skipif(os.name == "nt" or not shutil.which("bash"), reason="needs a POSIX shell")
@pytest.mark.parametrize("host,dashboard", [("ln1", True), ("ln2", False)])
def test_check_mode_reaches_the_server_and_ends_clean(tmp_path, host, dashboard):
    ssh = tmp_path / "ssh"
    ssh.write_text(FAKE_SSH)
    ssh.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}", "REPO": str(ROOT)}
    r = subprocess.run(
        ["bash", str(ROOT / "deploy" / "deploy_candle_window.sh"), "check", host],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "check only: nothing changed" in r.stdout
    assert ("app.js" in (tmp_path / "calls.log").read_text()) is dashboard   # dashboard file: ln1 only
