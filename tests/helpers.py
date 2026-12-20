"""Fake Bindy server for tests: routes open API calls to an in-memory pull request."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bindy_claude_review.bindy import Bindy  # noqa: E402

DIFF = """\
diff --git a/src/app.py b/src/app.py
index 1111111..2222222 100644
--- a/src/app.py
+++ b/src/app.py
@@ -1,4 +1,5 @@
 import os
-x = 1
+x = 2
+y = 3

 def main():
diff --git a/docs/old.md b/docs/old.md
deleted file mode 100644
--- a/docs/old.md
+++ /dev/null
@@ -1,2 +0,0 @@
-# Old
-text
"""

PULL_ID = "pr_7"
BOT = {"id": "usr_bot", "name": "Claude"}
# Bindy marks a pull request as a draft when its title starts with WIP: or [WIP].
WIP_RE = re.compile(r"^\s*(wip:|\[wip\])", re.I)


def error(status: int, code: str, message: str) -> tuple[int, bytes]:
    return status, json.dumps({"error": {"code": code, "message": message}}).encode()


class FakeBindy:
    def __init__(self, page_size: int = 3):
        self.bot = dict(BOT)
        self.pull = {
            "id": PULL_ID, "number": 7, "url": "https://bindy.example.com/a/pr_7", "repoId": "rep_1",
            "title": "Add feature", "description": "Implements it", "state": "open",
            "source": "feature", "target": "main", "head": "abcdef1234567890", "base": "0000000base00000",
            "version": 1, "author": {"id": "usr_alice", "name": "alice", "email": "alice@example.com"},
            "createdAt": "2026-12-01T00:00:00Z", "canEdit": True,
        }
        self.diff = DIFF
        self.comments: list[dict] = []  # every comment of the pull request, oldest first
        self.reviews: list[dict] = []  # {"head", "body", "comments"} per review, for assertions
        self.calls: list[tuple[str, str, object]] = []
        self.page_size = page_size  # small, so paging through comments is always exercised
        self.next_id = 0x100
        self.tokens = {"secret-token"}
        self.secret_writes: list[tuple[str, str, str, str]] = []  # (token, repo, name, value)
        self.secret_status = 204

    def add_comment(self, author: dict, body: str, **extra) -> dict:
        self.next_id += 1
        comment = {"id": f"dsp_{self.next_id:04x}", "author": dict(author, email=""), "body": body,
                   "createdAt": "2026-12-01T00:00:00Z", **extra}
        self.comments.append(comment)
        return comment

    def comment(self, comment_id: str) -> dict | None:
        return next((c for c in self.comments if c["id"] == comment_id), None)

    def line_comments(self) -> list[dict]:
        return [c for c in self.comments if c.get("anchor")]

    def conversation(self) -> list[dict]:
        return [c for c in self.comments if not c.get("anchor")]

    def transport(self, method: str, url: str, headers: dict, data: bytes | None):
        token = headers["Authorization"].removeprefix("Bearer ")
        assert token in self.tokens, headers["Authorization"]
        path = url.split("/api/v1", 1)[1]
        body = json.loads(data) if data else None
        self.calls.append((method, path, body))
        p, _, query = path.partition("?")
        params = dict(part.split("=", 1) for part in query.split("&") if part)
        if p == "/me" and method == "GET":
            return 200, json.dumps(self.bot).encode()
        m = re.fullmatch(r"/repositories/([^/]+)/secrets/([^/]+)", p)
        if m and method == "PUT":
            assert set(body) == {"value"}, body
            if self.secret_status != 204:
                # Echo the value like a careless server would: the client must not print it.
                return error(self.secret_status, "forbidden", "cannot set " + body["value"])
            self.secret_writes.append((token, m.group(1), m.group(2), body["value"]))
            return 204, b""
        m = re.fullmatch(r"/pulls/([^/]+)(/.*)?", p)
        if not m or m.group(1) != PULL_ID:
            return error(404, "not_found", "No such pull request")
        rest = m.group(2) or ""
        if rest == "" and method == "GET":
            return 200, json.dumps(dict(self.pull, draft=bool(WIP_RE.match(self.pull["title"])))).encode()
        if rest == "/diff" and method == "GET":
            return 200, json.dumps({"base": self.pull["base"], "head": self.pull["head"], "diff": self.diff}).encode()
        if rest == "/comments" and method == "GET":
            assert int(params.get("limit", "50")) <= 200
            start = int(params.get("cursor") or 0)
            end = start + min(int(params.get("limit", "50")), self.page_size)
            page = {"comments": self.comments[start:end]}
            if end < len(self.comments):
                page["nextCursor"] = str(end)
            return 200, json.dumps(page).encode()
        if rest == "/comments" and method == "POST":
            assert set(body) <= {"body", "replyTo", "path", "line", "side"}, body
            return 201, json.dumps(self.add_comment(self.bot, body["body"])).encode()
        m = re.fullmatch(r"/comments/([^/]+)(/resolve)?", rest)
        if m:
            comment = self.comment(m.group(1))
            if comment is None:
                return error(404, "not_found", "No such comment")
            if not m.group(2) and method == "PATCH":
                if comment["author"]["id"] != self.bot["id"]:
                    return error(403, "forbidden", "Only the author can edit a comment")
                comment["body"] = body["body"]
                comment["editedAt"] = "2026-12-02T00:00:00Z"
                return 200, json.dumps(comment).encode()
            if m.group(2) and method in ("POST", "DELETE"):
                if "anchor" not in comment:
                    return error(400, "bad_request", "Only line comments can be resolved")
                comment["resolved"] = method == "POST"
                return 200, json.dumps(comment).encode()
        if rest == "/reviews" and method == "POST":
            if body.get("head") and body["head"] != self.pull["head"]:
                return error(409, "conflict", "The pull request has new commits")
            assert body.get("verdict") in (None, "approve", "changes", "comment"), body
            assert len(body.get("comments") or []) <= 200
            review = self.add_comment(self.bot, body.get("body") or "", reviewHead=self.pull["head"])
            posted = []
            for item in body.get("comments") or []:
                assert set(item) <= {"path", "line", "side", "body"} and item.get("side", "new") in ("old", "new"), item
                anchor = {"commit": self.pull["head"], "path": item["path"], "side": item.get("side", "new"),
                          "line": item["line"]}
                posted.append(self.add_comment(self.bot, item["body"], anchor=anchor, resolved=False))
            self.reviews.append({"head": body.get("head"), "body": body.get("body"), "comments": posted})
            return 201, json.dumps({"review": review, "comments": posted}).encode()
        return error(404, "not_found", f"no route {method} {path}")

    def client(self, pull_id: str = PULL_ID, token: str = "secret-token") -> Bindy:
        return Bindy("https://bindy.example.com", token, pull_id, transport=self.transport)
