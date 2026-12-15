"""Turn a Claude answer into Bindy pull request comments without piling up duplicates.

- The review summary is a single comment, found by a hidden marker and edited in
  place on every run. A review id namespaces the markers (see ``Markers``) so
  several reviews can live on one pull request.
- Each inline finding carries a fingerprint marker; a finding already posted by
  this bot (same file + title) is not posted again, unless it was marked fixed
  and came back.
- Earlier findings that Claude verified as fixed get a "fixed" banner and are
  resolved. Findings a person resolved are left alone.
- Findings whose line is not part of the diff cannot be anchored; they are listed
  in the summary instead of being dropped.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

from .bindy import MAX_REVIEW_COMMENTS, Bindy
from .claude import ClaudeAnswer, Finding, Resolution
from .diff import FileLines

# A review id may namespace the markers so several reviews can share one pull request.
REVIEW_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
# Summary marker of any review, namespaced or not: used to keep summaries out of
# the comment thread handed to the model on mentions. Output of the predecessor,
# gitea-claude-review (say in a pull request brought over from Gitea), is recognised too.
ANY_SUMMARY_RE = re.compile(r"<!-- (?:bindy|gitea)-claude-review:(?:[a-z0-9_-]+:)?summary -->")
ANY_REVIEW_MARKER_RE = re.compile(r"<!--\s*(?:bindy|gitea)-claude-review:")
REVIEW_FOOTER_RE = re.compile(r"<sub>(?:Claude|Codex) review · ")


@dataclass(frozen=True)
class Markers:
    """Hidden HTML comments that identify this review's comments on Bindy.

    ``review_id`` namespaces them, so independent reviews (say a correctness review
    and a design review) can share one bot member and one pull request without
    editing each other's summary or re-checking each other's findings.
    """

    review_id: str = ""

    @property
    def prefix(self) -> str:
        return "bindy-claude-review:" + (f"{self.review_id}:" if self.review_id else "")

    @property
    def summary(self) -> str:
        return f"<!-- {self.prefix}summary -->"

    @property
    def reply(self) -> str:
        return f"<!-- {self.prefix}reply -->"

    def finding(self, fp: str) -> str:
        return f"<!-- {self.prefix}finding:{fp} -->"

    def fixed(self, sha: str) -> str:
        return f"<!-- {self.prefix}fixed:{sha} -->"

    @property
    def finding_re(self) -> re.Pattern:
        # The literal "<!-- " + prefix keeps one review from matching another's markers.
        return re.compile(rf"<!-- {re.escape(self.prefix)}finding:([0-9a-f]{{12}}) -->")

    @property
    def fixed_re(self) -> re.Pattern:
        return re.compile(rf"<!-- {re.escape(self.prefix)}fixed:[0-9a-f]+ -->")


def author_id(comment: dict) -> str:
    return str((comment.get("author") or {}).get("id") or "")


def mention_context(comments: list[dict], current_id: str, bot_id: str, markers: Markers) -> list[str]:
    """Keep human discussion and this review's replies, never another review's output.

    Only conversation comments count (line comments are review output or code
    threads). Old unmarked bot replies have no trustworthy namespace, so exclude
    them. Filter before truncating: markers can be at the end of a long comment.
    """
    thread = []
    for comment in comments:
        if str(comment.get("id")) == str(current_id) or comment.get("anchor") or comment.get("deleted"):
            continue
        body = comment.get("body") or ""
        author = (comment.get("author") or {}).get("name", "")
        if author_id(comment) == bot_id:
            # Only an exact leading reply marker proves ownership. Summaries and
            # inline findings already have separate, namespace-scoped handling.
            if not body.startswith(markers.reply + "\n"):
                continue
        elif ANY_REVIEW_MARKER_RE.search(body) or REVIEW_FOOTER_RE.search(body):
            continue
        thread.append(f"@{author}: {body[:1500]}")
    return thread


_TITLE_RE = re.compile(r"\*\*\[[a-z]+\] (.+?)\*\*")
_SEVERITY_ICON = {"blocker": "🛑", "high": "🔴", "medium": "🟠", "low": "🟡"}


def fingerprint(finding: Finding) -> str:
    title = re.sub(r"\s+", " ", finding.title.strip().lower())
    return hashlib.sha1(f"{finding.path}\n{title}".encode("utf-8")).hexdigest()[:12]


def split_anchorable(findings: list[Finding], lines: dict[str, FileLines]) -> tuple[list[Finding], list[Finding]]:
    anchored, loose = [], []
    for f in findings:
        file_lines = lines.get(f.path)
        ok = file_lines is not None and f.line > 0 and f.line in (file_lines.new if f.side == "new" else file_lines.old)
        (anchored if ok else loose).append(f)
    return anchored, loose


def finding_text(f: Finding) -> str:
    return f"{_SEVERITY_ICON.get(f.severity, '•')} **[{f.severity}] {f.title}**\n\n{f.body}".strip()


def loose_section(loose: list[Finding]) -> str:
    if not loose:
        return ""
    # Line zero explicitly identifies a file-level design issue, not a fabricated code location.
    rows = "\n".join(
        f"- {_SEVERITY_ICON.get(f.severity, '•')} **[{f.severity}]** "
        f"`{f.path}{':' + str(f.line) if f.line > 0 else ''}` — {f.title}\n  {f.body}"
        for f in loose
    )
    return "\n\n#### Findings outside the diff\n" + rows


@dataclass
class Footer:
    head_sha: str
    model: str
    cost_usd: float | None = None
    turns: int | None = None
    show_cost: bool = False
    reviewer: str = "Claude"


def footer_text(footer: Footer) -> str:
    parts = [f"commit `{footer.head_sha[:12]}`"] if footer.head_sha else []
    if footer.model:
        parts.append(f"model `{footer.model}`")
    if footer.show_cost and footer.cost_usd is not None:
        parts.append(f"cost ${footer.cost_usd:.2f}")
    if footer.show_cost and footer.turns:
        parts.append(f"{footer.turns} turns")
    return "\n\n<sub>" + footer.reviewer + " review · " + " · ".join(parts) + "</sub>" if parts else ""


@dataclass
class PostedFinding:
    """An inline finding this bot posted earlier, in its current state on Bindy."""

    comment_id: str
    fingerprint: str
    path: str
    line: int
    title: str
    body: str
    fixed: bool  # this action already marked it fixed
    resolved: bool  # the line comment is resolved (by a person, or by this action when fixed)

    @property
    def open(self) -> bool:
        return not self.fixed and not self.resolved


def posted_findings(bindy: Bindy, bot_id: str, markers: Markers = Markers()) -> list[PostedFinding]:
    """Inline findings this bot posted on the pull request, oldest first."""
    found: list[PostedFinding] = []
    for comment in bindy.comments():
        anchor = comment.get("anchor")
        if not anchor or comment.get("deleted") or author_id(comment) != bot_id:
            continue
        body = comment.get("body") or ""
        marks = markers.finding_re.findall(body)
        if not marks:
            continue
        title = _TITLE_RE.search(body)
        found.append(PostedFinding(
            comment_id=str(comment["id"]),
            fingerprint=marks[0],
            path=anchor.get("path", ""),
            line=int(anchor.get("line") or 0),
            title=title.group(1) if title else body[:80],
            body=body,
            fixed=bool(markers.fixed_re.search(body)),
            resolved=bool(comment.get("resolved")),
        ))
    return found


def suppressed(posted: list[PostedFinding], fixed_now: frozenset[str] | set[str] = frozenset()) -> set[str]:
    """Fingerprints not to post again: findings still open, or resolved by a person.

    A finding marked fixed (earlier, or ``fixed_now`` in this run) may be posted
    again when it comes back.
    """
    return {p.fingerprint for p in posted if not p.fixed and p.comment_id not in fixed_now}


def fixed_text(body: str, head_sha: str, note: str, markers: Markers = Markers()) -> str:
    """Put a fixed banner above an earlier finding; its text and markers stay below."""
    banner = f"✅ **Fixed in `{head_sha[:12]}`**" + (f": {note}" if note else "")
    return f"{markers.fixed(head_sha[:12])}\n{banner}\n\n---\n\n{body}"


def resolve_fixed(bindy: Bindy, head_sha: str, posted: list[PostedFinding], resolutions: list[Resolution],
                  markers: Markers = Markers()) -> list[tuple[PostedFinding, str]]:
    """Mark the earlier findings Claude verified as fixed; returns (finding, note) for each.

    Only open findings of this bot are touched. Unknown ids, findings a person
    resolved (their call stands) and findings already marked fixed are skipped.
    """
    open_by_id = {p.comment_id: p for p in posted if p.open}
    done: list[tuple[PostedFinding, str]] = []
    for resolution in resolutions:
        finding = open_by_id.pop(resolution.comment_id, None)
        if finding is None:
            print(f"Ignoring resolution of comment {resolution.comment_id}: not an open finding of this bot", flush=True)
            continue
        bindy.edit_comment(finding.comment_id, fixed_text(finding.body, head_sha, resolution.note, markers))
        bindy.resolve_comment(finding.comment_id)
        done.append((finding, resolution.note))
    return done


def resolved_section(done: list[tuple[PostedFinding, str]]) -> str:
    if not done:
        return ""
    rows = "\n".join(f"- ✅ `{p.path}` — {p.title}" + (f"\n  {note}" if note else "") for p, note in done)
    return "\n\n#### Fixed since the previous review\n" + rows


def upsert_summary(bindy: Bindy, bot_id: str, body: str, markers: Markers = Markers()) -> None:
    text = markers.summary + "\n" + body
    for comment in bindy.comments():
        if comment.get("anchor") or comment.get("deleted"):
            continue
        if author_id(comment) == bot_id and markers.summary in (comment.get("body") or ""):
            bindy.edit_comment(comment["id"], text)
            return
    bindy.create_comment(text)


def post_inline(bindy: Bindy, head_sha: str, findings: list[Finding], already: set[str], body: str,
                markers: Markers = Markers()) -> int:
    """Post anchored findings not posted before as one review; returns how many were posted.

    The review names the head it was written for: Bindy refuses it (HTTP 409) when
    the pull request moved on, instead of anchoring findings to newer code.
    """
    fresh = [f for f in findings if fingerprint(f) not in already]
    if len(fresh) > MAX_REVIEW_COMMENTS:
        # Not suppressed, so the rest are posted by the next run that still finds them.
        print(f"{len(fresh)} new inline findings; posting the first {MAX_REVIEW_COMMENTS}", flush=True)
        fresh = fresh[:MAX_REVIEW_COMMENTS]
    if not fresh:
        return 0
    comments = [
        {"path": f.path, "line": f.line, "side": f.side,
         "body": finding_text(f) + "\n\n" + markers.finding(fingerprint(f))}
        for f in fresh
    ]
    bindy.create_review(head_sha, body.format(count=len(fresh)), comments)
    return len(fresh)


def publish_review(bindy: Bindy, head_sha: str, bot_id: str, answer: ClaudeAnswer, lines: dict[str, FileLines],
                   footer: Footer, posted: list[PostedFinding], inline: bool = True,
                   markers: Markers = Markers()) -> dict[str, int]:
    anchored, loose = split_anchorable(answer.findings, lines) if inline else ([], list(answer.findings))
    done = resolve_fixed(bindy, head_sha, posted, answer.resolved, markers)
    summary = (answer.summary or "_No summary._") + loose_section(loose) + resolved_section(done) + footer_text(footer)
    upsert_summary(bindy, bot_id, summary, markers)
    already = suppressed(posted, {p.comment_id for p, _ in done})
    new = post_inline(bindy, head_sha, anchored, already,
                      footer.reviewer + " review: {count} new inline finding(s).", markers)
    return {"inline": new, "duplicates": len(anchored) - new, "outside_diff": len(loose), "fixed": len(done)}
