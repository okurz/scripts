"""Tests for pi-review-bwrap: it hands its arguments to the argv builder unchanged."""

from pathlib import Path


def test_execs_the_builder_beside_the_wrapper(load_script, mocker):
    sut = load_script("pi-review-bwrap")
    mocker.patch.object(sut.shutil, "which", return_value="/usr/local/bin/review-sandbox-argv")
    execv = mocker.patch.object(sut.os, "execv")
    assert sut.main(["--out", "/tmp/out", "--", "pi", "-p", "x"]) == 0
    execv.assert_called_once_with(
        "/usr/local/bin/review-sandbox-argv",
        ["/usr/local/bin/review-sandbox-argv", "--out", "/tmp/out", "--", "pi", "-p", "x"],
    )


def test_falls_back_to_the_sibling_builder(load_script, mocker):
    sut = load_script("pi-review-bwrap")
    mocker.patch.object(sut.shutil, "which", return_value=None)
    assert sut.sandbox_argv_tool() == str(Path(sut.__file__).resolve().parent / "review-sandbox-argv")


def test_reads_sys_argv_when_none_is_passed(load_script, mocker, monkeypatch):
    sut = load_script("pi-review-bwrap")
    mocker.patch.object(sut.shutil, "which", return_value="/tool")
    execv = mocker.patch.object(sut.os, "execv")
    monkeypatch.setattr(sut.sys, "argv", ["pi-review-bwrap", "--", "pi"])
    assert sut.main() == 0
    execv.assert_called_once_with("/tool", ["/tool", "--", "pi"])
