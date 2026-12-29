"""Tests for slack-mcp-refresh: Slack session extraction and service restart."""

import asyncio
import io
import json
import pathlib
import sys
from types import SimpleNamespace
from typing import Self

import pytest


@pytest.fixture
def sut(load_script):
    return load_script("slack-mcp-refresh")


class FakeWebSocket:
    """Minimal async websocket double that replays queued server messages."""

    def __init__(self, messages: list[dict[str, object]]) -> None:
        """Store incoming messages and an empty send log."""
        self.messages = list(messages)
        self.sent: list[dict[str, object]] = []

    async def __aenter__(self) -> Self:
        """Enter the async context manager and return this socket."""
        return self

    async def __aexit__(self, *_args: object) -> bool:
        """Leave the async context manager without suppressing errors."""
        return False

    async def send(self, payload: str) -> None:
        """Record a sent JSON request."""
        self.sent.append(json.loads(payload))

    async def recv(self) -> str:
        """Return the next queued server message."""
        return json.dumps(self.messages.pop(0))


def test_log_prints_the_prefix(sut, capsys):
    sut.log("hello")
    assert capsys.readouterr().out == "[slack-mcp-refresh] hello\n"


def test_slack_alive_checks_the_flatpak_process(sut, mocker):
    run = mocker.patch.object(
        sut.subprocess, "run", side_effect=[SimpleNamespace(returncode=0), SimpleNamespace(returncode=1)]
    )
    assert sut.slack_alive() is True
    assert sut.slack_alive() is False
    run.assert_called_with(["pgrep", "-f", "/app/extra/slack"], capture_output=True)


def test_slack_stop_returns_once_the_process_is_gone(sut, mocker):
    mocker.patch.object(sut.subprocess, "run")
    mocker.patch.object(sut, "slack_alive", return_value=False)
    assert sut.slack_stop() is True


def test_slack_stop_gives_up_after_twenty_checks(sut, mocker):
    mocker.patch.object(sut.subprocess, "run")
    mocker.patch.object(sut, "slack_alive", return_value=True)
    sleep = mocker.patch.object(sut.time, "sleep")
    assert sut.slack_stop() is False
    assert sleep.call_count == 20


def test_slack_start_launches_flatpak_detached(sut, mocker):
    popen = mocker.patch.object(sut.subprocess, "Popen")
    sut.slack_start("--user-data-dir=/tmp/p", "--remote-debugging-port=9222")
    popen.assert_called_once_with(
        ["flatpak", "run", "com.slack.Slack", "--user-data-dir=/tmp/p", "--remote-debugging-port=9222"],
        stdout=sut.subprocess.DEVNULL,
        stderr=sut.subprocess.DEVNULL,
        start_new_session=True,
    )


def test_http_reads_json_from_the_cdp_port(sut, mocker):
    response = mocker.MagicMock()
    response.__enter__.return_value = io.BytesIO(b'{"ok": true}')
    urlopen = mocker.patch.object(sut.urllib.request, "urlopen", return_value=response)
    assert sut.http("/json/version") == {"ok": True}
    assert urlopen.call_args.args[0] == "http://127.0.0.1:9222/json/version"


def test_wait_cdp_returns_when_the_port_answers(sut, mocker):
    mocker.patch.object(sut.time, "time", side_effect=[0.0, 1.0])
    mocker.patch.object(sut, "http", return_value={"webSocketDebuggerUrl": "ws://x"})
    assert sut.wait_cdp() is True


def test_wait_cdp_times_out_after_connection_errors(sut, mocker):
    mocker.patch.object(sut.time, "time", side_effect=[0.0, 1.0, 200.0])
    mocker.patch.object(sut, "http", side_effect=OSError("closed"))
    sleep = mocker.patch.object(sut.time, "sleep")
    assert sut.wait_cdp(timeout=90) is False
    sleep.assert_called_once_with(1)


def test_cdp_sends_each_call_and_skips_unrelated_messages(sut, mocker):
    ws = FakeWebSocket([{"id": 99}, {"id": 1, "result": "a"}, {"id": 2, "result": "b"}])
    mocker.patch.dict(sys.modules, {"websockets": SimpleNamespace(connect=lambda *_a, **_k: ws)})
    calls = [("one", "MethodA", {}), ("two", "MethodB", {"key": 1})]
    out = asyncio.run(sut.cdp("wss://x", calls))
    assert out == {"one": {"id": 1, "result": "a"}, "two": {"id": 2, "result": "b"}}
    assert ws.sent == [
        {"id": 1, "method": "MethodA", "params": {}},
        {"id": 2, "method": "MethodB", "params": {"key": 1}},
    ]


def test_copy_profile_omits_runtime_caches_and_recreates_the_probe(sut, mocker, tmp_path):
    sut.PROBE_DIR = str(tmp_path / "probe")
    sut.PROBE = str(tmp_path / "probe" / "profile")
    sut.PROFILE_SRC = str(tmp_path / "source")
    rmtree = mocker.patch.object(sut.shutil, "rmtree")
    makedirs = mocker.patch.object(sut.os, "makedirs")
    run = mocker.patch.object(sut.subprocess, "run")
    sut.copy_profile()
    rmtree.assert_not_called()
    makedirs.assert_called_once_with(sut.PROBE, exist_ok=True)
    cmd = run.call_args.args[0]
    assert cmd[:2] == ["rsync", "-a"]
    assert "--exclude" in cmd
    assert cmd[-2:] == [sut.PROFILE_SRC + "/", sut.PROBE + "/"]
    assert run.call_args.kwargs == {"check": True}


def test_copy_profile_removes_an_old_probe_directory(sut, mocker, tmp_path):
    probe = tmp_path / "probe"
    probe.mkdir()
    sut.PROBE_DIR = str(probe)
    sut.PROBE = str(probe / "profile")
    sut.PROFILE_SRC = str(tmp_path / "source")
    rmtree = mocker.patch.object(sut.shutil, "rmtree")
    mocker.patch.object(sut.os, "makedirs")
    mocker.patch.object(sut.subprocess, "run")
    sut.copy_profile()
    rmtree.assert_called_once_with(sut.PROBE_DIR)


def test_extract_reads_team_tokens_and_the_d_cookie(sut, mocker):
    teams = {"T1": {"name": "team", "token": "token", "url": "https://team.slack.com"}}
    targets = [
        {"type": "page", "url": "about:blank"},
        {"type": "page", "url": "https://app.slack.com/client/T1/C1", "webSocketDebuggerUrl": "ws://page"},
    ]
    responses = {
        "/json/list": targets,
        "/json/version": {"webSocketDebuggerUrl": "ws://browser"},
    }
    mocker.patch.object(sut, "http", side_effect=lambda path: responses[path])
    cdp = mocker.patch.object(sut, "cdp")
    cdp.side_effect = [
        {"ls": {"result": {"result": {"value": json.dumps(teams)}}}},
        {
            "c": {
                "result": {
                    "cookies": [
                        {"name": "other", "domain": ".slack.com", "value": "x"},
                        {"name": "d", "domain": ".slack.com", "value": "cookie"},
                    ]
                }
            }
        },
    ]
    result_teams, cookie = sut.extract()
    assert result_teams == teams
    assert cookie == "cookie"


def test_extract_rejects_a_missing_slack_page(sut, mocker):
    mocker.patch.object(sut, "http", return_value=[{"type": "page", "url": "about:blank"}])
    with pytest.raises(RuntimeError, match=r"no slack\.com/client page"):
        sut.extract()


def test_extract_rejects_a_failed_local_storage_read(sut, mocker):
    page = {"type": "page", "url": "https://app.slack.com/client/T1/C1", "webSocketDebuggerUrl": "ws://page"}
    mocker.patch.object(sut, "http", return_value=[page])
    mocker.patch.object(sut, "cdp")
    sut.cdp.side_effect = [{"ls": {"result": {"result": {"value": "ERR denied"}}}}]
    with pytest.raises(RuntimeError, match="localStorage read failed"):
        sut.extract()


def test_extract_rejects_a_missing_d_cookie(sut, mocker):
    teams = {"T1": {"name": "team", "token": "token"}}
    responses = {
        "/json/list": [
            {"type": "page", "url": "https://app.slack.com/client/T1/C1", "webSocketDebuggerUrl": "ws://page"}
        ],
        "/json/version": {"webSocketDebuggerUrl": "ws://browser"},
    }
    mocker.patch.object(sut, "http", side_effect=lambda path: responses[path])
    cdp = mocker.patch.object(sut, "cdp")
    cdp.side_effect = [
        {"ls": {"result": {"result": {"value": json.dumps(teams)}}}},
        {"c": {"result": {"cookies": [{"name": "other", "domain": ".slack.com", "value": "x"}]}}},
    ]
    with pytest.raises(RuntimeError, match="no `d` cookie"):
        sut.extract()


def test_api_check_reports_auth_status(sut, mocker):
    urlopen = mocker.patch.object(sut.urllib.request, "urlopen", return_value=io.BytesIO(b'{"ok": true, "user": "u"}'))
    assert sut.api_check("token", "cookie") == {"ok": True, "user": "u"}
    request = urlopen.call_args.args[0]
    assert request.full_url == "https://slack.com/api/auth.test?token=token"
    assert request.get_header("Cookie") == "d=cookie"


def test_write_env_writes_private_files_and_defaults(sut, mocker, tmp_path):
    sut.ENV = str(tmp_path / "slack-mcp" / "env")
    sut.CRED = str(tmp_path / "slack-mcp" / "credentials.json")
    mocker.patch.object(sut.time, "strftime", return_value="2026-12-29T12:00:00+0100")
    teams = {"T1": {"name": "team", "token": "token"}}
    sut.write_env(teams, "cookie")
    env_lines = pathlib.Path(sut.ENV).read_text(encoding="utf-8").splitlines()
    assert "SLACK_MCP_XOXC_TOKEN=token" in env_lines
    assert "SLACK_MCP_XOXD_TOKEN=cookie" in env_lines
    assert "SLACK_MCP_HOST=127.0.0.1" in env_lines
    assert "SLACK_MCP_PORT=13080" in env_lines
    assert "SLACK_MCP_LOG_LEVEL=info" in env_lines
    assert oct(sut.os.stat(sut.ENV).st_mode & 0o777) == "0o600"
    assert oct(sut.os.stat(sut.CRED).st_mode & 0o777) == "0o600"
    cred = json.loads(pathlib.Path(sut.CRED).read_text(encoding="utf-8"))
    assert cred == {"teams": teams, "d_cookie": "cookie", "extracted": "2026-12-29T12:00:00+0100"}


def test_write_env_preserves_existing_settings_and_ignores_non_settings(sut, tmp_path):
    env = tmp_path / "env"
    env.write_text("# keep\n\nNOEQUALS\nSLACK_MCP_HOST=0.0.0.0\nSLACK_MCP_XOXC_TOKEN=old\n")
    sut.ENV = str(env)
    sut.CRED = str(tmp_path / "credentials.json")
    sut.write_env({"T1": {"token": "new"}}, "cookie")
    lines = env.read_text().splitlines()
    assert "SLACK_MCP_HOST=0.0.0.0" in lines
    assert "SLACK_MCP_XOXC_TOKEN=new" in lines
    assert "SLACK_MCP_PORT=13080" in lines


def test_main_refreshes_tokens_and_restarts_the_service(sut, mocker):
    mocker.patch.object(sut, "slack_stop", return_value=True)
    mocker.patch.object(sut, "copy_profile")
    slack_start = mocker.patch.object(sut, "slack_start")
    mocker.patch.object(sut, "wait_cdp", return_value=True)
    mocker.patch.object(sut.time, "sleep")
    mocker.patch.object(sut, "extract", return_value=({"T1": {"name": "team", "token": "token"}}, "cookie"))
    mocker.patch.object(sut, "api_check", return_value={"ok": True, "user": "u"})
    write_env = mocker.patch.object(sut, "write_env")
    run = mocker.patch.object(sut.subprocess, "run")
    mocker.patch.object(sut.shutil, "rmtree")
    mocker.patch.object(sut.sys, "argv", ["slack-mcp-refresh"])
    assert sut.main() == 0
    write_env.assert_called_once_with({"T1": {"name": "team", "token": "token"}}, "cookie")
    assert ["systemctl", "--user", "restart", "slack-mcp.service"] in [call.args[0] for call in run.call_args_list]
    assert slack_start.call_count == 2


def test_main_keeps_slack_running_after_refresh(sut, mocker):
    mocker.patch.object(sut, "slack_stop", return_value=False)
    mocker.patch.object(sut, "copy_profile")
    slack_start = mocker.patch.object(sut, "slack_start")
    mocker.patch.object(sut, "wait_cdp", return_value=True)
    mocker.patch.object(sut.time, "sleep")
    mocker.patch.object(sut, "extract", return_value=({"T1": {"name": "team", "token": "token"}}, "cookie"))
    mocker.patch.object(sut, "api_check", return_value={"ok": True, "user": "u"})
    mocker.patch.object(sut, "write_env")
    run = mocker.patch.object(sut.subprocess, "run")
    mocker.patch.object(sut.shutil, "rmtree")
    mocker.patch.object(sut.sys, "argv", ["slack-mcp-refresh", "--keep-running"])
    assert sut.main() == 0
    assert slack_start.call_count == 1
    assert ["systemctl", "--user", "restart", "slack-mcp.service"] in [call.args[0] for call in run.call_args_list]


def test_main_fails_when_cdp_never_opens(sut, mocker):
    mocker.patch.object(sut, "slack_stop", return_value=True)
    mocker.patch.object(sut, "copy_profile")
    mocker.patch.object(sut, "slack_start")
    mocker.patch.object(sut, "wait_cdp", return_value=False)
    mocker.patch.object(sut.time, "sleep")
    run = mocker.patch.object(sut.subprocess, "run")
    mocker.patch.object(sut.shutil, "rmtree")
    mocker.patch.object(sut.sys, "argv", ["slack-mcp-refresh"])
    assert sut.main() == 1
    assert all("systemctl" not in call.args[0] for call in run.call_args_list)


def test_main_fails_when_slack_rejects_the_tokens(sut, mocker):
    mocker.patch.object(sut, "slack_stop", return_value=True)
    mocker.patch.object(sut, "copy_profile")
    mocker.patch.object(sut, "slack_start")
    mocker.patch.object(sut, "wait_cdp", return_value=True)
    mocker.patch.object(sut.time, "sleep")
    mocker.patch.object(sut, "extract", return_value=({"T1": {"name": "team", "token": "token"}}, "cookie"))
    mocker.patch.object(sut, "api_check", return_value={"ok": False, "error": "invalid_auth"})
    write_env = mocker.patch.object(sut, "write_env")
    run = mocker.patch.object(sut.subprocess, "run")
    mocker.patch.object(sut.shutil, "rmtree")
    mocker.patch.object(sut.sys, "argv", ["slack-mcp-refresh", "--keep-running"])
    assert sut.main() == 1
    write_env.assert_not_called()
    assert all("systemctl" not in call.args[0] for call in run.call_args_list)
