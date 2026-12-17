"""Tests for the opencode wrapper: npm's unrun-postinstall stub must be repaired before exec."""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LAUNCHER = ".local/opencode2/bin/opencode2"
STUB = "#!/bin/sh\necho STUB_RAN\nexit 1\n"


def sandbox(tmp_path: Path) -> tuple[Path, Path]:
    """Copy the wrapper next to a fake fixer, so the sibling lookup under test finds it."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    wrapper = bindir / "opencode"
    wrapper.write_bytes((ROOT / "opencode").read_bytes())
    wrapper.chmod(0o755)
    return wrapper, bindir / "opencode-fix-postinstall"


def launcher(home: Path, content: str) -> Path:
    """Install launcher content below a fake HOME."""
    target = home / LAUNCHER
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    target.chmod(0o755)
    return target


def repairing_fixer(fixer: Path) -> None:
    """Write a fixer stand-in that records its call and replaces the launcher with a real binary."""
    fixer.write_text(
        """#!/bin/sh
touch "$HOME/fixer-ran"
{
    echo '#!/bin/sh'
    echo 'echo "repaired $*"'
} > "$HOME/.local/opencode2/bin/opencode2"
chmod +x "$HOME/.local/opencode2/bin/opencode2"
""",
        encoding="utf-8",
    )
    fixer.chmod(0o755)


def run(wrapper: Path, home: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run the wrapper with a PATH that cannot reach the real fixer, so only the sibling counts."""
    return subprocess.run(
        [str(wrapper), *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env={"HOME": str(home), "PATH": "/usr/bin:/bin"},
    )


def test_a_stub_launcher_is_repaired_before_the_binary_runs(tmp_path):
    wrapper, fixer = sandbox(tmp_path)
    repairing_fixer(fixer)
    home = tmp_path / "home"
    launcher(home, STUB)
    result = run(wrapper, home, "--version")
    assert result.returncode == 0, result.stderr
    assert "repaired --version" in result.stdout
    assert "STUB_RAN" not in result.stdout
    assert (home / "fixer-ran").exists()


def test_a_binary_without_a_shebang_runs_without_the_fixer(tmp_path):
    wrapper, fixer = sandbox(tmp_path)
    repairing_fixer(fixer)
    home = tmp_path / "home"
    target = home / LAUNCHER
    target.parent.mkdir(parents=True)
    target.symlink_to(Path(sys.executable).resolve())
    result = run(wrapper, home, "-c", 'print("not-a-stub")')
    assert result.returncode == 0, result.stderr
    assert "not-a-stub" in result.stdout
    assert not (home / "fixer-ran").exists()


def test_a_failing_fixer_stops_the_launch(tmp_path):
    wrapper, fixer = sandbox(tmp_path)
    fixer.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    fixer.chmod(0o755)
    home = tmp_path / "home"
    launcher(home, STUB)
    result = run(wrapper, home)
    assert result.returncode == 1
    assert "STUB_RAN" not in result.stdout
