"""Tests for opencode-bwrap: the confined session must reach the provider secrets directory."""

import os
import re
import subprocess
from pathlib import Path

import pytest

BWRAP = "/usr/bin/bwrap"
ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*m")
REPO = Path(__file__).resolve().parent.parent
OPENCODE2 = Path.home() / ".local" / "opencode2" / "bin" / "opencode2"


def plain(output: str) -> str:
    """Strip the color codes that opencode-bwrap forces with FORCE_COLOR=3."""
    return ANSI_ESCAPE.sub("", output)


def fake_home(root):
    """Build a home holding every path that opencode-bwrap binds without -try."""
    home = root / "home"
    for rel in (
        ".config/opencode",
        ".local/share/opencode",
        ".local/state/opencode",
        ".cache/opencode",
        ".npm-packages",
        ".secrets",
    ):
        (home / rel).mkdir(parents=True)
    (home / ".gitconfig").write_text("[user]\n\tname = Test\n")
    return home


@pytest.mark.skipif(not Path(BWRAP).exists(), reason="bwrap is required for the confinement test")
def test_the_confined_session_sees_the_secrets_directory(tmp_path, monkeypatch):
    """Home is masked by a tmpfs, so the {file:~/.secrets/...} config needs an explicit bind."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    fake_bin = workspace / "fakebin"
    fake_bin.mkdir()
    fake_opencode = fake_bin / "opencode"
    fake_opencode.write_text('#!/bin/sh\ntest -d "$HOME/.secrets" && echo SECRETS_BOUND || echo SECRETS_MISSING\n')
    fake_opencode.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ['PATH']}")
    monkeypatch.setenv("HOME", str(fake_home(tmp_path)))
    monkeypatch.chdir(workspace)
    result = subprocess.run([str(REPO / "opencode-bwrap")], capture_output=True, text=True, timeout=60, check=False)
    assert result.returncode == 0, result.stderr
    assert "SECRETS_BOUND" in result.stdout


@pytest.mark.skipif(not Path(BWRAP).exists(), reason="bwrap is required for the confinement test")
@pytest.mark.skipif(not OPENCODE2.exists(), reason="the V2 opencode install is required")
def test_the_confined_session_runs_the_installed_opencode():
    """The primary opencode wrapper execs the V2 binary below ~/.local, which the tmpfs masks too."""
    result = subprocess.run(
        [str(REPO / "opencode-bwrap"), "--version"], capture_output=True, text=True, timeout=120, check=False
    )
    assert result.returncode == 0, result.stderr
    assert "opencode v" in plain(result.stdout)
