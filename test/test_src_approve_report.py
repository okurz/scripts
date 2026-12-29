"""Tests for src-approve-report: the digest window, first-seen escalation age and the timer state."""

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

NOW = datetime(2026, 12, 17, 18, 0, tzinfo=UTC)

DIGEST = """## 2026-12-10T09:03:00+00:00 src-review

- escalate: pool/openqa!69 — S3 build: no build comment
- escalate: pool/openqa!999 — S3 build: no build comment
- escalate: perl/perl-Other!1 — G1 author: dimstar is not an update bot
- witness: perl/perl-PPI!3 picked-up
## 2026-12-17T17:37:01+00:00 src-review

- escalate: pool/openqa!70 — S3 build: no build comment
- approved: pool/openqa!71 5.1797426777.79b16426 — build https://build.opensuse.org/project/show/x
- approved: pool/openqa!70 5.1797426777.79b16426 — build https://build.opensuse.org/project/show/x
- escalate: pool/openqa!69 — S3 build: no build comment
- escalate: pool/os-autoinst!50 — S3 build: no build comment
- skip: perl/perl-Data-Dumper!1 — skipped: WIP
"""

POOL = frozenset({"pool/openqa", "pool/os-autoinst"})


@pytest.fixture
def sut(load_script) -> Any:
    return load_script("src-approve-report")


def answer_timer(fake_subprocess) -> None:
    fake_subprocess.on(
        ["systemctl", "--user", "show", "src-approve.timer"],
        stdout="NextElapseUSecRealtime=Fri 2026-12-18 06:37:00 CET\nLastTriggerUSec=Thu 2026-12-17 18:37:01 CET\n",
    )


def test_sections_split_the_digest_by_timestamp(sut):
    found = sut.sections(DIGEST)

    assert [when.isoformat() for when, _lines in found] == [
        "2026-12-10T09:03:00+00:00",
        "2026-12-17T17:37:01+00:00",
    ]
    assert not found[1][1][0]


def test_entries_keep_the_first_and_last_mention(sut):
    escalations = sut.entries(DIGEST, "escalate")

    assert [(entry.pull, entry.first.date().isoformat(), entry.last.date().isoformat()) for entry in escalations] == [
        ("pool/openqa!69", "2026-12-10", "2026-12-17"),
        ("pool/openqa!999", "2026-12-10", "2026-12-10"),
        ("perl/perl-Other!1", "2026-12-10", "2026-12-10"),
        ("pool/openqa!70", "2026-12-17", "2026-12-17"),
        ("pool/os-autoinst!50", "2026-12-17", "2026-12-17"),
    ]


def test_report_names_approvals_stale_escalations_and_quiet_ones(sut, fake_subprocess):
    answer_timer(fake_subprocess)

    lines = sut.report(DIGEST, NOW, 24, POOL).splitlines()

    assert lines[0] == "timer: next Fri 2026-12-18 06:37:00 CET, last Thu 2026-12-17 18:37:01 CET"
    assert lines[1] == "runs: 1 in the last 24 hours"
    assert "approved: pool/openqa!71 5.1797426777.79b16426 — build https://build.opensuse.org/project/show/x" in lines
    assert "approved: pool/openqa!70 5.1797426777.79b16426 — build https://build.opensuse.org/project/show/x" in lines
    assert not any("pool/openqa!70" in line and "escalate" in line for line in lines)
    assert not any("perl/" in line for line in lines)
    assert "escalate: pool/openqa!69 — S3 build: no build comment — stale for 7 days" in lines
    assert "escalate: pool/os-autoinst!50 — S3 build: no build comment" in lines
    assert "quiet: pool/openqa!999 — S3 build: no build comment since 2026-12-10" in lines


def test_timer_state_tolerates_a_timer_that_systemd_does_not_know(sut, fake_subprocess):
    fake_subprocess.on(["systemctl", "--user", "show", "src-approve.timer"], stdout="")

    assert sut.timer_state() == "timer: next unknown, last never"


def test_cli_reviews_the_named_digest(sut, fake_subprocess, tmp_path, monkeypatch):
    answer_timer(fake_subprocess)
    clock = SimpleNamespace(now=lambda **_: NOW, fromisoformat=datetime.fromisoformat)
    monkeypatch.setattr(sut, "datetime", clock)
    digest = tmp_path / "digest.md"
    digest.write_text(DIGEST, encoding="utf-8")

    result = CliRunner().invoke(sut.app, ["--digest-file", str(digest)])

    assert result.exit_code == 0
    assert "runs: 1 in the last 24 hours" in result.output
    assert "escalate: pool/openqa!69 — S3 build: no build comment — stale for 7 days" in result.output


def test_cli_reviews_an_empty_digest(sut, fake_subprocess, tmp_path):
    fake_subprocess.on(["systemctl", "--user", "show", "src-approve.timer"], stdout="")

    result = CliRunner().invoke(sut.app, ["--digest-file", str(tmp_path / "missing.md"), "--hours", "6"])

    assert result.exit_code == 0
    assert result.output.splitlines() == [
        "timer: next unknown, last never",
        "runs: 0 in the last 6 hours",
    ]
