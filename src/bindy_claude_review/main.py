"""Entry point: route the Bindy CI event to a review or a mention reply."""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import claude, codex, prompts, publish
from .bindy import Bindy, HeadMoved
from .diff import changed_files, parse_unified_diff

WORK_DIR = ".bindy-claude-review"
PROVIDERS = ("claude", "codex")
SECRET_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# Bindy has no permission API for workflows; the comment event says whether the
# commenter can edit the repository (author_association COLLABORATOR) or not.
PERMISSION_RANK = {"none": 0, "read": 1, "write": 2}
SEVERITY_RANK = {"low": 1, "medium": 2, "high": 3, "blocker": 4}
HANDLED_EVENTS = ("pull_request", "issue_comment")


@dataclass
class Config:
    bindy_token: str
    server_url: str
    event_name: str
    event: dict
    workspace: str
    model: str = ""
    claude_bin: str = "claude"
    claude_yolo: bool = False
    rules_file: str = ".gitea/claude/REVIEW.md"
    review_id: str = ""
    extra_prompt: str = ""
    language: str = ""
    trigger_phrase: str = "@claude"
    mention_permission: str = "write"
    timeout_minutes: int = 30
    allowed_bash: list[str] = field(default_factory=list)
    inline_comments: bool = True
    wip_policy: str = "skip"
    fail_on: str = "none"
    # Kept for existing callers; execution failures always fail the job.
    fail_on_error: bool = True
    show_cost: bool = False
    provider: str = "claude"
    codex_bin: str = "codex"
    codex_effort: str = ""
    codex_yolo: bool = False
    codex_auth_mode: str = "chatgpt"
    codex_home: str = ""
    codex_auth_json: str = ""
    codex_auth_storage: str = "bindy-secret"
    codex_secret_name: str = "CODEX_AUTH_JSON"
    # App token used only for the secret write-back; empty = bindy_token.
    codex_secrets_token: str = ""
    openai_api_key: str = ""
    codex_access_token: str = ""
    # Repository the secret lives in: the pull request's repository (event or API).
    repository_id: str = ""

    @property
    def reviewer(self) -> str:
        return "Codex" if self.provider == "codex" else "Claude"


def _bool(value: str, default: bool) -> bool:
    if value == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def _yolo(value: str, name: str) -> bool:
    # Permission settings must reject typos instead of silently selecting a mode.
    normalized = value.strip().lower()
    if normalized not in ("", "true", "false"):
        raise ValueError(f"{name} must be true or false")
    return normalized == "true"


def repository_id(env: dict[str, str], event: dict) -> str:
    """Bindy CI sets GITHUB_REPOSITORY to git/<repository id>; the event names it too."""
    name = str((event.get("repository") or {}).get("name") or "")
    if name:
        return name
    owner, _, repo = env.get("GITHUB_REPOSITORY", "").partition("/")
    return repo if owner == "git" else ""


def load_config(env: dict[str, str] | None = None) -> Config:
    env = dict(os.environ if env is None else env)
    get = lambda name, default="": env.get(f"BCR_{name}", default).strip()  # noqa: E731
    event_path = env.get("GITHUB_EVENT_PATH") or ""
    event = json.loads(Path(event_path).read_text(encoding="utf-8")) if event_path else {}
    allowed = get("ALLOWED_BASH") or "git diff:*,git log:*,git show:*,git blame:*,git grep:*,git status:*"
    return Config(
        bindy_token=get("BINDY_TOKEN"),
        server_url=get("SERVER_URL") or env.get("GITHUB_SERVER_URL", ""),
        event_name=env.get("GITHUB_EVENT_NAME", ""),
        event=event,
        workspace=env.get("GITHUB_WORKSPACE") or os.getcwd(),
        model=get("MODEL"),
        claude_bin=get("CLAUDE_BIN") or "claude",
        claude_yolo=_yolo(get("CLAUDE_YOLO"), "claude_yolo"),
        rules_file=get("RULES_FILE") or ".gitea/claude/REVIEW.md",
        review_id=get("REVIEW_ID"),
        extra_prompt=get("EXTRA_PROMPT"),
        language=get("LANGUAGE"),
        trigger_phrase=get("TRIGGER_PHRASE") or "@claude",
        mention_permission=(get("MENTION_PERMISSION") or "write").lower(),
        timeout_minutes=int(get("TIMEOUT_MINUTES") or 30),
        allowed_bash=[p.strip() for p in allowed.split(",") if p.strip()],
        inline_comments=_bool(get("INLINE_COMMENTS"), True),
        wip_policy=(get("WIP_POLICY") or "skip").lower(),
        fail_on=(get("FAIL_ON") or "none").lower(),
        fail_on_error=_bool(get("FAIL_ON_ERROR"), True),
        show_cost=_bool(get("SHOW_COST"), False),
        provider=(get("PROVIDER") or "claude").lower(),
        codex_bin=get("CODEX_BIN") or "codex",
        codex_effort=get("CODEX_EFFORT").lower(),
        codex_yolo=_yolo(get("CODEX_YOLO"), "codex_yolo"),
        codex_auth_mode=(get("CODEX_AUTH_MODE") or "chatgpt").lower(),
        codex_home=get("CODEX_HOME"),
        codex_auth_json=get("CODEX_AUTH_JSON"),
        codex_auth_storage=(get("CODEX_AUTH_STORAGE") or "bindy-secret").lower(),
        codex_secret_name=get("CODEX_SECRET_NAME") or "CODEX_AUTH_JSON",
        codex_secrets_token=get("CODEX_SECRETS_TOKEN"),
        openai_api_key=get("OPENAI_API_KEY"),
        codex_access_token=get("CODEX_ACCESS_TOKEN"),
        repository_id=repository_id(env, event),
    )


def log(message: str) -> None:
    print(message, flush=True)


def annotate(kind: str, message: str) -> None:
    print(f"::{kind}::{message}", flush=True)


# ── git helpers ──────────────────────────────────────────────────────────

def git(workspace: str, *args: str, check: bool = True, token: str = "") -> str:
    env = None
    if token:
        # One-shot auth header through GIT_CONFIG_* (git >= 2.31): never written to
        # .git/config and not visible in the process arguments. Bindy's git takes
        # HTTP Basic with any user name and the app token as the password.
        basic = base64.b64encode(f"x-access-token:{token}".encode("utf-8")).decode("ascii")
        env = dict(os.environ, GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.extraHeader",
                   GIT_CONFIG_VALUE_0=f"Authorization: Basic {basic}")
    proc = subprocess.run(["git", *args], cwd=workspace, text=True, capture_output=True, env=env)
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()[-500:]}")
    return proc.stdout


def checkout_pull_head(workspace: str, pr: dict, token: str = "") -> None:
    """Move the checkout to the PR head.

    Pull request runs start on the trial merge (the head is its second parent, so
    it is usually already here); comment runs start on the default branch. Bindy
    has no refs/pull/N/head, so a missing head is fetched from the source branch.
    """
    head = pr.get("head") or {}
    sha, source = head.get("sha", ""), head.get("ref", "")
    current = git(workspace, "rev-parse", "HEAD", check=False).strip()
    if current == sha:
        return
    if subprocess.run(["git", "cat-file", "-e", f"{sha}^{{commit}}"], cwd=workspace, capture_output=True).returncode:
        git(workspace, "fetch", "--no-tags", "origin",
            f"+refs/heads/{source}:refs/remotes/origin/pr-{pr.get('number')}", token=token)
    git(workspace, "checkout", "--detach", "--quiet", sha)


def strip_checkout_credentials(workspace: str) -> None:
    """actions/checkout may persist the job token in .git/config; agents can read files."""
    out = git(workspace, "config", "--local", "--name-only", "--get-regexp", r"^http\..*\.extraheader$", check=False)
    for key in sorted({line.strip() for line in out.splitlines() if line.strip()}):
        git(workspace, "config", "--local", "--unset-all", key, check=False)
    if out.strip():
        log("Removed persisted checkout credentials from .git/config before running the reviewer.")


def read_rules(cfg: Config) -> str:
    path = Path(cfg.workspace) / cfg.rules_file
    rules = path.read_text(encoding="utf-8") if cfg.rules_file and path.is_file() else ""
    if cfg.extra_prompt:
        rules = (rules + "\n\n" + cfg.extra_prompt).strip()
    return rules


def fetch_diff(bindy: Bindy) -> str:
    diff = bindy.diff() or {}
    if diff.get("truncated"):
        annotate("warning", "The pull request diff is truncated; findings in the missing part go to the summary.")
    return diff.get("diff") or ""


def write_diff(cfg: Config, number: int, diff_text: str) -> str:
    folder = Path(cfg.workspace) / WORK_DIR
    folder.mkdir(exist_ok=True)
    (folder / ".gitignore").write_text("*\n", encoding="utf-8")
    rel = f"{WORK_DIR}/pr-{number}.diff"
    (Path(cfg.workspace) / rel).write_text(diff_text, encoding="utf-8")
    return rel


def secret_writer(cfg: Config):
    """Persist a refreshed ChatGPT login to the repository secret (login kept in a Bindy secret)."""
    if cfg.codex_auth_mode != "chatgpt" or cfg.codex_auth_storage != "bindy-secret":
        return None
    if not SECRET_NAME_RE.fullmatch(cfg.codex_secret_name) or cfg.codex_secret_name.upper().startswith(("GITHUB_", "GITEA_")):
        raise ValueError("codex_secret_name must use letters, digits and _, not starting with GITHUB_ or GITEA_")
    if not cfg.repository_id:
        raise ValueError("Could not determine the Bindy repository id for the Codex secret write-back")
    if not cfg.server_url.startswith("https://"):
        raise ValueError("Codex secret write-back requires an HTTPS Bindy server")
    codex.read_auth(cfg.codex_auth_json)
    client = Bindy(cfg.server_url, cfg.codex_secrets_token or cfg.bindy_token, "")
    # Prove the token can write the secret before the CLI can rotate the login:
    # a refresh that cannot be saved voids the only valid refresh token.
    client.set_repo_secret(cfg.repository_id, cfg.codex_secret_name, cfg.codex_auth_json)
    return lambda value: client.set_repo_secret(cfg.repository_id, cfg.codex_secret_name, value)


def run_model(cfg: Config, prompt: str) -> claude.ClaudeAnswer:
    started = time.monotonic()
    if cfg.provider == "codex":
        mode = "YOLO" if cfg.codex_yolo else "read-only"
        log(f"Running Codex ({cfg.model or 'default model'}, auth: {cfg.codex_auth_mode}, mode: {mode})")
        # Codex enforces JSON Schema directly; sentinel lines are Claude's contract.
        prompt = prompt.replace(prompts.OUTPUT_CONTRACT, prompts.CODEX_OUTPUT_CONTRACT)
        answer = codex.run_codex(
            prompt, cfg.codex_bin, cfg.model, cfg.codex_effort, cfg.workspace, cfg.timeout_minutes * 60,
            auth_mode=cfg.codex_auth_mode, account_home=cfg.codex_home, auth_json=cfg.codex_auth_json,
            api_key=cfg.openai_api_key, access_token=cfg.codex_access_token,
            auth_storage=cfg.codex_auth_storage, persist_auth=secret_writer(cfg), yolo=cfg.codex_yolo,
        )
    else:
        cmd = claude.build_command(cfg.claude_bin, cfg.model, cfg.allowed_bash, yolo=cfg.claude_yolo)
        mode = "YOLO" if cfg.claude_yolo else "read-only"
        log(f"Running Claude Code ({cfg.model or 'default model'}, no turn limit, mode: {mode})")
        answer = claude.run_claude(prompt, cmd, cfg.workspace, cfg.timeout_minutes * 60)
    log(f"{cfg.reviewer} finished in {time.monotonic() - started:.0f}s with {len(answer.findings)} finding(s)")
    if not answer.structured:
        annotate("warning", "Claude did not return the JSON block; posting its text as the summary.")
    return answer


def gate(cfg: Config, answer: claude.ClaudeAnswer) -> int:
    if cfg.fail_on not in SEVERITY_RANK:
        return 0
    worst = max((SEVERITY_RANK.get(f.severity, 0) for f in answer.findings), default=0)
    if worst >= SEVERITY_RANK[cfg.fail_on]:
        annotate("error", f"{cfg.reviewer} review reported a finding at or above '{cfg.fail_on}'.")
        return 1
    return 0


# ── modes ────────────────────────────────────────────────────────────────

def review_pull(cfg: Config, bindy: Bindy, event_sha: str = "") -> int:
    pr = bindy.pull()
    number = pr.get("number")
    log(f"Reviewing pull request #{number}")
    if pr.get("draft"):
        if cfg.wip_policy == "fail":
            annotate("error", "Draft / WIP pull request: remove the WIP marker to run the review.")
            return 1
        log("Draft / WIP pull request: review skipped.")
        return 0
    head_sha = (pr.get("head") or {}).get("sha", "")
    cfg.repository_id = pr.get("repo_id") or cfg.repository_id
    # Review only the commit this run was triggered for. If the branch moved on,
    # the run for the newer push reviews it; two runs never review one commit.
    if event_sha and head_sha and event_sha != head_sha:
        log(f"Pull request moved from {event_sha[:12]} to {head_sha[:12]}; the newer run reviews it.")
        return 0
    log(f"Checking out head {head_sha[:12]}")
    checkout_pull_head(cfg.workspace, pr, cfg.bindy_token)
    strip_checkout_credentials(cfg.workspace)

    bot = bindy.current_user()
    bot_id = str(bot["id"])
    markers = publish.Markers(cfg.review_id)
    diff_text = fetch_diff(bindy)
    posted = publish.posted_findings(bindy, bot_id, markers)
    still_open = [p for p in posted if p.open]
    log(f"Diff: {len(changed_files(diff_text))} file(s); {bot.get('name') or bot_id} posted {len(posted)} "
        f"finding(s) before, {len(still_open)} still open")
    prompt = prompts.review_prompt(
        pr=pr, diff_file=write_diff(cfg, number, diff_text), changed=changed_files(diff_text),
        repo_rules=read_rules(cfg), language=cfg.language, previous=still_open,
    )
    answer = run_model(cfg, prompt)
    # A push during the run makes these results stale; the run for the new head
    # posts instead, so an older review never overwrites a newer summary.
    latest = (bindy.pull().get("head") or {}).get("sha", "")
    if latest and latest != head_sha:
        log(f"Pull request moved to {latest[:12]} while reviewing {head_sha[:12]}; discarding stale results.")
        return 0
    try:
        stats = publish.publish_review(
            bindy, head_sha, bot_id, answer, parse_unified_diff(diff_text),
            publish.Footer(head_sha, cfg.model, answer.cost_usd, answer.turns, cfg.show_cost, cfg.reviewer),
            posted, inline=cfg.inline_comments, markers=markers,
        )
    except HeadMoved:
        log(f"Pull request moved on from {head_sha[:12]} while posting; the newer run reviews it.")
        return 0
    log(f"Review posted: {stats}")
    return gate(cfg, answer)


def reply_mention(cfg: Config, bindy: Bindy) -> int:
    comment = cfg.event.get("comment") or {}
    user = comment.get("user") or {}
    author = user.get("login", "")
    body = comment.get("body") or ""
    if cfg.trigger_phrase.lower() not in body.lower():
        log("Comment does not mention the trigger phrase; nothing to do.")
        return 0
    bot_id = str(bindy.current_user()["id"])
    if str(user.get("id", "")) == bot_id:
        log("Comment written by the bot itself; ignored.")
        return 0
    permission = "write" if comment.get("author_association") == "COLLABORATOR" else "read"
    if PERMISSION_RANK[permission] < PERMISSION_RANK.get(cfg.mention_permission, 2):
        log(f"{author} has '{permission}' permission; '{cfg.mention_permission}' is required to trigger {cfg.reviewer}.")
        return 0

    pr = bindy.pull()
    number = pr.get("number")
    head_sha = (pr.get("head") or {}).get("sha", "")
    cfg.repository_id = pr.get("repo_id") or cfg.repository_id
    checkout_pull_head(cfg.workspace, pr, cfg.bindy_token)
    diff_text = fetch_diff(bindy)
    diff_file = write_diff(cfg, number, diff_text)
    lines = parse_unified_diff(diff_text)
    strip_checkout_credentials(cfg.workspace)

    markers = publish.Markers(cfg.review_id)
    thread = publish.mention_context(bindy.comments(), str(comment.get("id", "")), bot_id, markers)
    request = body.replace(cfg.trigger_phrase, "", 1).strip() or body
    prompt = prompts.mention_prompt(
        request=request, author=author, pr=pr, diff_file=diff_file,
        thread=thread, repo_rules=read_rules(cfg), language=cfg.language,
    )
    answer = run_model(cfg, prompt)

    anchored, loose = publish.split_anchorable(answer.findings, lines) if cfg.inline_comments else ([], list(answer.findings))
    quote = "\n".join("> " + line for line in body.strip().splitlines()[:6])
    footer = publish.Footer(head_sha, cfg.model, answer.cost_usd, answer.turns, cfg.show_cost, cfg.reviewer)
    text = markers.reply + "\n" + f"{quote}\n\n@{author} {answer.summary}".strip() + publish.loose_section(loose) + publish.footer_text(footer)
    bindy.create_comment(text)
    if anchored:
        already = publish.suppressed(publish.posted_findings(bindy, bot_id, markers))
        try:
            publish.post_inline(bindy, head_sha, anchored, already,
                                cfg.reviewer + ": {count} inline finding(s) for @" + author + ".", markers)
        except HeadMoved:
            log(f"Pull request moved on from {head_sha[:12]}; inline findings of the reply not posted.")
    return 0


def pull_id(event: dict) -> str:
    """Bindy's pull request id (``node_id``); API calls use it, people see the number."""
    issue = event.get("issue") or {}
    pull = event.get("pull_request") or issue.get("pull_request") or {}
    return str(pull.get("node_id") or issue.get("node_id") or "")


def dispatch(cfg: Config, bindy: Bindy) -> int:
    if cfg.event_name == "pull_request":
        pull = cfg.event.get("pull_request") or {}
        return review_pull(cfg, bindy, (pull.get("head") or {}).get("sha", ""))
    if cfg.event_name == "issue_comment":
        if (cfg.event.get("action") or "created") != "created":
            log("Only newly created comments trigger the reviewer.")
            return 0
        return reply_mention(cfg, bindy)
    log(f"Event '{cfg.event_name}' is not handled; use pull_request or issue_comment.")
    return 0


def main() -> int:
    cfg = load_config()
    if not cfg.bindy_token:
        annotate("error", "bindy_token is required.")
        return 1
    if not cfg.server_url:
        annotate("error", "Could not determine the Bindy server URL from the environment.")
        return 1
    if cfg.review_id and not publish.REVIEW_ID_RE.fullmatch(cfg.review_id):
        annotate("error", f"review_id {cfg.review_id!r} is invalid: use 1-32 lowercase letters, digits, - or _.")
        return 1
    if cfg.provider not in PROVIDERS:
        annotate("error", f"provider {cfg.provider!r} is invalid: use claude or codex.")
        return 1
    if cfg.provider == "codex":
        try:
            if cfg.codex_effort not in codex.EFFORTS:
                raise ValueError("codex_effort must be minimal, low, medium, high or xhigh")
            codex.validate_auth(cfg.codex_auth_mode, account_home=cfg.codex_home, auth_json=cfg.codex_auth_json,
                                api_key=cfg.openai_api_key, access_token=cfg.codex_access_token,
                                auth_storage=cfg.codex_auth_storage, cwd=cfg.workspace,
                                persist=cfg.codex_auth_mode == "chatgpt" and cfg.codex_auth_storage == "bindy-secret")
        except ValueError as error:
            annotate("error", f"Codex settings are invalid: {error}")
            return 1
    if cfg.mention_permission not in ("read", "write"):
        annotate("error", f"mention_permission {cfg.mention_permission!r} is invalid: use read or write.")
        return 1
    if cfg.event_name not in HANDLED_EVENTS:
        log(f"Event '{cfg.event_name}' is not handled; use pull_request or issue_comment.")
        return 0
    pull = pull_id(cfg.event)
    if not pull:
        annotate("error", "The event names no Bindy pull request (pull_request.node_id).")
        return 1
    bindy = Bindy(cfg.server_url, cfg.bindy_token, pull)
    try:
        return dispatch(cfg, bindy)
    except Exception as error:  # noqa: BLE001 - surface every failure as one annotation
        # An incomplete review cannot be a successful check, even with the legacy
        # fail_on_error=false input. Finding severity is controlled by fail_on.
        annotate("error", f"{cfg.reviewer} review failed: {error}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
