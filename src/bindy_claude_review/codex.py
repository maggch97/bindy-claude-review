"""Codex reviews with explicit auth and durable subscription refresh.

Only the CLI talks to OpenAI. The action never implements OAuth refresh itself:
a ChatGPT login (auth.json) is copied into an isolated home, Codex refreshes it
when it is stale, and the refreshed file is saved back to a Bindy repository
secret or a locked directory, even on a failed review (OpenAI's "Maintain Codex
account auth in CI/CD"). User configs, MCP servers and old sessions are not
copied. Use account auth on trusted runners, one job at a time per login.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Callable

from .claude import ClaudeAnswer, Finding, Resolution, SEVERITIES
from .progress import ProgressLog, run_stream

AUTH_MODES = ("chatgpt", "api-key", "access-token")
AUTH_STORAGES = ("bindy-secret", "directory")
EFFORTS = ("", "minimal", "low", "medium", "high", "xhigh")


def _object(properties: dict) -> dict:
    return {"type": "object", "properties": properties,
            "required": list(properties), "additionalProperties": False}


REVIEW_SCHEMA = _object({
    "status": {"type": "string", "enum": ["completed", "blocked"]},
    "summary": {"type": "string", "minLength": 1},
    "findings": {"type": "array", "items": _object({
        "path": {"type": "string", "minLength": 1},
        # 0 = a file-level design finding with no single responsible line
        "line": {"type": "integer", "minimum": 0},
        "side": {"type": "string", "enum": ["new", "old"]},
        "severity": {"type": "string", "enum": list(SEVERITIES)},
        "title": {"type": "string", "minLength": 1},
        "body": {"type": "string", "minLength": 1},
    })},
    # Bindy comment ids are strings ("dsp_…")
    "resolved": {"type": "array", "items": _object({
        "id": {"type": "string", "minLength": 1}, "note": {"type": "string", "minLength": 1},
    })},
})

_ENV_ALLOW = {
    "PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TEMP", "TMP", "TERM", "USER", "SHELL",
    "SYSTEMROOT", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
    "CODEX_CA_CERTIFICATE", "SSL_CERT_FILE",
}


def codex_env(home: Path, mode: str, credential: str, source: dict | None = None) -> dict[str, str]:
    source = os.environ if source is None else source
    env = {k: v for k, v in source.items() if k in _ENV_ALLOW and v}
    env["CODEX_HOME"] = str(home)
    # Shell profiles and user-level tools must not load the runner owner's secrets.
    env["HOME"] = str(home)
    if mode == "api-key":
        env["CODEX_API_KEY"] = credential
    elif mode == "access-token":
        env["CODEX_ACCESS_TOKEN"] = credential
    return env


def build_command(binary: str, model: str, effort: str, schema: Path, output: Path, *, yolo: bool = False) -> list[str]:
    # YOLO bypasses both controls; do not combine it with conflicting sandbox/approval flags.
    cmd = [binary, "exec", "--dangerously-bypass-approvals-and-sandbox"] if yolo else [
        binary, "--ask-for-approval", "never", "exec", "--sandbox", "read-only"]
    cmd += ["--ephemeral", "--ignore-user-config", "--ignore-rules", "--json",
            "--output-schema", str(schema), "--output-last-message", str(output),
            "-c", 'cli_auth_credentials_store="file"', "-c", 'web_search="disabled"',
            "-c", "features.multi_agent=false",
            "-c", 'shell_environment_policy.exclude=["CODEX_API_KEY","CODEX_ACCESS_TOKEN"]']
    if model:
        cmd += ["--model", model]
    if effort:
        cmd += ["-c", f"model_reasoning_effort={json.dumps(effort)}"]
    return cmd + ["-"]


def parse_answer(text: str) -> ClaudeAnswer:
    """Validate locally too: an incomplete review must never look successful."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        raise ValueError("Codex returned invalid review JSON") from None
    _validate(data, REVIEW_SCHEMA, "review")
    if data["status"] == "blocked":
        raise ValueError("Codex could not complete the review; see the redacted progress log")
    findings = []
    for item in data["findings"]:
        path = PurePosixPath(item["path"])
        if path.is_absolute() or ".." in path.parts or "\\" in item["path"] or ":" in item["path"] or str(path) == ".":
            raise ValueError("Codex finding path must be repository-relative")
        findings.append(Finding(**item))
    return ClaudeAnswer(summary=data["summary"], findings=findings,
                        resolved=[Resolution(item["id"], item["note"]) for item in data["resolved"]])


def _validate(value, schema: dict, location: str) -> None:
    kind = schema["type"]
    if kind == "object":
        if not isinstance(value, dict) or set(value) != set(schema["required"]):
            raise ValueError(f"Codex {location} has missing or unexpected fields")
        for key, child in schema["properties"].items():
            _validate(value[key], child, f"{location}.{key}")
    elif kind == "array":
        if not isinstance(value, list):
            raise ValueError(f"Codex {location} must be an array")
        for item in value:
            _validate(item, schema["items"], location + "[]")
    elif kind == "integer":
        if type(value) is not int or value < schema["minimum"]:
            raise ValueError(f"Codex {location} must be an integer >= {schema['minimum']}")
    elif kind == "string":
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"Codex {location} must be a non-empty string")
        if "enum" in schema and value not in schema["enum"]:
            raise ValueError(f"Codex {location} has an invalid enum value")


def read_auth(text: str) -> dict:
    try:
        auth = json.loads(text)
    except json.JSONDecodeError:
        raise ValueError("Codex auth.json is invalid JSON; reseed it with codex login") from None
    if not isinstance(auth, dict) or auth.get("auth_mode") != "chatgpt":
        raise ValueError("Codex auth.json must use auth_mode chatgpt")
    tokens = auth.get("tokens")
    if not isinstance(tokens, dict) or any(not isinstance(tokens.get(k), str) or not tokens[k].strip()
                                          for k in ("access_token", "refresh_token", "id_token")):
        raise ValueError("Codex auth.json needs access, refresh and id tokens; reseed with codex login")
    return auth


def _token_secrets(tokens: dict) -> list[str]:
    # Codex can store structured metadata alongside the required token strings.
    # Keep containers out of the redactor, but still protect nested credentials.
    # Preserve every direct token. For nested metadata use the existing eight-character
    # cutoff so short labels such as "pro" cannot block an unrelated review.
    secrets = [v for v in tokens.values() if isinstance(v, str) and v]
    pending = [v for v in tokens.values() if isinstance(v, (dict, list))]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
        elif isinstance(value, str) and len(value) >= 8:
            secrets.append(value)
    return secrets


def _auth_secrets(text: str) -> list[str]:
    try:
        tokens = json.loads(text).get("tokens") or {}
    except (ValueError, AttributeError):
        return []
    return _token_secrets(tokens) if isinstance(tokens, dict) else []


def _atomic_write(path: Path, text: str) -> None:
    # Same-directory rename preserves the last valid cache after power loss.
    temporary = path.with_name(path.name + ".bcr_atom_temp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        if os.name != "nt":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        if os.name != "nt":
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def account_lock(home: Path, deadline: float):
    """OS lock survives crashes without stale-lock removal; never delete the lock file."""
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(home / ".review-auth.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if os.name == "nt":
            import msvcrt
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"0")
            lock = lambda: msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)  # noqa: E731
        else:
            import fcntl
            lock = lambda: fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # noqa: E731
        while True:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                lock()
                break
            except (BlockingIOError, PermissionError):
                if time.monotonic() >= deadline:
                    raise TimeoutError("Timed out waiting for Codex account auth lock") from None
                time.sleep(min(0.2, max(0, deadline - time.monotonic())))
        yield
    finally:
        os.close(fd)


class CodexProgress(ProgressLog):
    """Log `codex exec --json` events: messages, commands and their exit codes, errors.

    Command output is never logged (it may contain anything the model read). Stderr and
    error messages are held back and printed after the run, once a refreshed login is
    known and can be redacted too: a failed refresh reports the new token.
    """

    HELD = ("stderr", "error")

    def __init__(self, secrets: list[str] | None = None):
        super().__init__("Codex", secrets)
        self.held: list[tuple[str, str]] = []
        self.error = ""
        self.turns = 0

    def write(self, label: str, value: object = "") -> None:
        if label in self.HELD:
            self.held.append((label, value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)))
            return
        super().write(label, value)

    def flush_held(self, extra_secrets: list[str]) -> None:
        self.secrets.extend(extra_secrets)
        for label, line in self.held[-200:]:
            super().write(label, line)
        self.held.clear()

    def event(self, event: dict) -> None:
        kind = event.get("type")
        item = event.get("item") if isinstance(event.get("item"), dict) else {}
        item_type = item.get("type")
        if kind == "item.completed" and item_type == "agent_message":
            self.write("message", item.get("text", ""))
        elif kind == "item.started" and item_type == "command_execution":
            self.write("command", item.get("command", ""))
        elif kind == "item.completed" and item_type == "command_execution":
            self.write("command exit", str(item.get("exit_code")))
        elif kind == "item.completed" and item_type == "mcp_tool_call":
            self.write("tool", {"server": item.get("server"), "tool": item.get("tool"), "status": item.get("status")})
        elif kind == "item.completed" and item_type == "error":
            self.write("error", item.get("message", ""))
        elif kind == "turn.completed":
            self.turns += 1
            self.write("usage", event.get("usage") or {})
        elif kind == "turn.failed":
            self.error = str((event.get("error") or {}).get("message", "")) or "turn failed"
            self.write("error", self.error)
        elif kind == "error":
            self.error = str(event.get("message", "")) or "error"
            self.write("error", self.error)
        elif kind in ("thread.started", "turn.started"):
            self.write("status", kind)
        # Reasoning, file changes and unknown payloads are not logs.


class CodexExited(RuntimeError):
    """Codex exited non-zero; the message is built once the refreshed login is known."""

    def __init__(self, code: int):
        super().__init__(f"Codex exited with {code}")
        self.code = code


def _execute(cmd: list[str], prompt: str, cwd: str, env: dict, timeout_s: float, log: CodexProgress) -> None:
    if timeout_s <= 0:
        raise TimeoutError("Codex review timeout elapsed while waiting for authentication")
    code = run_stream(cmd, prompt, cwd, env, timeout_s, log, lambda _event: None)
    if code:
        raise CodexExited(code)


def validate_auth(auth_mode: str, *, account_home: str = "", auth_json: str = "", api_key: str = "",
                  access_token: str = "", auth_storage: str = "bindy-secret", cwd: str = "",
                  persist: bool = False) -> None:
    """Reject ambiguous credential settings before anything runs."""
    if auth_mode not in AUTH_MODES:
        raise ValueError("codex_auth_mode must be chatgpt, api-key or access-token")
    if auth_mode == "chatgpt":
        if api_key or access_token:
            raise ValueError("ChatGPT auth cannot be mixed with API/access tokens")
        if auth_storage == "directory":
            if not account_home or persist:
                raise ValueError("Directory auth requires codex_home and no secret write-back")
            home = Path(account_home)
            workspace = Path(cwd or ".").resolve()
            if not home.is_absolute() or home.resolve() == workspace or workspace in home.resolve().parents:
                raise ValueError("codex_home must be an absolute persistent path outside the checkout")
        elif auth_storage == "bindy-secret":
            if account_home or not auth_json or not persist:
                raise ValueError("Secret auth requires codex_auth_json and secret write-back, without codex_home")
        else:
            raise ValueError("codex_auth_storage must be bindy-secret or directory")
    elif account_home or auth_json or (auth_mode == "api-key" and (not api_key or access_token)) or (
            auth_mode == "access-token" and (not access_token or api_key)):
        raise ValueError("Provide only the credential matching codex_auth_mode; codex_home and codex_auth_json are for chatgpt only")


def run_codex(prompt: str, binary: str, model: str, effort: str, cwd: str, timeout_s: int,
              *, auth_mode: str, account_home: str = "", auth_json: str = "",
              api_key: str = "", access_token: str = "", auth_storage: str = "bindy-secret",
              persist_auth: Callable[[str], None] | None = None, yolo: bool = False) -> ClaudeAnswer:
    if timeout_s <= 0:
        raise ValueError("timeout_minutes must be positive")
    if effort not in EFFORTS:
        raise ValueError("codex_effort must be minimal, low, medium, high or xhigh")
    validate_auth(auth_mode, account_home=account_home, auth_json=auth_json, api_key=api_key,
                  access_token=access_token, auth_storage=auth_storage, cwd=cwd, persist=persist_auth is not None)
    deadline = time.monotonic() + timeout_s
    with tempfile.TemporaryDirectory(prefix="bcr-codex-") as folder:
        run_home = Path(folder)
        schema, output = run_home / "review-schema.json", run_home / "review-result.json"
        schema.write_text(json.dumps(REVIEW_SCHEMA), encoding="utf-8")
        cmd = build_command(binary, model, effort, schema, output, yolo=yolo)
        credential = api_key if auth_mode == "api-key" else access_token
        env = codex_env(run_home, auth_mode, credential)
        secrets = [credential] if credential else []
        log = CodexProgress(secrets)
        refreshed_secrets: list[str] = []
        exited: CodexExited | None = None
        try:
            if auth_mode == "chatgpt":
                with _account_source(auth_storage, account_home, auth_json, persist_auth, deadline) as (current, save):
                    secrets.extend(_token_secrets(read_auth(current)["tokens"]))
                    log.secrets.extend(secrets)
                    auth_path = run_home / "auth.json"
                    _atomic_write(auth_path, current)
                    try:
                        _execute(cmd, prompt, cwd, env, deadline - time.monotonic(), log)
                    except CodexExited as error:
                        exited = error
                    finally:
                        # Save even a failed run's refresh: the old refresh token is already void.
                        refreshed = auth_path.read_text(encoding="utf-8")
                        refreshed_secrets = _auth_secrets(refreshed)
                        secrets.extend(refreshed_secrets)
                        if refreshed != current:
                            read_auth(refreshed)
                            save(refreshed)
            else:
                try:
                    _execute(cmd, prompt, cwd, env, deadline - time.monotonic(), log)
                except CodexExited as error:
                    exited = error
        finally:
            log.flush_held(refreshed_secrets)
        if exited is not None:
            detail = f": {log.redact(log.error)[:500]}" if log.error else ""
            raise RuntimeError(f"Codex exited with {exited.code}{detail}; check CLI version, auth and model access")
        if not output.is_file():
            raise ValueError("Codex completed without a review result file")
        text = output.read_text(encoding="utf-8")
        if any(isinstance(secret, str) and secret and secret in text for secret in secrets):
            raise ValueError("Codex output contained credentials; refusing to publish it")
        answer = parse_answer(text)
        answer.turns = log.turns or None
        return answer


@contextmanager
def _account_source(storage: str, directory: str, seed: str, persist: Callable[[str], None] | None,
                    deadline: float):
    if storage == "bindy-secret":
        # The workflow must serialize every job using this login (concurrency group)
        # before the secret snapshot is injected; a lock inside a job cannot do that.
        read_auth(seed)
        yield seed, persist
    else:
        home = Path(directory)
        with account_lock(home, deadline):
            stored = home / "auth.json"
            if not stored.exists():
                if not seed:
                    raise ValueError("codex_home has no auth.json; seed it once with codex_auth_json or codex login")
                read_auth(seed)
                _atomic_write(stored, seed)
            current = stored.read_text(encoding="utf-8")
            read_auth(current)
            yield current, lambda refreshed: _atomic_write(stored, refreshed)
