"""Tests for slack-post-file: token loading, channel resolution and uploads."""

import io
import json
import urllib.error
from email.message import Message
from pathlib import Path
from typing import Self

import pytest

TARGET = Path(__file__).resolve().parent.parent / "slack-post-file"


class FakeResponse:
    """Context-managed response double with a configurable HTTP status."""

    def __init__(self, status: int = 200) -> None:
        """Record the HTTP status returned by the response."""
        self.status = status

    def __enter__(self) -> Self:
        """Enter the context manager and return this response."""
        return self

    def __exit__(self, *_args: object) -> bool:
        """Leave the context manager without suppressing errors."""
        return False


@pytest.fixture
def sut(load_script):
    if not TARGET.exists():
        pytest.skip("slack-post-file symlink target is not present")
    return load_script("slack-post-file")


def test_load_tokens_reads_the_env_file(sut, tmp_path):
    env = tmp_path / "env"
    env.write_text("\n# comment\nNOEQUALS\nSLACK_MCP_XOXC_TOKEN=token-c\nSLACK_MCP_XOXD_TOKEN=cookie-d\n")
    sut.ENV = str(env)
    assert sut.load_tokens() == ("token-c", "cookie-d")


def test_load_tokens_exits_when_a_token_is_missing(sut, tmp_path):
    env = tmp_path / "env"
    env.write_text("SLACK_MCP_XOXC_TOKEN=only\n")
    sut.ENV = str(env)
    with pytest.raises(SystemExit, match="tokens missing"):
        sut.load_tokens()


def test_api_sends_form_params_and_auth_headers(sut, mocker):
    urlopen = mocker.patch.object(sut.urllib.request, "urlopen", return_value=io.BytesIO(b'{"ok": true, "value": 1}'))
    result = sut.Slack("token", "cookie").api("chat.test", foo="bar")
    assert result == {"ok": True, "value": 1}
    request = urlopen.call_args.args[0]
    assert request.full_url == "https://slack.com/api/chat.test"
    assert request.data == b"foo=bar"
    assert request.get_header("Authorization") == "Bearer token"
    assert request.get_header("Cookie") == "d=cookie"


def test_api_sends_explicit_raw_data(sut, mocker):
    urlopen = mocker.patch.object(sut.urllib.request, "urlopen", return_value=io.BytesIO(b'{"ok": true}'))
    sut.Slack("token", "cookie").api("upload", data=b"raw-data")
    assert urlopen.call_args.args[0].data == b"raw-data"


def test_api_exits_on_invalid_auth(sut, mocker):
    error = urllib.error.HTTPError(
        "https://slack.com/api/x", 401, "bad", Message(), io.BytesIO(b'{"ok": false, "error": "invalid_auth"}')
    )
    mocker.patch.object(sut.urllib.request, "urlopen", side_effect=error)
    with pytest.raises(SystemExit, match="invalid_auth"):
        sut.Slack("token", "cookie").api("x")


def test_api_exits_on_other_slack_errors(sut, mocker):
    error = urllib.error.HTTPError(
        "https://slack.com/api/x", 400, "bad", Message(), io.BytesIO(b'{"ok": false, "error": "boom"}')
    )
    mocker.patch.object(sut.urllib.request, "urlopen", side_effect=error)
    with pytest.raises(SystemExit, match="x failed: boom"):
        sut.Slack("token", "cookie").api("x")


def test_api_exits_with_unknown_error_when_slack_omits_one(sut, mocker):
    mocker.patch.object(sut.urllib.request, "urlopen", return_value=io.BytesIO(b'{"ok": false}'))
    with pytest.raises(SystemExit, match="unknown_error"):
        sut.Slack("token", "cookie").api("x")


def test_paginate_follows_the_next_cursor(sut, mocker):
    slack = sut.Slack("token", "cookie")
    api = mocker.patch.object(
        slack,
        "api",
        side_effect=[
            {"items": [1], "response_metadata": {"next_cursor": "cursor-1"}},
            {"items": [2]},
        ],
    )
    assert list(slack.paginate("method", "items", limit="5")) == [1, 2]
    assert api.call_args_list[0].kwargs == {"limit": "5"}
    assert api.call_args_list[1].kwargs == {"limit": "5", "cursor": "cursor-1"}


def test_users_cache_finds_a_cache_file(sut, tmp_path):
    (tmp_path / "123_users_cache.json").write_text("[]")
    (tmp_path / "other.json").write_text("[]")
    sut.USER_CACHE = str(tmp_path)
    assert sut._users_cache() == "123_users_cache.json"


def test_users_cache_returns_none_without_a_matching_file(sut, tmp_path):
    (tmp_path / "other.json").write_text("[]")
    sut.USER_CACHE = str(tmp_path)
    assert sut._users_cache() is None


def test_users_cache_returns_none_when_the_directory_is_missing(sut, tmp_path):
    sut.USER_CACHE = str(tmp_path / "missing")
    assert sut._users_cache() is None


def test_resolve_channel_accepts_an_id_verbatim(sut):
    assert sut.Slack("token", "cookie").resolve_channel("C12345678") == "C12345678"


def test_resolve_channel_resolves_a_user_from_the_cache(sut, mocker, tmp_path):
    users = [
        {"id": "U1", "name": "SomeUser"},
        {"id": "U2", "name": "other", "profile": {"display_name": "Other"}},
    ]
    (tmp_path / "123_users_cache.json").write_text(json.dumps(users))
    sut.USER_CACHE = str(tmp_path)
    slack = sut.Slack("token", "cookie")
    api = mocker.patch.object(slack, "api", return_value={"channel": {"id": "D1"}})
    assert slack.resolve_channel("@someuser") == "D1"
    api.assert_called_once_with("conversations.open", users="U1")


def test_resolve_channel_falls_back_to_the_users_api(sut, mocker, tmp_path):
    (tmp_path / "123_users_cache.json").write_text(json.dumps([{"id": "U0", "name": "nobody"}]))
    sut.USER_CACHE = str(tmp_path)
    slack = sut.Slack("token", "cookie")

    def api(method: str, **_kwargs: object) -> dict[str, object]:
        if method == "users.list":
            return {"members": [{"id": "U9", "real_name": "Target User"}]}
        return {"channel": {"id": "D9"}}

    api_mock = mocker.patch.object(slack, "api", side_effect=api)
    assert slack.resolve_channel("@Target User") == "D9"
    assert [call.args[0] for call in api_mock.call_args_list] == ["users.list", "conversations.open"]


def test_resolve_channel_exits_when_no_user_matches(sut, mocker, tmp_path):
    sut.USER_CACHE = str(tmp_path / "missing")
    slack = sut.Slack("token", "cookie")
    mocker.patch.object(slack, "api", return_value={"members": [{"id": "U1", "name": "someone"}]})
    with pytest.raises(SystemExit, match="no user matches"):
        slack.resolve_channel("@ghost")


def test_resolve_channel_finds_a_named_channel(sut, mocker):
    slack = sut.Slack("token", "cookie")
    api = mocker.patch.object(
        slack,
        "api",
        return_value={"channels": [{"id": "C1", "name": "other"}, {"id": "C2", "name": "General"}]},
    )
    assert slack.resolve_channel("#general") == "C2"
    api.assert_called_once_with("conversations.list", types="public_channel,private_channel", limit="1000")


def test_resolve_channel_exits_when_no_channel_matches(sut, mocker):
    slack = sut.Slack("token", "cookie")
    mocker.patch.object(slack, "api", return_value={"channels": []})
    with pytest.raises(SystemExit, match="no channel matches"):
        slack.resolve_channel("#missing")


def test_resolve_channel_rejects_an_unrecognized_argument(sut):
    with pytest.raises(SystemExit, match="neither an ID"):
        sut.Slack("token", "cookie").resolve_channel("plain")


def test_main_uploads_files_with_comment_and_thread(sut, mocker, tmp_path, capsys):
    shot = tmp_path / "shot.png"
    shot.write_bytes(b"png")
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"mp4")
    slack = mocker.MagicMock()
    slack.resolve_channel.return_value = "C12345678"
    slack.api.side_effect = [
        {"upload_url": "https://upload/1", "file_id": "F1"},
        {"upload_url": "https://upload/2", "file_id": "F2"},
        {
            "files": [
                {"id": "F1", "permalink": "https://p/1"},
                {"id": "F2", "title": "clip.mp4"},
                {"id": "F3", "name": "name3"},
                {"id": "F4"},
            ]
        },
    ]
    mocker.patch.object(sut, "Slack", return_value=slack)
    mocker.patch.object(sut, "load_tokens", return_value=("token", "cookie"))
    urlopen = mocker.patch.object(
        sut.urllib.request,
        "urlopen",
        side_effect=[FakeResponse(), FakeResponse()],
    )
    mocker.patch.object(
        sut.sys,
        "argv",
        ["slack-post-file", "--comment", "hello", "--thread-ts", "111.222", "C12345678", str(shot), str(clip)],
    )
    sut.main()
    assert slack.api.call_args_list[0].args == ("files.getUploadURLExternal",)
    assert slack.api.call_args_list[0].kwargs == {"filename": "shot.png", "length": "3"}
    assert slack.api.call_args_list[1].kwargs == {"filename": "clip.mp4", "length": "3"}
    complete = slack.api.call_args_list[2]
    assert complete.args == ("files.completeUploadExternal",)
    assert json.loads(complete.kwargs["files"]) == [
        {"id": "F1", "title": "shot.png"},
        {"id": "F2", "title": "clip.mp4"},
    ]
    assert complete.kwargs["channel_id"] == "C12345678"
    assert complete.kwargs["initial_comment"] == "hello"
    assert complete.kwargs["thread_ts"] == "111.222"
    assert [call.args[0].data for call in urlopen.call_args_list] == [b"png", b"mp4"]
    output = capsys.readouterr().out
    assert "F1  https://p/1" in output
    assert "F2  clip.mp4" in output
    assert "F3  name3" in output
    assert "F4  None" in output


def test_main_omits_empty_comment_and_thread_options(sut, mocker, tmp_path, capsys):
    shot = tmp_path / "shot.png"
    shot.write_bytes(b"png")
    slack = mocker.MagicMock()
    slack.resolve_channel.return_value = "C12345678"
    slack.api.side_effect = [
        {"upload_url": "https://upload/1", "file_id": "F1"},
        {"files": []},
    ]
    mocker.patch.object(sut, "Slack", return_value=slack)
    mocker.patch.object(sut, "load_tokens", return_value=("token", "cookie"))
    mocker.patch.object(sut.urllib.request, "urlopen", return_value=FakeResponse())
    mocker.patch.object(sut.sys, "argv", ["slack-post-file", "C12345678", str(shot)])
    sut.main()
    complete = slack.api.call_args_list[1]
    assert "initial_comment" not in complete.kwargs
    assert "thread_ts" not in complete.kwargs
    assert not capsys.readouterr().out


def test_main_rejects_a_missing_file(sut, mocker, tmp_path):
    slack = mocker.MagicMock()
    slack.resolve_channel.return_value = "C12345678"
    mocker.patch.object(sut, "Slack", return_value=slack)
    mocker.patch.object(sut, "load_tokens", return_value=("token", "cookie"))
    mocker.patch.object(sut.sys, "argv", ["slack-post-file", "C12345678", str(tmp_path / "missing.png")])
    with pytest.raises(SystemExit, match="not a file"):
        sut.main()


def test_main_rejects_an_empty_file(sut, mocker, tmp_path):
    empty = tmp_path / "empty.png"
    empty.write_bytes(b"")
    slack = mocker.MagicMock()
    slack.resolve_channel.return_value = "C12345678"
    mocker.patch.object(sut, "Slack", return_value=slack)
    mocker.patch.object(sut, "load_tokens", return_value=("token", "cookie"))
    mocker.patch.object(sut.sys, "argv", ["slack-post-file", "C12345678", str(empty)])
    with pytest.raises(SystemExit, match="empty file"):
        sut.main()


def test_main_rejects_a_failed_upload(sut, mocker, tmp_path):
    shot = tmp_path / "shot.png"
    shot.write_bytes(b"png")
    slack = mocker.MagicMock()
    slack.resolve_channel.return_value = "C12345678"
    slack.api.return_value = {"upload_url": "https://upload/1", "file_id": "F1"}
    mocker.patch.object(sut, "Slack", return_value=slack)
    mocker.patch.object(sut, "load_tokens", return_value=("token", "cookie"))
    mocker.patch.object(sut.urllib.request, "urlopen", return_value=FakeResponse(500))
    mocker.patch.object(sut.sys, "argv", ["slack-post-file", "C12345678", str(shot)])
    with pytest.raises(SystemExit, match="HTTP 500"):
        sut.main()
