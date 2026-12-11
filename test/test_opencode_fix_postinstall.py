"""Tests for opencode-fix-postinstall: every installed opencode tree gets its postinstall rerun."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "opencode-fix-postinstall"
V2 = ".local/opencode2/lib/node_modules/@opencode/cli"
V1 = ".local/opencode1/lib/node_modules/opencode-ai"
LEGACY = ".npm-packages/lib/node_modules/opencode-ai"

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node is required for the postinstall")


def install(home: Path, relative: str, marker: Path) -> Path:
    """Create a package tree whose postinstall records that it ran."""
    package = home / relative
    package.mkdir(parents=True)
    (package / "postinstall.mjs").write_text(f'import fs from "node:fs"\nfs.writeFileSync({str(marker)!r}, "")\n')
    return package


def run(home: Path) -> subprocess.CompletedProcess[str]:
    """Run the fixer with HOME pointing at a fixture tree."""
    return subprocess.run(
        [str(SCRIPT)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env={**os.environ, "HOME": str(home)},
    )


@needs_node
def test_every_installed_opencode_tree_gets_its_postinstall_rerun(tmp_path):
    markers = {relative: tmp_path / f"marker-{index}" for index, relative in enumerate((V2, V1, LEGACY))}
    for relative, marker in markers.items():
        install(tmp_path, relative, marker)
    result = run(tmp_path)
    assert result.returncode == 0, result.stderr
    for relative, marker in markers.items():
        assert marker.exists(), relative


@needs_node
def test_a_failing_postinstall_is_reported_without_skipping_later_trees(tmp_path):
    (tmp_path / V2).mkdir(parents=True)
    (tmp_path / V2 / "postinstall.mjs").write_text("process.exit(1)\n")
    marker = tmp_path / "marker-v1"
    install(tmp_path, V1, marker)
    result = run(tmp_path)
    assert result.returncode == 1
    assert marker.exists()


def test_a_missing_opencode_install_fails_loudly(tmp_path):
    result = run(tmp_path)
    assert result.returncode == 1
    assert "no opencode package" in result.stderr.lower()
