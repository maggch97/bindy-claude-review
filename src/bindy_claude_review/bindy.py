"""Minimal Bindy REST client (open API v1) bound to one pull request, standard library only."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Optional

Transport = Callable[[str, str, "dict[str, str]", Optional[bytes]], "tuple[int, bytes]"]


class BindyError(RuntimeError):
    def __init__(self, status: int, method: str, path: str, body: str):
        what = f"returned HTTP {status}" if status else "got no response"
        super().__init__(f"Bindy API {method} {path} {what}: {_error_text(body)[:300]}")
        self.status = status


class HeadMoved(RuntimeError):
    """The pull request head is no longer the commit a review was written for."""


def _error_text(body: str) -> str:
    """Bindy answers errors as {"error": {"code", "message"}}; anything else is shown as is."""
    try:
        error = json.loads(body).get("error")
    except (ValueError, AttributeError):
        return body
    if not isinstance(error, dict):
        return body
    return f"{error.get('code', '')}: {error.get('message', '')}".strip(": ")


REQUEST_TIMEOUT_S = 120
RETRY_DELAYS_S = (3, 10)  # reads only: 3 attempts in total
RETRYABLE_STATUS = {502, 503, 504}
COMMENTS_PAGE = 200  # the server's maximum page size
MAX_PAGES = 50
MAX_REVIEW_COMMENTS = 200  # the server's limit of line comments in one review


def _urllib_transport(method: str, url: str, headers: dict[str, str], data: bytes | None) -> tuple[int, bytes]:
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_S) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


def normalize_pull(data: dict[str, Any]) -> dict[str, Any]:
    """Shape a Bindy pull request like the event payload's ``pull_request`` object.

    Workflow events carry the GitHub shape (head/base refs, body, html_url), so the
    rest of the action reads one shape whether the data came from the event or the API.
    """
    return {
        "id": data.get("id", ""),
        "repo_id": data.get("repoId") or "",
        "number": data.get("number"),
        "title": data.get("title") or "",
        "body": data.get("description") or "",
        "state": data.get("state") or "",
        "draft": bool(data.get("draft")),
        "html_url": data.get("url") or "",
        "head": {"ref": data.get("source") or "", "sha": data.get("head") or ""},
        "base": {"ref": data.get("target") or "", "sha": data.get("base") or ""},
    }


class Bindy:
    def __init__(self, server_url: str, token: str, pull_id: str, transport: Transport | None = None,
                 sleep: Callable[[float], None] = time.sleep):
        self.api = server_url.rstrip("/") + "/api/v1"
        self.pull_id = pull_id
        self._token = token
        self._transport = transport or _urllib_transport
        self._sleep = sleep

    # ── plumbing ──────────────────────────────────────────────────────

    def _send(self, method: str, path: str, headers: dict[str, str], data: bytes | None) -> tuple[int, bytes]:
        """Reads are retried on timeouts and gateway errors; writes never (no double posts)."""
        attempts = 1 + (len(RETRY_DELAYS_S) if method == "GET" else 0)
        for attempt in range(attempts):
            try:
                status, payload = self._transport(method, self.api + path, headers, data)
            except (OSError, urllib.error.URLError) as error:  # timeouts, resets, DNS
                if attempt + 1 >= attempts:
                    raise BindyError(0, method, path, f"request failed after {attempts} attempt(s): {error}") from error
            else:
                if status not in RETRYABLE_STATUS or attempt + 1 >= attempts:
                    return status, payload
            delay = RETRY_DELAYS_S[attempt]
            print(f"Bindy {method} {path} did not answer in time; retrying in {delay}s", flush=True)
            self._sleep(delay)
        raise AssertionError("unreachable")

    def _request(self, method: str, path: str, body: Any = None) -> Any:
        headers = {"Authorization": f"Bearer {self._token}", "Accept": "application/json"}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")
        status, payload = self._send(method, path, headers, data)
        if status < 200 or status >= 300:
            raise BindyError(status, method, path, payload.decode("utf-8", "replace"))
        if not payload:
            return None
        return json.loads(payload.decode("utf-8"))

    @property
    def _pull(self) -> str:
        return f"/pulls/{urllib.parse.quote(self.pull_id, safe='')}"

    def _comment(self, comment_id: str) -> str:
        return f"{self._pull}/comments/{urllib.parse.quote(str(comment_id), safe='')}"

    # ── calls ─────────────────────────────────────────────────────────

    def current_user(self) -> dict[str, Any]:
        """The token's member: {"id", "name"}."""
        return self._request("GET", "/me")

    def pull(self) -> dict[str, Any]:
        return normalize_pull(self._request("GET", self._pull))

    def diff(self) -> dict[str, Any]:
        """{"base", "head", "diff" (unified text, merge base → head), "truncated"?}."""
        return self._request("GET", f"{self._pull}/diff")

    def comments(self) -> list[dict[str, Any]]:
        """Every comment on the pull request, oldest first: conversation, reviews and line comments."""
        items: list[dict[str, Any]] = []
        cursor = ""
        for _ in range(MAX_PAGES):
            query = f"limit={COMMENTS_PAGE}" + (f"&cursor={urllib.parse.quote(cursor, safe='')}" if cursor else "")
            page = self._request("GET", f"{self._pull}/comments?{query}") or {}
            items.extend(page.get("comments") or [])
            cursor = page.get("nextCursor") or ""
            if not cursor:
                break
        return items

    def create_comment(self, body: str) -> dict[str, Any]:
        return self._request("POST", f"{self._pull}/comments", {"body": body})

    def edit_comment(self, comment_id: str, body: str) -> dict[str, Any]:
        return self._request("PATCH", self._comment(comment_id), {"body": body})

    def resolve_comment(self, comment_id: str) -> dict[str, Any]:
        return self._request("POST", self._comment(comment_id) + "/resolve")

    def create_review(self, head_sha: str, body: str, comments: list[dict[str, Any]]) -> dict[str, Any]:
        """A comment-only review with line comments, refused when the pull request head moved."""
        try:
            return self._request(
                "POST", f"{self._pull}/reviews",
                {"verdict": "comment", "head": head_sha, "body": body, "comments": comments},
            )
        except BindyError as error:
            if error.status != 409:
                raise
            raise HeadMoved(str(error)) from None

    def set_repo_secret(self, repo_id: str, name: str, value: str) -> None:
        """Create or replace a repository secret (open API repos.setSecret; the member must manage the repository).

        Write-only: Bindy has no API to read a secret back. The error never echoes the
        response body, which could quote the value.
        """
        path = f"/repositories/{urllib.parse.quote(repo_id, safe='')}/secrets/{urllib.parse.quote(name, safe='')}"
        try:
            self._request("PUT", path, {"value": value})
        except BindyError as error:
            raise RuntimeError(
                f"Codex secret write-back failed (HTTP {error.status}); the token needs repos.setSecret and the member "
                "must manage the repository. Stop jobs using this login and reseed it with codex login"
            ) from None
