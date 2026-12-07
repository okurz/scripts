"""Tests for opencode-bwrap: the confined session must reach the provider secrets directory."""

import os
import subprocess
from pathlib import Path

import pytest

BWRAP = "/usr/bin/bwrap"
REPO = Path(__file__).resolve().parent.parent
OPENCODE2 = Path.home() / ".local" / "opencode2" / "bin" / "opencode2"


@pytest.mark.skipif(not Path(BWRAP).exists(), reason="bwrap is required for the confinement test")
def test_the_confined_session_sees_the_secrets_directory(tmp_path, monkeypatch):
    """Home is masked by a tmpfs, so the {file:~/.secrets/...} config needs an explicit bind."""
    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    fake_opencode = fake_bin / "opencode"
    fake_opencode.write_text('#!/bin/sh\ntest -d "$HOME/.secrets" && echo SECRETS_BOUND || echo SECRETS_MISSING\n')
    fake_opencode.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ['PATH']}")
    monkeypatch.chdir(tmp_path)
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
    assert "opencode v" in result.stdout
