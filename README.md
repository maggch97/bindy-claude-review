# Bindy Claude Review

[简体中文](README.zh-CN.md)

Pull request review and configurable `@mention` replies for **Bindy CI**, powered
by the official [Claude Code](https://docs.anthropic.com/en/docs/claude-code) or
[Codex](https://github.com/openai/codex) CLI (`provider: codex`, see [Codex](#codex)).
It is the Bindy-native successor of
[gitea-claude-review](https://github.com/maggch97/gitea-claude-review): the same
review behaviour, talking to Bindy's open API instead of Gitea's.

- **One summary comment per pull request**, edited in place on every push.
- **Inline findings** as line comments of one review, de-duplicated across pushes;
  findings outside the diff go to the summary instead of being dropped.
- **Fixed findings are closed out**: on every push Claude re-checks the open
  findings; the fixed ones get a ✅ banner and are resolved.
- **`@claude` in any pull request comment** asks a question or a re-review.
- **No third-party action and no dependencies**: a composite action that installs
  Claude Code and runs a small standard-library Python module.
- **The Bindy token is excluded from the model process environment.** Claude uses
  read-only tools by default (there is an explicit YOLO option). This action
  posts the results, not the model.

## Quick start

1. Create a **digital member** for the bot in Bindy, e.g. named `Claude`. Its
   name is shown on every review comment.
2. Share the repository with the digital member as **can edit**.
3. Create an **app token** for the digital member with these scopes:

   | Scope | Used for |
   |---|---|
   | `account.me` | Recognise the bot's own comments |
   | `pulls.get`, `pulls.diff`, `pulls.comments` | Read the pull request, its diff and its comments |
   | `pulls.comment`, `pulls.editComment` | Post and update the summary and replies |
   | `pulls.review`, `pulls.resolve` | Post inline findings, resolve fixed ones |
   | `git.read` | Fetch the pull request head on comment-triggered runs |

4. Add repository (or folder) secrets: the app token as `BINDY_REVIEW_TOKEN`,
   and Claude credentials as `CLAUDE_CODE_OAUTH_TOKEN` (from `claude setup-token`)
   or `ANTHROPIC_API_KEY`.
5. Add [`examples/workflows/claude.yml`](examples/workflows/claude.yml) to
   `.gitea/workflows/` in your repository. Replace `Claude` in its `if:` with the
   name of your digital member.
6. Optional: put your review rules in `.gitea/claude/REVIEW.md`
   ([example](examples/REVIEW.md)).

```yaml
on:
  pull_request:
    types: [opened, synchronize, reopened, ready_for_review]
  issue_comment:
    types: [created]

jobs:
  claude:
    if: >-
      github.event_name == 'pull_request' ||
      (contains(github.event.comment.body, '@claude') && github.event.comment.user.login != 'Claude')
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
          persist-credentials: false
      - uses: https://github.com/maggch97/bindy-claude-review@v0
        with:
          bindy_token: ${{ secrets.BINDY_REVIEW_TOKEN }}
          claude_code_oauth_token: ${{ secrets.CLAUDE_CODE_OAUTH_TOKEN }}
```

If your runners cannot reach GitHub, mirror this repository into Bindy and
point `uses:` at the mirror.

Changing `trigger_phrase` requires changing the workflow's comment-event `if`
condition too.

## Codex

Set `provider: codex` to review with the Codex CLI instead
([`examples/workflows/codex.yml`](examples/workflows/codex.yml)). Everything else —
summary, inline findings, fixed findings, `@mention` replies, `review_id` — works the
same; the footer says `Codex review`. Codex runs `codex exec` read-only (its own
sandbox, no approval prompts, no user config, rules or MCP servers, web search off)
and must return JSON matching a strict schema. A blocked review fails the job even
when there are no findings. Pick one
login with `codex_auth_mode`:

| `codex_auth_mode` | Credential | Notes |
|---|---|---|
| `chatgpt` (default) | `codex_auth_json`: `auth.json` from `codex login` | ChatGPT subscription. Codex refreshes the login about every 8 days; the action writes the refreshed file back to the repository secret. |
| `access-token` | `codex_access_token` | ChatGPT Business / Enterprise Codex access token. Nothing to write back. |
| `api-key` | `openai_api_key` | OpenAI API key, billed per use. Nothing to write back. |

ChatGPT subscription setup:

1. On a trusted computer, set `cli_auth_credentials_store = "file"` in
   `~/.codex/config.toml`, run `codex login`, and store the contents of
   `~/.codex/auth.json` as the repository secret `CODEX_AUTH_JSON`.
2. Add `repos.setSecret` to the digital member's app token, and share the repository
   with the member as **can manage** (setting secrets needs it). To keep the review
   token narrower, pass a second app token with only `repos.setSecret` as
   `codex_secrets_token`.
3. Use one `concurrency` group (as in the example) for every workflow that uses the
   secret: two jobs refreshing the same login at once can make OpenAI void it.

Before Codex starts, the action writes the current value back once, so a token that
cannot write the secret fails the job before the login can rotate. After the run —
also a failed one — a refreshed login is written back. If the login stops working
(revoked, or rotated elsewhere), run `codex login` again and replace the secret.
On a persistent self-hosted runner you can keep the login on disk instead:
`codex_auth_storage: directory` with an absolute `codex_home` outside the checkout
(the secret then only seeds a missing `auth.json`; a file lock serializes jobs).
Use subscription logins only on trusted runners.

## Inputs

| Input | Default | Description |
|---|---|---|
| `provider` | `claude` | Review backend: `claude` or `codex`. |
| `bindy_token` | — | App token of the digital member that posts the review. Required. |
| `claude_code_oauth_token` / `anthropic_api_key` | — | Claude credentials (one of them). |
| `anthropic_base_url` | — | Anthropic-compatible endpoint. |
| `model` | Claude Code default | Model id or alias. |
| `claude_code_version` | `stable` | Version to install; pin it (e.g. `2.1.284`) for reproducible runs. |
| `claude_code_executable` | — | Use an existing binary instead of installing. |
| `claude_yolo` | `false` | Skip permission prompts and omit Claude tool allow/deny lists. Values must be `true` / `false`. |
| `codex_version` | `0.174.0` | Codex version to install from npm. |
| `codex_executable` | — | Use an existing Codex binary instead of installing. |
| `codex_effort` | — | Codex reasoning effort: `minimal` / `low` / `medium` / `high` / `xhigh`. |
| `codex_yolo` | `false` | Run Codex without its sandbox and approval prompts; trusted isolated runners only. |
| `codex_auth_mode` | `chatgpt` | `chatgpt`, `access-token` or `api-key` (see [Codex](#codex)). |
| `codex_auth_json` | — | ChatGPT login (`auth.json`) from the secret named by `codex_secret_name`. |
| `codex_auth_storage` | `bindy-secret` | Where a refreshed login is kept: `bindy-secret` or `directory`. |
| `codex_secret_name` | `CODEX_AUTH_JSON` | Repository secret the refreshed login is written back to. |
| `codex_secrets_token` | `bindy_token` | App token used only for the write-back (`repos.setSecret`). |
| `codex_home` | — | `directory` storage: absolute directory outside the checkout holding `auth.json`. |
| `codex_access_token` / `openai_api_key` | — | Credential for `access-token` / `api-key`. |
| `rules_file` | `.gitea/claude/REVIEW.md` | Review rules read from the checkout; built-in generic rules when missing. |
| `review_id` | — | Namespace for this review's comment markers. Give each workflow its own id to run several independent reviews on one pull request with one bot member (see below). |
| `extra_prompt` | — | Extra instructions appended to the rules. |
| `language` | — | Language of the comments, e.g. `Simplified Chinese`. |
| `trigger_phrase` | `@claude` | Phrase that triggers a reply in comments. |
| `mention_permission` | `write` | Who may trigger Claude from a comment: `write` (members who can edit the repository) or `read` (anyone who can comment). |
| `timeout_minutes` | `30` | Model run timeout. |
| `allowed_bash` | read-only git | Bash patterns Claude may run. |
| `inline_comments` | `true` | Post anchored findings as line comments. |
| `wip_policy` | `skip` | Draft (`WIP:` / `[WIP]` title) pull requests: `skip` or `fail`. |
| `fail_on` | `none` | Fail the job when a finding reaches `low` / `medium` / `high` / `blocker`. |
| `fail_on_error` | `true` | Deprecated compatibility input; execution errors always fail, even when `false`. |
| `show_cost` | `false` | Show cost and turns in the comment footer. |
| `server_url` | the workflow's server | Bindy base URL. |

## How it works

| Event | What happens |
|---|---|
| `pull_request` | Skip runs whose commit is no longer the PR head (a newer push reviews it) → skip drafts → check out the PR head (the second parent of the trial merge the run starts on) → write the diff to `.bindy-claude-review/pr-<n>.diff` → run Claude with the rules and the bot's open findings → if the PR moved on meanwhile, discard the results → mark the findings Claude verified as fixed (banner, then resolve) → edit the summary comment → post new inline findings as one review for that head (Bindy refuses it if the head moved since). Findings a person resolved are never touched or posted again. |
| `issue_comment` with the trigger phrase | Ignore the bot's own comments (by member id) and commenters below `mention_permission` → check out the PR head (fetched from the source branch with the app token) and provide the diff → Claude answers the request → reply comment, plus inline findings if any. |

The pull request is addressed by the `node_id` in the event (Bindy's pull request
id); the number is only shown to people. Execution errors (authentication,
timeouts, API errors) always fail the job; nothing incomplete is published.

Claude is invoked as `claude -p --output-format stream-json --verbose` with `Read`, `Grep`,
`Glob`, `LS` and the `allowed_bash` patterns; `Edit`, `Write`, `WebFetch`,
`WebSearch` and sub-agents are denied by default. With `claude_yolo: "true"`,
the action instead passes `--dangerously-skip-permissions` and omits both tool
lists (`allowed_bash` no longer restricts commands). The review-only instruction,
credential isolation and timeout remain. Claude must end its answer with a JSON block
(`summary` + `findings[]` + `resolved[]`, the ids of earlier findings it verified
as fixed); a missing block is posted as plain text with a warning.

### Several reviews on one pull request

Independent reviews can share one pull request and bot member. Give, say, a design
review its own `review_id`: summaries, findings and fixed banners are tracked
separately, and reusing an id deliberately shares history. Give it its own
`trigger_phrase` too.

Automatic reviews receive only their own namespace's open findings. Mention
replies receive human discussion and replies marked as belonging to the same
review, excluding all review summaries, other namespaces' replies and unmarked
bot replies whose ownership cannot be determined. Marked comments from other bot
members, including those of gitea-claude-review, and Claude review footers are
also excluded. Filtering happens before context truncation. This isolates
action-supplied comment history; it does not redact another review manually
quoted in a human request or PR text.

A design review can use `fail_on: high` and `inline_comments: false`; a finding
with `line: 0` identifies a file-level issue and is posted in the summary without
a fabricated code location. Add these inputs to the design step:

```yaml
with:
  review_id: design
  rules_file: .gitea/claude/DESIGN_REVIEW.md
  trigger_phrase: "@design-review"
  inline_comments: "false"
```

## Live progress logs

Claude is installed from the official `@anthropic-ai/claude-code` npm package in
a job-specific directory, directly at the requested version. The native bootstrap
script is not used: it downloads the latest CLI before installing the requested
release. npm is required on the runner. Channel names (`stable` / `latest`) are
resolved to a concrete version using the official release endpoint first.
Installation shows npm HTTP download logs, limits each fetch to five minutes with
one retry, and has a fifteen-minute overall timeout. The Linux native package is
a required dependency so download failures stop the job. The official binary
linking script is invoked explicitly regardless of npm lifecycle approval defaults.
`claude_code_executable` still skips installation when a binary is supplied.

Progress streams to the job log: assistant text, tool calls and results, and CLI
diagnostics while the process is running. Thinking blocks, the prompt and unknown
protocol payloads are not printed. The final result still goes through the review
parser before anything is posted to Bindy; a missing result event fails the run.

Known environment credentials and common token formats are redacted before
logging or clipping. Each entry is capped at 6,000 characters with a truncation
marker, and every line has a `[Claude]` prefix so tool text cannot act as a CI
workflow command. Tool output can contain repository source; job-log access should
match repository access. This is diagnostic logging, not a guarantee of detecting
arbitrary secrets embedded in source files. Logs are not added to the prompt.

Codex progress lists its messages, the commands it runs with their exit codes, and
token usage. Command output is never printed. Its diagnostics and error messages are
printed after the run, so a login refreshed during the run is redacted too.

## Security notes

- The Claude process receives only `PATH`, `HOME`, locale, proxy, `ANTHROPIC_*`
  and `CLAUDE_CODE_*` variables. `bindy_token` and other secrets are not in its
  environment.
- Checkout credentials persisted in `.git/config` are removed before Claude runs.
  Fetching the PR head uses the app token as HTTP Basic password in a one-shot
  header via `GIT_CONFIG_*`; it is never written to `.git/config`.
- Pull request content is untrusted. The prompt tells Claude to ignore embedded
  instructions.
- Comment triggers require `mention_permission` (default `write`), so members who
  cannot edit the repository cannot spend your model quota.
- Give the app token only the scopes listed above.
- Codex gets an isolated `CODEX_HOME`/`HOME` in a temporary directory and only the
  selected credential. Its result is refused if it contains a credential. A
  `repos.setSecret` token can replace any secret of the repositories the member
  manages; keep it to the review workflow.

## Development

```bash
python -m unittest discover -s tests
```

## License

MIT
