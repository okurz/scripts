"""Tests for gitea_client: token loading, throttle detection, the request wrappers and the search."""

from typing import Any, cast
from unittest.mock import MagicMock

import httpx
import pytest

import gitea_client


def make_response(status_code: int, *, json_body: Any = None, content_type: str = "application/json") -> httpx.Response:
    response = MagicMock()
    response.status_code = status_code
    response.headers = {"content-type": content_type}
    response.json.return_value = json_body
    response.text = json_body if isinstance(json_body, str) else ""
    response.content = json_body is not None
    return cast("httpx.Response", response)


def test_load_token_rejects_a_missing_file(tmp_path, capsys):
    with pytest.raises(gitea_client.typer.Exit) as excinfo:
        gitea_client.load_token(tmp_path / "absent")

    assert excinfo.value.exit_code == 2
    assert "error: token file not found" in capsys.readouterr().err


def test_load_token_rejects_an_empty_file(tmp_path, capsys):
    token_file = tmp_path / "token"
    token_file.write_text("  \n")

    with pytest.raises(gitea_client.typer.Exit) as excinfo:
        gitea_client.load_token(token_file)

    assert excinfo.value.exit_code == 2
    assert "error: token file is empty" in capsys.readouterr().err


def test_load_token_returns_the_stripped_token(tmp_path):
    token_file = tmp_path / "token"
    token_file.write_text(" s3cret\n")

    assert gitea_client.load_token(token_file) == "s3cret"


@pytest.mark.parametrize("status", sorted(gitea_client.THROTTLE_STATUSES))
def test_is_throttled_for_every_throttle_status(status):
    assert gitea_client.is_throttled(make_response(status)) is True


def test_is_throttled_for_a_non_json_reply():
    assert gitea_client.is_throttled(make_response(200, json_body={}, content_type="text/html")) is True


def test_is_throttled_is_false_for_a_json_reply():
    assert gitea_client.is_throttled(make_response(200, json_body={})) is False


def test_request_sleeps_with_exponential_backoff_then_returns(mocker):
    client = MagicMock()
    client.request.side_effect = [make_response(429), make_response(503), make_response(200, json_body={"ok": True})]
    clock = mocker.Mock()
    mocker.patch.object(gitea_client, "time", clock)

    assert gitea_client.request(client, "GET", "/api/v1/user") == (200, {"ok": True})
    assert [entry.args[0] for entry in clock.sleep.call_args_list] == [2.0, 4.0]


def test_request_returns_none_without_a_body():
    client = MagicMock()
    client.request.return_value = make_response(204)

    assert gitea_client.request(client, "DELETE", "/x") == (204, None)


def test_request_returns_none_for_a_skippable_status():
    client = MagicMock()
    client.request.return_value = make_response(404, json_body={"message": "Not Found"})

    assert gitea_client.request(client, "DELETE", "/x") == (404, None)


def test_request_raises_with_the_body_for_a_bad_request():
    client = MagicMock()
    client.request.return_value = make_response(422, json_body={"message": "reviewer not requested"})

    with pytest.raises(gitea_client.APIError, match="DELETE /x -> 422"):
        gitea_client.request(client, "DELETE", "/x")


def test_request_raises_when_every_attempt_is_throttled(mocker):
    client = MagicMock()
    client.request.return_value = make_response(429)
    mocker.patch.object(gitea_client, "time", mocker.Mock())

    with pytest.raises(gitea_client.APIError, match=f"still throttled after {gitea_client.MAX_RETRIES} attempts"):
        gitea_client.request(client, "GET", "/x")

    assert client.request.call_count == gitea_client.MAX_RETRIES


def test_request_text_returns_the_body_of_a_plain_text_reply():
    client = MagicMock()
    client.request.return_value = make_response(200, json_body="diff --git a/x b/x", content_type="text/plain")

    assert gitea_client.request_text(client, "GET", "/x.diff") == "diff --git a/x b/x"
    assert client.request.call_args.kwargs["json"] is None


def test_request_text_retries_a_throttle_status(mocker):
    client = MagicMock()
    client.request.side_effect = [
        make_response(503, content_type="text/plain"),
        make_response(200, json_body="a diff", content_type="text/plain"),
    ]
    mocker.patch.object(gitea_client, "time", mocker.Mock())

    assert gitea_client.request_text(client, "GET", "/x.diff") == "a diff"
    assert client.request.call_count == 2


def test_request_text_raises_for_a_missing_diff():
    client = MagicMock()
    client.request.return_value = make_response(404, json_body={"message": "Not Found"})

    with pytest.raises(gitea_client.APIError, match=r"GET /x.diff -> 404"):
        gitea_client.request_text(client, "GET", "/x.diff")


def test_search_issues_follows_pagination(mocker):
    full_page = [{"number": n} for n in range(gitea_client.PAGE_SIZE)]
    tail_page = [{"number": 100}]
    request = mocker.patch.object(gitea_client, "request", side_effect=[(200, full_page), (200, {"data": tail_page})])

    items = gitea_client.search_issues(MagicMock(), "type=pulls")

    assert len(items) == gitea_client.PAGE_SIZE + 1
    assert items[-1] == {"number": 100}
    assert request.call_args_list[0].args[2] == (
        f"{gitea_client.SEARCH_PATH}?type=pulls&limit={gitea_client.PAGE_SIZE}&page=1"
    )
    assert request.call_args_list[1].args[2].endswith("&page=2")
