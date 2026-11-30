"""Minimal Gitea REST client shared by the scripts that read and write src.opensuse.org.

These are the parts every such script needs identically: token-file loading, the paginated issue
search, throttle detection and request wrappers that retry a throttled reply with exponential
backoff and return decoded JSON or plain text.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

import typer

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    import httpx

BASE_BACKOFF_S = 2.0
MAX_RETRIES = 5
REQUEST_TIMEOUT_S = 30.0
PAGE_SIZE = 100
SEARCH_PATH = "/api/v1/repos/issues/search"
HTTP_BAD_REQUEST = 400
HTTP_NOT_FOUND = 404
HTTP_GONE = 410
MAX_ERROR_BODY = 140
THROTTLE_STATUSES = frozenset({403, 429, 502, 503})
SKIPPABLE_STATUSES = frozenset({HTTP_NOT_FOUND, HTTP_GONE})


class APIError(Exception):
    """Raised when the Gitea API returns an error or stays throttled."""


def load_token(path: Path) -> str:
    """Read the API token from a file, exiting with a message when missing or empty."""
    if not path.is_file():
        typer.echo(f"error: token file not found: {path}", err=True)
        raise typer.Exit(code=2)
    token = path.read_text(encoding="utf-8").strip()
    if not token:
        typer.echo(f"error: token file is empty: {path}", err=True)
        raise typer.Exit(code=2)
    return token


def is_throttled(response: httpx.Response) -> bool:
    """Return whether the response is a throttle status or a non-JSON reply to retry."""
    if response.status_code in THROTTLE_STATUSES:
        return True
    return "application/json" not in response.headers.get("content-type", "")


def is_status_throttled(response: httpx.Response) -> bool:
    """Return whether a plain-text endpoint is throttled; its reply is never JSON."""
    return response.status_code in THROTTLE_STATUSES


def _raw(
    client: httpx.Client,
    method: str,
    path: str,
    body: dict[str, Any] | None,
    throttled: Callable[[httpx.Response], bool],
) -> httpx.Response:
    """Issue a request, retrying with exponential backoff while throttled holds."""
    for attempt in range(MAX_RETRIES):
        if attempt:
            time.sleep(BASE_BACKOFF_S * (2 ** (attempt - 1)))
        response = client.request(method, path, json=body)
        if not throttled(response):
            return response
    msg = f"{method} {path}: still throttled after {MAX_RETRIES} attempts"
    raise APIError(msg)


def error_message(method: str, path: str, response: httpx.Response) -> str:
    """Return the API error for a failed response, with a clipped body."""
    return f"{method} {path} -> {response.status_code}: {response.text[:MAX_ERROR_BODY]}"


def request(
    client: httpx.Client,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
) -> tuple[int, Any]:
    """Issue a JSON request, retrying with exponential backoff on throttling."""
    response = _raw(client, method, path, body, is_throttled)
    if response.status_code in SKIPPABLE_STATUSES:
        return response.status_code, None
    if response.status_code >= HTTP_BAD_REQUEST:
        raise APIError(error_message(method, path, response))
    return response.status_code, response.json() if response.content else None


def request_text(client: httpx.Client, method: str, path: str) -> str:
    """Issue a request whose body is plain text, retrying with exponential backoff on throttling."""
    response = _raw(client, method, path, None, is_status_throttled)
    if response.status_code >= HTTP_BAD_REQUEST:
        raise APIError(error_message(method, path, response))
    return response.text


def search_issues(client: httpx.Client, query: str) -> list[dict[str, Any]]:
    """Return every issue-search item for query, following pagination."""
    items: list[dict[str, Any]] = []
    page = 1
    while True:
        _, payload = request(client, "GET", f"{SEARCH_PATH}?{query}&limit={PAGE_SIZE}&page={page}")
        batch = payload if isinstance(payload, list) else payload.get("data", [])
        items.extend(batch)
        if len(batch) < PAGE_SIZE:
            return items
        page += 1
