"""Minimal Gitea REST client shared by the scripts that read and write src.opensuse.org.

These are the parts every such script needs identically: token-file loading, throttle detection and
a request wrapper that retries a throttled or non-JSON reply with exponential backoff and returns
decoded JSON.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

import typer

if TYPE_CHECKING:
    from pathlib import Path

    import httpx

BASE_BACKOFF_S = 2.0
MAX_RETRIES = 5
REQUEST_TIMEOUT_S = 30.0
PAGE_SIZE = 100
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


def request(
    client: httpx.Client,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
) -> tuple[int, Any]:
    """Issue a request, retrying with exponential backoff on throttling."""
    for attempt in range(MAX_RETRIES):
        if attempt:
            time.sleep(BASE_BACKOFF_S * (2 ** (attempt - 1)))
        response = client.request(method, path, json=body)
        if is_throttled(response):
            continue
        if response.status_code in SKIPPABLE_STATUSES:
            return response.status_code, None
        if response.status_code >= HTTP_BAD_REQUEST:
            msg = f"{method} {path} -> {response.status_code}: {response.text[:MAX_ERROR_BODY]}"
            raise APIError(msg)
        return response.status_code, response.json() if response.content else None
    msg = f"{method} {path}: still throttled after {MAX_RETRIES} attempts"
    raise APIError(msg)
