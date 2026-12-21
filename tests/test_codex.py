from __future__ import annotations

import contextlib
import copy
import io
import json
import os
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

from helpers import FakeBindy

import test_flows
from bindy_claude_review import codex, main, prompts, publish
from bindy_claude_review.bindy import Bindy
from bindy_claude_review.claude import Finding, Resolution
from test_flows import comment_event, config, pull_event

RESULT = {
    "status": "completed", "summary": "未发现需要阻塞合并的问题",
    "findings": [{"path": "src/app.py", "line": 3, "side": "new", "severity": "high",
                  "title": "Wrong value", "body": "Use the correct value."}],
    "resolved": [{"id": "dsp_0123", "note": "The value is corrected."}],
}
AUTH = {"auth_mode": "chatgpt", "tokens": {"access_token": "fixture-access-secret",
        "refresh_token": "fixture-refresh-secret", "id_token": "fixture-id-secret"}, "last_refresh": "old"}


def codex_config(workspace: str = "checkout", event_name: str = "pull_request", event: dict | None = None, **overrides):
    overrides.setdefault("provider", "codex")
    overrides.setdefault("codex_auth_json", json.dumps(AUTH))
    overrides.setdefault("repository_id", "rep_1")
    return config(workspace, event_name, event or {}, **overrides)


class CodexContractTest(unittest.TestCase):
    def test_strict_result_and_paths(self):
        answer = codex.parse_answer(json.dumps(RESULT))
        self.assertEqual(answer.findings, [Finding(**RESULT["findings"][0])])
        self.assertEqual(answer.resolved, [Resolution("dsp_0123", "The value is corrected.")])
        invalid = ["not json", "[]", '{}']
        for path in ("../credentials", "/etc/passwd", "C:/auth.json", "a\\b", "."):
            value = copy.deepcopy(RESULT)
            value["findings"][0]["path"] = path
            invalid.append(json.dumps(value))
        for field, bad in (("line", True), ("line", -1), ("severity", "urgent"), ("body", " ")):
            value = copy.deepcopy(RESULT)
            value["findings"][0][field] = bad
            invalid.append(json.dumps(value))
        value = copy.deepcopy(RESULT)
        value["summary"] = ""
        invalid.append(json.dumps(value))
        value = copy.deepcopy(RESULT)
        del value["resolved"]
        invalid.append(json.dumps(value))
        # Bindy comment ids are strings; a number cannot name a posted comment
        value = copy.deepcopy(RESULT)
        value["resolved"][0]["id"] = 123
        invalid.append(json.dumps(value))
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ValueError):
                codex.parse_answer(value)

    def test_schema_requires_every_field_and_string_ids(self):
        finding = codex.REVIEW_SCHEMA["properties"]["findings"]["items"]
        self.assertEqual(set(finding["required"]), {"path", "line", "side", "severity", "title", "body"})
        self.assertEqual(codex.REVIEW_SCHEMA["properties"]["resolved"]["items"]["properties"]["id"]["type"], "string")

    def test_file_level_design_findings_block_without_fabricated_line_numbers(self):
        result = copy.deepcopy(RESULT)
        result["findings"][0]["line"] = 0
        result["resolved"] = []
        answer = codex.parse_answer(json.dumps(result))
        cfg = codex_config(fail_on="high")
        self.assertEqual(main.gate(cfg, answer), 1)
        anchored, loose = publish.split_anchorable(answer.findings, {})
        self.assertEqual(anchored, [])
        text = publish.loose_section(loose)
        self.assertIn("`src/app.py`", text)
        self.assertNotIn("src/app.py:0", text)
        self.assertEqual(main.gate(cfg, codex.parse_answer(json.dumps({
            "status": "completed", "summary": "Design approved.", "findings": [], "resolved": []}))), 0)

    def test_blocked_is_not_a_clean_review(self):
        with self.assertRaisesRegex(ValueError, "could not complete"):
            codex.parse_answer(json.dumps(dict(RESULT, status="blocked", findings=[], resolved=[])))
        for status in ("", "unknown"):
            with self.assertRaises(ValueError):
                codex.parse_answer(json.dumps(dict(RESULT, status=status)))
        missing = dict(RESULT)
        del missing["status"]
        with self.assertRaises(ValueError):
            codex.parse_answer(json.dumps(missing))

    def test_auth_never_fabricates_missing_tokens(self):
        for value in ({}, {"auth_mode": "api-key"}, {"auth_mode": "chatgpt", "tokens": {}}, []):
            with self.assertRaises(ValueError):
                codex.read_auth(json.dumps(value))
        self.assertEqual(codex.read_auth(json.dumps(AUTH)), AUTH)

    def test_command_is_read_only_and_has_no_approval_or_user_config(self):
        cmd = codex.build_command("codex", "chosen-model", "high", Path("schema"), Path("out"))
        self.assertEqual(cmd[cmd.index("--sandbox") + 1], "read-only")
        self.assertEqual(cmd[cmd.index("--ask-for-approval") + 1], "never")
        for flag in ("--ephemeral", "--ignore-user-config", "--ignore-rules", "--output-schema", "--json"):
            self.assertIn(flag, cmd)
        self.assertIn('web_search="disabled"', cmd)
        self.assertEqual(cmd[cmd.index("--model") + 1], "chosen-model")
        self.assertEqual(cmd[-1], "-")

    def test_env_only_exposes_the_selected_credential(self):
        source = {"PATH": "/bin", "HOME": "/home/runner", "BCR_BINDY_TOKEN": "bot-secret",
                  "BCR_CODEX_AUTH_JSON": "auth-secret", "GITHUB_TOKEN": "job-secret",
                  "CLAUDE_CODE_OAUTH_TOKEN": "claude-secret", "CODEX_API_KEY": "ambient-api-key",
                  "CODEX_ACCESS_TOKEN": "ambient-token", "OPENAI_API_KEY": "ambient-openai", "CODEX_HOME": "/personal"}
        for mode, key in (("chatgpt", None), ("api-key", "CODEX_API_KEY"), ("access-token", "CODEX_ACCESS_TOKEN")):
            env = codex.codex_env(Path("/isolated"), mode, "selected-credential", source)
            expected = {"PATH": "/bin", "HOME": str(Path("/isolated")), "CODEX_HOME": str(Path("/isolated"))}
            if key:
                expected[key] = "selected-credential"
            self.assertEqual(env, expected)

    def test_yolo_has_no_sandbox_or_approval_flags_and_rejects_config_typos(self):
        cmd = codex.build_command("codex", "", "", Path("schema"), Path("out"), yolo=True)
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", cmd)
        self.assertNotIn("--sandbox", cmd)
        self.assertNotIn("--ask-for-approval", cmd)
        cfg = main.load_config({"BCR_PROVIDER": "codex", "BCR_CODEX_YOLO": "true",
                               "BCR_CODEX_AUTH_MODE": "api-key", "BCR_OPENAI_API_KEY": "key"})
        with mock.patch.object(codex, "run_codex", return_value=codex.parse_answer(json.dumps(RESULT))) as run:
            main.run_model(cfg, prompts.OUTPUT_CONTRACT)
        self.assertIs(run.call_args.kwargs["yolo"], True)
        with self.assertRaisesRegex(ValueError, "codex_yolo"):
            main.load_config({"BCR_CODEX_YOLO": "typo"})

    def test_config_and_prompt_route_to_codex(self):
        cfg = main.load_config({"BCR_PROVIDER": "Codex", "BCR_CODEX_AUTH_MODE": "api-key",
                                "BCR_OPENAI_API_KEY": "chosen-key", "BCR_CODEX_EFFORT": "high",
                                "GITHUB_REPOSITORY": "git/rep_9"})
        self.assertEqual((cfg.provider, cfg.codex_auth_mode, cfg.openai_api_key, cfg.repository_id),
                         ("codex", "api-key", "chosen-key", "rep_9"))
        self.assertEqual((cfg.codex_auth_storage, cfg.codex_secret_name), ("bindy-secret", "CODEX_AUTH_JSON"))
        with mock.patch.object(codex, "run_codex", return_value=codex.parse_answer(json.dumps(RESULT))) as run:
            main.run_model(cfg, "rules\n" + prompts.OUTPUT_CONTRACT)
        prompt = run.call_args.args[0]
        self.assertNotIn("BEGIN_BINDY_REVIEW_JSON", prompt)
        self.assertIn(prompts.CODEX_OUTPUT_CONTRACT, prompt)
        self.assertEqual(run.call_args.kwargs["api_key"], "chosen-key")
        self.assertIsNone(run.call_args.kwargs["persist_auth"])


class SecretWriteBackTest(unittest.TestCase):
    def setUp(self):
        self.bindy = FakeBindy()
        self.bindy.tokens.add("secrets-only-token")
        patch = mock.patch.object(main, "Bindy", side_effect=lambda url, token, pull: self.bindy.client(pull, token))
        patch.start()
        self.addCleanup(patch.stop)

    def test_preflight_writes_the_current_value_then_the_callback_saves_refreshes(self):
        cfg = codex_config()
        with mock.patch.object(codex, "run_codex") as run:
            run.return_value = codex.parse_answer(json.dumps(RESULT))
            main.run_model(cfg, prompts.OUTPUT_CONTRACT)
            self.assertEqual(self.bindy.secret_writes, [("secret-token", "rep_1", "CODEX_AUTH_JSON", json.dumps(AUTH))])
            run.call_args.kwargs["persist_auth"]("new-cache")
        self.assertEqual(self.bindy.secret_writes[-1], ("secret-token", "rep_1", "CODEX_AUTH_JSON", "new-cache"))

    def test_a_separate_secrets_token_and_secret_name_are_used(self):
        cfg = codex_config(codex_secrets_token="secrets-only-token", codex_secret_name="TEAM_CODEX")
        with mock.patch.object(codex, "run_codex", return_value=codex.parse_answer(json.dumps(RESULT))):
            main.run_model(cfg, prompts.OUTPUT_CONTRACT)
        self.assertEqual(self.bindy.secret_writes[0][:3], ("secrets-only-token", "rep_1", "TEAM_CODEX"))

    def test_failed_preflight_never_starts_codex_and_never_echoes_the_login(self):
        self.bindy.secret_status = 403
        cfg = codex_config()
        with mock.patch.object(codex, "run_codex") as run:
            with self.assertRaisesRegex(RuntimeError, "HTTP 403") as failure:
                main.run_model(cfg, "review")
            run.assert_not_called()
        self.assertNotIn("fixture-refresh-secret", str(failure.exception))

    def test_bad_secret_settings_fail_before_any_write(self):
        for overrides, error in (({"codex_secret_name": "GITHUB_X"}, "codex_secret_name"),
                                 ({"codex_secret_name": "bad-name"}, "codex_secret_name"),
                                 ({"repository_id": ""}, "repository id"),
                                 ({"server_url": "http://bindy.example.com"}, "HTTPS"),
                                 ({"codex_auth_json": "{}"}, "chatgpt")):
            with self.subTest(overrides=overrides), mock.patch.object(codex, "run_codex") as run:
                with self.assertRaisesRegex(ValueError, error):
                    main.run_model(codex_config(**overrides), "review")
                run.assert_not_called()
        self.assertEqual(self.bindy.secret_writes, [])

    def test_the_repository_comes_from_the_pull_request(self):
        """The secret goes to the reviewed pull request's repository, whatever the environment says."""
        with tempfile.TemporaryDirectory() as workspace, \
                mock.patch.object(main, "checkout_pull_head"), mock.patch.object(main, "strip_checkout_credentials"), \
                mock.patch.object(codex, "run_codex", return_value=codex.parse_answer(json.dumps({**RESULT, "resolved": []}))):
            cfg = codex_config(workspace, "pull_request", pull_event(), repository_id="")
            self.assertEqual(main.dispatch(cfg, self.bindy.client()), 0)
        self.assertEqual(self.bindy.secret_writes[0][1], "rep_1")

    def test_write_errors_are_sanitized(self):
        self.bindy.secret_status = 500
        with self.assertRaisesRegex(RuntimeError, "HTTP 500") as failure:
            self.bindy.client().set_repo_secret("rep_1", "CODEX_AUTH_JSON", json.dumps(AUTH))
        self.assertNotIn("fixture-refresh-secret", str(failure.exception))


FIXTURE_CLI = '''\
import json, os, pathlib, sys, time
mode = sys.argv[1]
prompt = sys.stdin.read()
output = pathlib.Path(sys.argv[sys.argv.index('--output-last-message') + 1])
home = pathlib.Path(os.environ['CODEX_HOME'])
result = json.loads(sys.argv[2])
def event(value):
    print(json.dumps(value), flush=True)
event({'type': 'thread.started', 'thread_id': 't1'})
event({'type': 'turn.started'})
event({'type': 'item.started', 'item': {'type': 'command_execution', 'command': 'git diff --stat'}})
event({'type': 'item.completed', 'item': {'type': 'command_execution', 'command': 'git diff --stat',
       'aggregated_output': 'OUTPUT-NEVER-LOGGED', 'exit_code': 0}})
if mode in ('refresh', 'refresh-fail'):
    auth = json.loads((home / 'auth.json').read_text())
    if 'extra' in auth['tokens']:
        event({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'old fixture-nested-old'}})
        auth['tokens']['extra']['items'][0] = 'fixture-nested-new'
        print('new fixture-nested-new', file=sys.stderr)
    auth['tokens']['refresh_token'] = 'fixture-rotated-secret'
    auth['last_refresh'] = 'new'
    (home / 'auth.json').write_text(json.dumps(auth))
if mode == 'env':
    result['summary'] = ','.join(sorted(k for k in os.environ if k.startswith('BCR_') or 'BINDY' in k
        or k in ('GITHUB_TOKEN', 'CLAUDE_CODE_OAUTH_TOKEN', 'OPENAI_API_KEY'))) or 'No leaked secrets'
if mode == 'timeout':
    time.sleep(30)
if mode not in ('missing', 'fail', 'refresh-fail'):
    output.write_text('bad json' if mode == 'bad-json' else json.dumps(result), encoding='utf-8')
if mode in ('fail', 'refresh-fail'):
    # Both the old and the rotated refresh token reach stderr: neither may be printed.
    print('refresh failed fixture-refresh-secret fixture-rotated-secret', file=sys.stderr)
    event({'type': 'turn.failed', 'error': {'message': 'unauthorized fixture-rotated-secret'}})
    sys.exit(42)
event({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'review done'}})
event({'type': 'turn.completed', 'usage': {'input_tokens': 10, 'output_tokens': 5}})
'''


class CodexProcessTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.workspace = self.root / "checkout"
        self.workspace.mkdir()
        self.home = self.root / "persistent-auth"
        self.script = self.root / "fixture_cli.py"
        self.script.write_text(textwrap.dedent(FIXTURE_CLI), encoding="utf-8")
        self.output = ""

    def run_cli(self, mode="ok", result=None, **kwargs):
        original = codex.build_command

        def command(binary, model, effort, schema, output, **options):
            return [sys.executable, str(self.script), mode, json.dumps(RESULT if result is None else result)] + original(
                binary, model, effort, schema, output, **options)[1:]
        buffer = io.StringIO()
        try:
            with mock.patch.object(codex, "build_command", side_effect=command), contextlib.redirect_stdout(buffer):
                return codex.run_codex("review", sys.executable, "", "", str(self.workspace),
                                       kwargs.pop("timeout_s", 10), **kwargs)
        finally:
            self.output = buffer.getvalue()

    def account(self, **kwargs):
        return self.run_cli(auth_mode="chatgpt", auth_storage="directory", account_home=str(self.home), **kwargs)

    def test_progress_logs_messages_and_commands_but_never_command_output(self):
        answer = self.run_cli(auth_mode="api-key", api_key="fixture-api-secret")
        self.assertEqual(answer.turns, 1)
        self.assertIn("[Codex] command: git diff --stat", self.output)
        self.assertIn("[Codex] message: review done", self.output)
        self.assertNotIn("OUTPUT-NEVER-LOGGED", self.output)

    def test_bootstrap_refresh_and_reuse_never_restore_old_seed(self):
        self.account(mode="refresh", auth_json=json.dumps(AUTH))
        current = json.loads((self.home / "auth.json").read_text())
        self.assertEqual(current["tokens"]["refresh_token"], "fixture-rotated-secret")
        self.account(auth_json="old invalid seed ignored after bootstrap")
        self.assertEqual(json.loads((self.home / "auth.json").read_text()), current)
        self.assertEqual(sorted(p.name for p in self.home.iterdir()), [".review-auth.lock", "auth.json"])
        if os.name != "nt":
            self.assertEqual((self.home / "auth.json").stat().st_mode & 0o777, 0o600)

    def test_refresh_is_preserved_and_both_tokens_redacted_when_cli_fails(self):
        with self.assertRaisesRegex(RuntimeError, "exited with 42") as failure:
            self.account(mode="refresh-fail", auth_json=json.dumps(AUTH))
        self.assertEqual(json.loads((self.home / "auth.json").read_text())["last_refresh"], "new")
        for secret in ("fixture-refresh-secret", "fixture-rotated-secret"):
            self.assertNotIn(secret, str(failure.exception))
            self.assertNotIn(secret, self.output)
        self.assertIn("[Codex] stderr: refresh failed [REDACTED] [REDACTED]", self.output)

    def test_secret_round_trip_saves_rotated_auth_on_success_and_failure(self):
        for mode in ("refresh", "refresh-fail"):
            stored = []
            options = dict(auth_mode="chatgpt", auth_json=json.dumps(AUTH), persist_auth=stored.append)
            if mode == "refresh-fail":
                with self.assertRaisesRegex(RuntimeError, "exited with 42"):
                    self.run_cli(mode=mode, **options)
            else:
                self.run_cli(mode=mode, **options)
            self.assertEqual(len(stored), 1)
            self.assertEqual(json.loads(stored[0])["tokens"]["refresh_token"], "fixture-rotated-secret")
            self.assertFalse(self.home.exists())
            self.run_cli(auth_mode="chatgpt", auth_json=stored[0], persist_auth=stored.append)
            self.assertEqual(len(stored), 1, "Unchanged auth does not need another write-back")

    def test_nested_token_values_are_redacted_before_and_after_refresh(self):
        auth = copy.deepcopy(AUTH)
        auth["tokens"]["extra"] = {"items": ["fixture-nested-old", None, 42, False], "plan": "pro"}
        stored = []
        options = dict(auth_mode="chatgpt", auth_json=json.dumps(auth), persist_auth=stored.append)
        self.run_cli(mode="refresh", result=dict(RESULT, summary="No problems found"), **options)
        self.assertIn("[Codex] status: thread.started", self.output)
        self.assertIn("old [REDACTED]", self.output)
        self.assertIn("new [REDACTED]", self.output)
        self.assertNotIn("fixture-nested", self.output)
        self.assertEqual(json.loads(stored[0])["tokens"]["extra"]["items"], ["fixture-nested-new", None, 42, False])
        for token in ("fixture-nested-old", "fixture-nested-new"):
            with self.assertRaisesRegex(ValueError, "contained credentials"):
                self.run_cli(mode="refresh", result=dict(RESULT, summary=token), **options)

    def test_secret_write_failure_cannot_publish_a_successful_review(self):
        with self.assertRaisesRegex(RuntimeError, "write-back failed"):
            self.run_cli(mode="refresh", auth_mode="chatgpt", auth_json=json.dumps(AUTH),
                         persist_auth=mock.Mock(side_effect=RuntimeError("write-back failed")))

    def test_missing_or_corrupt_auth_fails_without_replacing_it(self):
        with self.assertRaisesRegex(ValueError, "seed it once"):
            self.account()
        path = self.home / "auth.json"
        path.write_text("corrupt", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "invalid JSON"):
            self.account(auth_json=json.dumps(AUTH))
        self.assertEqual(path.read_text(), "corrupt")

    def test_lock_prevents_concurrent_refresh_and_releases_after_errors(self):
        with codex.account_lock(self.home, time.monotonic() + 1):
            with self.assertRaisesRegex(TimeoutError, "auth lock"):
                with codex.account_lock(self.home, time.monotonic() + 0.02):
                    self.fail("Second job acquired the same auth cache")
        self.account(auth_json=json.dumps(AUTH))

    def test_explicit_api_and_access_tokens_and_environment_isolation(self):
        with mock.patch.dict(os.environ, {"BCR_BINDY_TOKEN": "bot-secret", "GITHUB_TOKEN": "job-secret",
                                         "CLAUDE_CODE_OAUTH_TOKEN": "claude-secret", "OPENAI_API_KEY": "ambient"}):
            answer = self.run_cli(mode="env", auth_mode="api-key", api_key="fixture-api-secret")
        self.assertEqual(answer.summary, "No leaked secrets")
        self.run_cli(auth_mode="access-token", access_token="fixture-access-token")
        self.assertFalse(self.home.exists())

    def test_failures_missing_output_and_invalid_output_never_return_success(self):
        for mode, error in (("fail", RuntimeError), ("missing", ValueError), ("bad-json", ValueError)):
            with self.subTest(mode=mode), self.assertRaises(error):
                self.run_cli(mode=mode, auth_mode="api-key", api_key="fixture-api-secret")
        result = copy.deepcopy(RESULT)
        result["summary"] = "leaked fixture-api-secret"
        with self.assertRaisesRegex(ValueError, "contained credentials"):
            self.run_cli(result=result, auth_mode="api-key", api_key="fixture-api-secret")

    def test_timeout_never_publishes_and_releases_account_lock(self):
        with self.assertRaisesRegex(TimeoutError, "timeout_minutes"):
            self.account(mode="timeout", timeout_s=1, auth_json=json.dumps(AUTH))
        self.account()

    def test_bad_auth_options_are_rejected(self):
        options = [
            {"auth_mode": "typo"}, {"auth_mode": "api-key"}, {"auth_mode": "access-token"},
            {"auth_mode": "api-key", "api_key": "a", "access_token": "b"},
            {"auth_mode": "api-key", "api_key": "a", "auth_json": json.dumps(AUTH)},
            {"auth_mode": "chatgpt", "auth_storage": "directory", "account_home": str(self.workspace)},
            {"auth_mode": "chatgpt", "auth_storage": "directory", "account_home": str(self.workspace / "cache")},
            {"auth_mode": "chatgpt", "auth_storage": "directory", "account_home": "relative"},
            {"auth_mode": "chatgpt", "account_home": str(self.home), "api_key": "a"},
            {"auth_mode": "chatgpt", "auth_json": json.dumps(AUTH)},
            {"auth_mode": "chatgpt", "auth_json": "invalid", "persist_auth": mock.Mock()},
            {"auth_mode": "chatgpt", "auth_storage": "typo"},
        ]
        for option in options:
            with self.subTest(option=option), self.assertRaises(ValueError):
                self.run_cli(**option)


class CodexMainTest(unittest.TestCase):
    def run_main(self, cfg) -> int:
        with mock.patch.object(main, "load_config", return_value=cfg), \
                mock.patch.object(main, "dispatch", return_value=0) as dispatch, \
                contextlib.redirect_stdout(io.StringIO()) as out:
            code = main.main()
        self.output = out.getvalue()
        self.dispatched = dispatch.called
        return code

    def test_invalid_codex_settings_fail_before_anything_runs(self):
        event = pull_event()
        for overrides in ({"provider": "gpt"}, {"codex_auth_mode": "typo"}, {"codex_effort": "max"},
                          {"codex_auth_json": ""}, {"codex_auth_storage": "gitea-secret"}):
            with self.subTest(overrides=overrides):
                self.assertEqual(self.run_main(codex_config("checkout", "pull_request", event, **overrides)), 1)
                self.assertFalse(self.dispatched)
                self.assertIn("::error::", self.output)

    def test_valid_codex_settings_dispatch(self):
        self.assertEqual(self.run_main(codex_config("checkout", "pull_request", pull_event())), 0)
        self.assertTrue(self.dispatched)


class CodexFlowTest(test_flows.FlowTest):
    """Run the existing posting/deduplication/stale-result suite with Codex too."""

    def review(self, **overrides):
        overrides["provider"] = "codex"
        return super().review(**overrides)

    def test_codex_labels_keep_existing_comment_markers(self):
        self.review()
        summary = self.summaries()[0]["body"]
        self.assertIn("Codex review", summary)
        self.assertIn(publish.Markers().summary, summary)

    def test_codex_mention_uses_configured_trigger(self):
        cfg = config(self.workspace, "issue_comment", comment_event("alice", "@codex review this"),
                     provider="codex", trigger_phrase="@codex")
        self.assertEqual(main.dispatch(cfg, self.bindy.client()), 0)
        reply = next(c["body"] for c in self.bindy.conversation() if publish.Markers().reply in c["body"])
        self.assertIn("@alice", reply)
        self.assertIn("Codex review", reply)
        self.assertIn("Codex:", self.bindy.reviews[-1]["body"])


if __name__ == "__main__":
    unittest.main()
