"""Tests for the osc audit wrapper: log fields, redaction, argv and exit-code passthrough, failure tolerance."""

import os
import pty
import re
import shlex
import shutil
import stat
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

WRAPPER = Path(__file__).resolve().parent.parent / "osc"
ROTATE_BYTES = 8 * 1024 * 1024
FIELDS = (
    "uid",
    "pid",
    "ppid",
    "tty",
    "stdin_tty",
    "kind",
    "outcome",
    "cwd",
    "apiurl",
    "config",
    "argv",
    "parent",
    "grandparent",
)
FAKE_OSC = """#!/bin/bash
if [[ -n "${FAKE_OSC_ARGV_FILE:-}" ]]; then
    printf '%s\\n' "$0" "$@" >"$FAKE_OSC_ARGV_FILE"
fi
printf 'fake-osc\\n'
exit "${FAKE_OSC_EXIT:-0}"
"""
Run = Callable[..., subprocess.CompletedProcess[str]]


@dataclass
class Harness:
    """The wrapper under test with its stub osc, its log and the paths a test needs."""

    run: Run
    env: Callable[..., dict[str, str]]
    root: Path
    home: Path
    wrapper: Path
    real_osc: Path
    log: Path


@pytest.fixture
def harness(tmp_path: Path) -> Harness:
    """Copy the wrapper into a bin directory and pair it with a stub osc and a temp audit log."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    wrapper = bin_dir / "osc"
    shutil.copy(WRAPPER, wrapper)
    wrapper.chmod(0o755)
    real_osc = tmp_path / "real-osc"
    real_osc.write_text(FAKE_OSC, encoding="utf-8")
    real_osc.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    log = tmp_path / "state" / "osc-audit.log"

    def build_env(overrides: dict[str, str] | None = None) -> dict[str, str]:
        environment = {
            "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
            "HOME": str(home),
            "XDG_STATE_HOME": str(tmp_path / "state"),
            "OSC_AUDIT_LOG": str(log),
            "REAL_OSC": str(real_osc),
            "FAKE_OSC_ARGV_FILE": str(tmp_path / "fake-argv"),
        }
        environment.update(overrides or {})
        return environment

    def run(
        *args: str,
        env: dict[str, str] | None = None,
        stdin: int = subprocess.DEVNULL,
        workdir: Path | None = None,
        drop: tuple[str, ...] = (),
    ) -> subprocess.CompletedProcess[str]:
        environment = build_env(env)
        for key in drop:
            environment.pop(key, None)
        command = ["./osc", *args]
        if workdir is not None:
            command[0] = str(wrapper)
        return subprocess.run(
            command,
            cwd=str(workdir or bin_dir),
            env=environment,
            stdin=stdin,
            capture_output=True,
            text=True,
            check=False,
        )

    return Harness(run=run, env=build_env, root=tmp_path, home=home, wrapper=wrapper, real_osc=real_osc, log=log)


def audit_lines(path: Path) -> list[str]:
    """Return the lines of the audit log."""
    return path.read_text(encoding="utf-8").splitlines()


def sourced(statement: str) -> str:
    """Run a wrapper helper function in a shell that sources the script inside a function."""
    body = f"f() {{ source {shlex.quote(str(WRAPPER))}; }}; f; {statement}"
    return subprocess.run(["bash", "-c", body], capture_output=True, text=True, check=True).stdout


def test_one_line_per_invocation(harness: Harness) -> None:
    harness.run("ls")
    harness.run("ls")

    assert len(audit_lines(harness.log)) == 2


def test_every_documented_field_is_logged(harness: Harness) -> None:
    harness.run("ls")

    (line,) = audit_lines(harness.log)
    assert re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z ", line)
    for field in FIELDS:
        assert f" {field}=" in line
    assert 'parent="-' not in line
    assert 'grandparent="-' not in line


def test_read_verb_is_logged_as_read(harness: Harness) -> None:
    harness.run("ls", "devel:openQA")

    (line,) = audit_lines(harness.log)
    assert " kind=read " in line


def test_mutating_verb_is_logged_as_mutate(harness: Harness) -> None:
    harness.run("rdelete", "devel:openQA:testing", "I", "am", "sure")

    (line,) = audit_lines(harness.log)
    assert " kind=MUTATE " in line


@pytest.mark.parametrize(
    "arguments",
    [
        ["api", "-X", "DELETE", "/source/devel:openQA"],
        ["api", "--method=DELETE", "/source/devel:openQA"],
        ["api", "-XDELETE", "/source/devel:openQA"],
    ],
)
def test_api_with_a_mutating_method_is_mutate(harness: Harness, arguments: list[str]) -> None:
    harness.run(*arguments)

    (line,) = audit_lines(harness.log)
    assert " kind=MUTATE " in line


@pytest.mark.parametrize(
    "arguments",
    [
        ["api", "-T", "/etc/hostname", "/source/devel:openQA"],
        ["api", "-f", "/etc/hostname", "/source/devel:openQA"],
        ["api", "--file=/etc/hostname", "/source/devel:openQA"],
        ["api", "-e", "/configuration"],
        ["api", "--edit", "/configuration"],
    ],
)
def test_api_that_uploads_or_edits_is_mutate(harness: Harness, arguments: list[str]) -> None:
    harness.run(*arguments)

    (line,) = audit_lines(harness.log)
    assert " kind=MUTATE " in line


@pytest.mark.parametrize(
    "verb", ["rm", "del", "remove", "rremove", "deleterequest", "dr", "dropreq", "wipebinaries", "unpublish"]
)
def test_a_mutating_alias_is_logged_as_mutate(harness: Harness, verb: str) -> None:
    harness.run(verb, "devel:openQA:testing", "osc")

    (line,) = audit_lines(harness.log)
    assert " kind=MUTATE " in line


def test_a_local_only_verb_is_logged_as_read(harness: Harness) -> None:
    harness.run("mv", "a.spec", "b.spec")

    (line,) = audit_lines(harness.log)
    assert " kind=read " in line


def test_a_non_interactive_mutation_is_refused(harness: Harness) -> None:
    result = harness.run("rdelete", "devel:openQA:testing", "osc")

    assert result.returncode == 1
    assert "refused a mutating call" in result.stderr
    assert " kind=MUTATE " in audit_lines(harness.log)[0]
    assert "outcome=refused" in audit_lines(harness.log)[0]
    assert not (harness.root / "fake-argv").exists()


def test_the_refusal_can_be_overridden(harness: Harness) -> None:
    result = harness.run("rdelete", "devel:openQA:testing", "osc", env={"OSC_ALLOW_UNATTENDED_WRITES": "1"})

    assert result.returncode == 0
    assert result.stdout == "fake-osc\n"


def test_a_mutation_from_a_tty_is_allowed(harness: Harness) -> None:
    primary, secondary = pty.openpty()
    try:
        result = harness.run("rdelete", "devel:openQA:testing", "osc", stdin=secondary)
    finally:
        os.close(primary)
        os.close(secondary)

    assert result.returncode == 0
    assert result.stdout == "fake-osc\n"
    assert "outcome=allowed" in audit_lines(harness.log)[0]


def test_api_without_a_method_is_read(harness: Harness) -> None:
    harness.run("api", "/source/devel:openQA")

    (line,) = audit_lines(harness.log)
    assert " kind=read " in line


def test_arguments_reach_osc_unchanged(harness: Harness) -> None:
    arguments = ["commit", "devel:openQA:testing", "a b", "it's", 'say "hi"']

    harness.run(*arguments, env={"OSC_ALLOW_UNATTENDED_WRITES": "1"})

    (line,) = audit_lines(harness.log)
    assert f'argv="./osc {" ".join(arguments)}"' in line
    assert (harness.root / "fake-argv").read_text(encoding="utf-8").splitlines() == [str(harness.real_osc), *arguments]


def test_a_newline_in_an_argument_keeps_one_line(harness: Harness) -> None:
    harness.run("commit", "a\nb")

    (line,) = audit_lines(harness.log)
    assert "a\\nb" in line


@pytest.mark.parametrize("key", ["pass", "passx"])
def test_password_setopt_is_redacted(harness: Harness, key: str) -> None:
    harness.run("--setopt", f"{key}=hunter2", "whois")

    text = harness.log.read_text(encoding="utf-8")
    assert f"--setopt {key}=<redacted>" in text
    assert "hunter2" not in text


def test_token_setopt_is_redacted(harness: Harness) -> None:
    harness.run("--setopt=github_token=abc123", "whois")

    text = harness.log.read_text(encoding="utf-8")
    assert "--setopt=github_token=<redacted>" in text
    assert "abc123" not in text


def test_url_userinfo_is_redacted(harness: Harness) -> None:
    harness.run("-A", "https://user:pw@api.example.com", "commit")

    text = harness.log.read_text(encoding="utf-8")
    assert "https://user:<redacted>@api.example.com" in text
    assert "pw@" not in text
    assert "apiurl=https://user:<redacted>@api.example.com" in text


def test_url_userinfo_with_a_slash_in_the_password_is_redacted(harness: Harness) -> None:
    harness.run("-A", "https://user:pa/ss@api.example.com", "commit")

    text = harness.log.read_text(encoding="utf-8")
    assert "https://user:<redacted>@api.example.com" in text
    assert "pa/ss" not in text


def test_apiurl_ignores_a_subcommand_option(harness: Harness) -> None:
    harness.run("user", "-A", "-r", "maintainer", "prj", "okurz")

    (line,) = audit_lines(harness.log)
    assert "apiurl=https://api.opensuse.org" in line


@pytest.mark.parametrize("code", [0, 2, 127])
def test_exit_code_is_passed_through(harness: Harness, code: int) -> None:
    result = harness.run("ls", env={"FAKE_OSC_EXIT": str(code)})

    assert result.returncode == code
    assert result.stdout == "fake-osc\n"


def test_output_is_not_modified(harness: Harness) -> None:
    result = harness.run("ls")

    assert result.stdout == "fake-osc\n"
    assert not result.stderr


def test_missing_real_osc_aborts_with_127(harness: Harness) -> None:
    result = harness.run("ls", env={"REAL_OSC": str(harness.root / "missing")})

    assert result.returncode == 127
    assert "real osc binary not executable" in result.stderr
    assert not harness.log.exists()


def test_real_osc_resolving_to_the_wrapper_aborts_with_127(harness: Harness) -> None:
    result = harness.run("ls", env={"REAL_OSC": str(harness.wrapper)})

    assert result.returncode == 127
    assert "resolves to the wrapper itself" in result.stderr
    assert not harness.log.exists()


def test_unreadable_process_records_a_dash() -> None:
    assert sourced("process_cmdline 0") == "-"
    assert not sourced("parent_pid_of 0")


def test_an_unwritable_log_does_not_block_osc(harness: Harness) -> None:
    blocker = harness.root / "blocked"
    blocker.write_text("", encoding="utf-8")

    result = harness.run("ls", env={"OSC_AUDIT_LOG": str(blocker / "osc-audit.log")})

    assert result.returncode == 0
    assert (harness.root / "fake-argv").exists()
    assert not (blocker / "osc-audit.log").exists()


def test_the_log_rotates_once_at_the_threshold(harness: Harness) -> None:
    harness.log.parent.mkdir(parents=True, exist_ok=True)
    with harness.log.open("wb") as handle:
        handle.truncate(ROTATE_BYTES)

    harness.run("ls")

    assert (harness.log.parent / "osc-audit.log.1").stat().st_size == ROTATE_BYTES
    assert len(audit_lines(harness.log)) == 1


def test_an_unset_home_still_runs_osc(harness: Harness) -> None:
    result = harness.run("ls", drop=("HOME",))

    assert result.returncode == 0
    assert result.stdout == "fake-osc\n"
    (line,) = audit_lines(harness.log)
    assert "config=/tmp/.config/osc/oscrc" in line


def test_the_default_log_path_falls_back_to_the_home_state_dir(harness: Harness) -> None:
    harness.run("ls", drop=("OSC_AUDIT_LOG", "XDG_STATE_HOME"))

    assert len(audit_lines(harness.home / ".local" / "state" / "osc-audit.log")) == 1


def test_the_parent_command_line_is_redacted(harness: Harness) -> None:
    result = subprocess.run(
        ["bash", "-c", f"{shlex.quote(str(harness.wrapper))} ls; true", "--setopt", "pass=hunter2"],
        env=harness.env(),
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0
    text = harness.log.read_text(encoding="utf-8")
    assert "pass=<redacted>" in text
    assert "hunter2" not in text


def test_a_preexisting_log_is_made_private(harness: Harness) -> None:
    harness.log.parent.mkdir(parents=True)
    harness.log.write_text("earlier\n", encoding="utf-8")
    harness.log.chmod(0o644)

    harness.run("ls")

    assert stat.S_IMODE(harness.log.stat().st_mode) == 0o600
    assert len(audit_lines(harness.log)) == 2


def test_the_log_is_private(harness: Harness) -> None:
    harness.run("ls")

    assert stat.S_IMODE(harness.log.stat().st_mode) == 0o600
    assert stat.S_IMODE(harness.log.parent.stat().st_mode) == 0o700


def test_piped_stdin_is_logged_as_not_a_tty(harness: Harness) -> None:
    harness.run("ls", stdin=subprocess.PIPE)

    (line,) = audit_lines(harness.log)
    assert " stdin_tty=no " in line


def test_a_tty_stdin_is_logged_as_a_tty(harness: Harness) -> None:
    primary, secondary = pty.openpty()
    try:
        harness.run("ls", stdin=secondary)

        (line,) = audit_lines(harness.log)
        assert " stdin_tty=yes " in line
    finally:
        os.close(primary)
        os.close(secondary)


def test_default_log_path_follows_xdg_state_home(harness: Harness) -> None:
    state = harness.root / "other-state"

    harness.run("ls", env={"OSC_AUDIT_LOG": "", "XDG_STATE_HOME": str(state)})

    assert len(audit_lines(state / "osc-audit.log")) == 1


def test_config_and_apiurl_are_read_from_the_default_config(harness: Harness) -> None:
    conffile = harness.home / ".config" / "osc" / "oscrc"
    conffile.parent.mkdir(parents=True)
    conffile.write_text(
        "[general]\napiurl = https://api.suse.de\n\n[https://api.suse.de]\nuser = okurz\n", encoding="utf-8"
    )

    harness.run("ls")

    (line,) = audit_lines(harness.log)
    assert f"config={conffile}" in line
    assert "apiurl=https://api.suse.de" in line


def test_apiurl_environment_variable_is_logged(harness: Harness) -> None:
    harness.run("ls", env={"OSC_APIURL": "https://api.suse.de"})

    (line,) = audit_lines(harness.log)
    assert "apiurl=https://api.suse.de" in line


def test_apiurl_option_is_logged(harness: Harness) -> None:
    harness.run("-A", "https://api.example.com", "ls")

    (line,) = audit_lines(harness.log)
    assert "apiurl=https://api.example.com" in line


def test_global_option_values_do_not_hide_the_verb(harness: Harness) -> None:
    harness.run("--config", "/tmp/oscrc", "-A", "https://api.example.com", "rdelete", "prj")

    (line,) = audit_lines(harness.log)
    assert " kind=MUTATE " in line
    assert "config=/tmp/oscrc" in line


def test_the_working_directory_is_logged(harness: Harness) -> None:
    workdir = harness.root / "work" / "dir"
    workdir.mkdir(parents=True)

    harness.run("ls", workdir=workdir)

    (line,) = audit_lines(harness.log)
    assert f"cwd={workdir.resolve()}" in line
