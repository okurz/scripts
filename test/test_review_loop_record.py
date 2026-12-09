"""tests for review-loop-record, which appends measured counters to a plan's findings log."""

import subprocess
from pathlib import Path

SCRIPTPATH = Path(__file__).resolve().parent.parent / "review-loop-record"
PLAN = "011_census_survives_heavy_search_502.md"


def run(home: Path, log: Path | None, *args: str) -> subprocess.CompletedProcess[str]:
    """Run the script with a temporary HOME and an explicit cycle log."""
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin"}
    if log is not None:
        env["REVIEW_LOOP_LOG"] = str(log)
    return subprocess.run(
        [str(SCRIPTPATH), *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def test_counts_come_from_the_log_named_by_review_loop_log(tmp_path: Path) -> None:
    plan = tmp_path / "bin" / "tasks" / PLAN
    plan.parent.mkdir(parents=True)
    plan.write_text("# plan\n\n## Findings log\n", encoding="utf-8")
    log = tmp_path / "cycle.log"
    log.write_text(
        "ok one\nok two\nskip three\ndefer four\nFAILED five\ncensus: 6 candidates\n"
        "census failed: boom\nreview not visible\n",
        encoding="utf-8",
    )
    result = run(tmp_path, log, "measured by test", PLAN)
    assert result.returncode == 0, result.stderr
    line = plan.read_text(encoding="utf-8").splitlines()[-1]
    assert line.endswith(
        "measured by test Measured: ok=2 skip=1 defer=1 FAILED=1 census_ok=1 census_failed=1 review_not_visible=1"
    )
    assert result.stdout.strip() == line


def test_missing_cycle_log_fails_instead_of_recording_zeros(tmp_path: Path) -> None:
    plan = tmp_path / "bin" / "tasks" / PLAN
    plan.parent.mkdir(parents=True)
    plan.write_text("# plan\n\n## Findings log\n", encoding="utf-8")
    result = run(tmp_path, tmp_path / "absent.log", "measured by test", PLAN)
    assert result.returncode == 1
    assert "no cycle log" in result.stderr
    assert plan.read_text(encoding="utf-8") == "# plan\n\n## Findings log\n"
