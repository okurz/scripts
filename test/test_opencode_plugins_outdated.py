"""Tests for opencode-plugins-outdated: JSONC parsing and pinned version checks."""

import json
import subprocess

import pytest


@pytest.fixture
def sut(load_script):
    return load_script("opencode-plugins-outdated")


def test_strip_jsonc_removes_comments_and_trailing_commas(sut):
    text = """{
        // line comment
        "a": "x//y \\"quoted\\"",
        /* block
           comment */
        "b": [1, 2,],
    }"""
    assert json.loads(sut.strip_jsonc(text)) == {"a": 'x//y "quoted"', "b": [1, 2]}


def test_strip_jsonc_handles_line_comments_at_line_end_and_eof(sut):
    assert sut.strip_jsonc('{"a": 1 // end\r\n}') == '{"a": 1 \r\n}'
    assert sut.strip_jsonc('{"a": 1 // eof') == '{"a": 1 '


def test_strip_jsonc_handles_unclosed_block_comments(sut):
    assert sut.strip_jsonc('{"a": 1 /* never closed') == '{"a": 1 '


def test_strip_jsonc_keeps_non_trailing_commas_and_trailing_commas_at_eof(sut):
    assert sut.strip_jsonc('{"a": 1, "b": 2}') == '{"a": 1, "b": 2}'
    assert sut.strip_jsonc('{"a": 1,') == '{"a": 1,'


def test_strip_jsonc_handles_escaped_backslashes_and_unterminated_strings(sut):
    assert sut.strip_jsonc('{"a": "x\\\\", "b": 2}') == '{"a": "x\\\\", "b": 2}'
    assert sut.strip_jsonc('"x\\') == '"x\\'


@pytest.mark.parametrize(
    "spec",
    [None, "", ".hidden@1.0.0", "/tmp/pkg@1.0.0", "github:a/b@1.0.0", "file:x@1.0.0", "@scope", "pkg", "@scope/pkg"],
)
def test_split_spec_rejects_non_npm_or_unversioned_specs(sut, spec):
    assert sut.split_spec(spec) is None


def test_split_spec_parses_scoped_and_unscoped_versions(sut):
    assert sut.split_spec("pkg@1.2.3") == ("pkg", "1.2.3")
    assert sut.split_spec("@scope/pkg@1.2.3-beta.1") == ("@scope/pkg", "1.2.3-beta.1")
    assert sut.split_spec("pkg@latest") is None


def test_latest_version_returns_the_last_nonempty_stdout_line(sut, mocker):
    run = mocker.patch.object(
        sut.subprocess,
        "run",
        return_value=subprocess.CompletedProcess(["npm"], 0, "deprecated\n1.2.3\n", ""),
    )
    assert sut.latest_version("pkg") == "1.2.3"
    run.assert_called_once_with(
        [sut.NPM, "view", "pkg", "version"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_latest_version_rejects_npm_failures(sut, mocker):
    mocker.patch.object(sut.subprocess, "run", return_value=subprocess.CompletedProcess(["npm"], 1, "", "boom\n"))
    with pytest.raises(RuntimeError, match="npm view pkg failed: boom"):
        sut.latest_version("pkg")


def test_latest_version_rejects_empty_output(sut, mocker):
    mocker.patch.object(sut.subprocess, "run", return_value=subprocess.CompletedProcess(["npm"], 0, "", ""))
    with pytest.raises(RuntimeError, match="returned no version"):
        sut.latest_version("pkg")


def test_main_prints_only_outdated_pinned_plugins(sut, mocker, tmp_path, capsys):
    config = tmp_path / "opencode.jsonc"
    config.write_text(
        '{"plugins": [{"package": "alpha@1.0.0"}, "beta@2.0.0", "local-plugin", '
        '{"package": "../path"}, {"package": "longerpkg@3.0.0"}]}'
    )
    sut.CONFIG = config
    versions = {"alpha": "1.1.0", "beta": "2.0.0", "longerpkg": "3.1.0"}
    mocker.patch.object(sut, "latest_version", side_effect=versions.__getitem__)
    assert sut.main() == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines == [
        f"{'alpha':<9}  1.0.0 -> 1.1.0  https://www.npmjs.com/package/alpha/v/1.1.0",
        f"{'longerpkg':<9}  3.0.0 -> 3.1.0  https://www.npmjs.com/package/longerpkg/v/3.1.0",
    ]


def test_main_prints_nothing_when_all_pins_are_current(sut, mocker, tmp_path, capsys):
    config = tmp_path / "opencode.jsonc"
    config.write_text('{"plugins": ["beta@2.0.0"]}')
    sut.CONFIG = config
    mocker.patch.object(sut, "latest_version", return_value="2.0.0")
    assert sut.main() == 0
    assert not capsys.readouterr().out


def test_main_reports_unreadable_config(sut, tmp_path, capsys):
    sut.CONFIG = tmp_path / "missing.jsonc"
    assert sut.main() == 2
    assert "cannot read plugins from" in capsys.readouterr().err


def test_main_reports_version_lookup_failure(sut, mocker, tmp_path, capsys):
    config = tmp_path / "opencode.jsonc"
    config.write_text('{"plugins": ["alpha@1.0.0"]}')
    sut.CONFIG = config
    mocker.patch.object(sut, "latest_version", side_effect=RuntimeError("npm view failed"))
    assert sut.main() == 2
    assert "npm view failed" in capsys.readouterr().err
