from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

from helpers import DIFF

from bindy_claude_review import claude, main
from bindy_claude_review.bindy import Bindy, BindyError, HeadMoved
from bindy_claude_review.claude import Finding, Resolution, parse_answer
from bindy_claude_review.diff import changed_files, parse_unified_diff
from bindy_claude_review.publish import ANY_REVIEW_MARKER_RE, ANY_SUMMARY_RE, REVIEW_ID_RE, Markers, fingerprint, split_anchorable


class DiffTest(unittest.TestCase):
    def test_commentable_lines_on_both_sides(self):
        files = parse_unified_diff(DIFF)
        self.assertEqual(sorted(files), ["docs/old.md", "src/app.py"])
        app = files["src/app.py"]
        self.assertEqual(sorted(app.new), [1, 2, 3, 4, 5])
        self.assertEqual(sorted(app.old), [1, 2, 3, 4])
        self.assertEqual(sorted(files["docs/old.md"].old), [1, 2])
        self.assertEqual(files["docs/old.md"].new, set())

    def test_changed_files(self):
        self.assertEqual(changed_files(DIFF), ["docs/old.md", "src/app.py"])

    def test_no_newline_marker_does_not_shift_lines(self):
        text = "diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n-old\n\\ No newline at end of file\n+new\n"
        files = parse_unified_diff(text)
        self.assertEqual(files["a"].new, {1})
        self.assertEqual(files["a"].old, {1})


class AnswerTest(unittest.TestCase):
    def test_parses_json_block(self):
        text = (
            "Thinking out loud…\n"
            f"{claude.BEGIN}\n"
            '{"summary": "Looks good overall.", "findings": [{"path": "b/src/app.py", "line": "3", '
            '"side": "new", "severity": "HIGH", "title": "Off by one", "body": "y should be 2"}]}\n'
            f"{claude.END}\n"
        )
        answer = parse_answer(text)
        self.assertTrue(answer.structured)
        self.assertEqual(answer.summary, "Looks good overall.")
        self.assertEqual(answer.findings, [Finding("src/app.py", 3, "new", "high", "Off by one", "y should be 2")])

    def test_unknown_severity_and_missing_block(self):
        answer = parse_answer(f'{claude.BEGIN}{{"summary": "s", "findings": [{{"path": "a", "line": 1, "severity": "huge"}}]}}{claude.END}')
        self.assertEqual(answer.findings[0].severity, "medium")
        raw = parse_answer("plain text only")
        self.assertFalse(raw.structured)
        self.assertEqual(raw.summary, "plain text only")

    def test_parses_resolved_earlier_findings(self):
        answer = parse_answer(
            f'{claude.BEGIN}{{"summary": "s", "findings": [], "resolved": '
            f'[{{"id": " dsp_0a1b ", "note": " now checked "}}, {{"id": 123}}, {{"id": ""}}, {{"id": null}}, '
            f'{{"id": true}}, {{"id": ["x"]}}, {{"note": "no id"}}, 7]}}{claude.END}'
        )
        self.assertEqual(answer.resolved, [Resolution("dsp_0a1b", "now checked"), Resolution("123", "")])
        self.assertEqual(parse_answer(f'{claude.BEGIN}{{"summary": "s"}}{claude.END}').resolved, [])

    def test_claude_env_drops_secrets_it_does_not_need(self):
        env = claude.claude_env({
            "PATH": "/bin", "HOME": "/home/r", "BCR_BINDY_TOKEN": "x", "GITHUB_TOKEN": "y", "BINDY_REVIEW_TOKEN": "z",
            "INPUT_BINDY_TOKEN": "w", "CLAUDE_CODE_OAUTH_TOKEN": "c", "ANTHROPIC_API_KEY": "", "CLAUDE_CODE_FOO": "1",
        })
        self.assertEqual(env, {"PATH": "/bin", "HOME": "/home/r", "CLAUDE_CODE_OAUTH_TOKEN": "c", "CLAUDE_CODE_FOO": "1"})

    def test_command_is_read_only(self):
        cmd = claude.build_command("claude", "opus", ["git diff:*"])
        self.assertNotIn("--max-turns", cmd)
        allowed = cmd[cmd.index("--allowedTools") + 1]
        denied = cmd[cmd.index("--disallowedTools") + 1]
        self.assertIn("Bash(git diff:*)", allowed)
        for tool in ("Edit", "Write", "WebFetch"):
            self.assertIn(tool, denied)
            self.assertNotIn(tool, allowed.split(","))
        self.assertEqual(cmd[cmd.index("--model") + 1], "opus")
        self.assertEqual(cmd[cmd.index("--output-format") + 1], "stream-json")
        self.assertIn("--verbose", cmd)

    def test_claude_yolo_omits_tool_restrictions_and_rejects_typos(self):
        cmd = claude.build_command("claude", "opus", ["git diff:*"], yolo=True)
        self.assertNotIn("--max-turns", cmd)
        self.assertIn("--dangerously-skip-permissions", cmd)
        self.assertNotIn("--allowedTools", cmd)
        self.assertNotIn("--disallowedTools", cmd)
        self.assertTrue(main.load_config({"BCR_CLAUDE_YOLO": "true"}).claude_yolo)
        self.assertFalse(main.load_config({}).claude_yolo)
        with self.assertRaisesRegex(ValueError, "claude_yolo"):
            main.load_config({"BCR_CLAUDE_YOLO": "typo"})

    def test_config_reads_bcr_inputs_and_the_workflow_server(self):
        cfg = main.load_config({"BCR_BINDY_TOKEN": " t ", "GITHUB_SERVER_URL": "https://bindy.example.com",
                                "GITHUB_EVENT_NAME": "issue_comment", "BCR_MENTION_PERMISSION": "Read"})
        self.assertEqual((cfg.bindy_token, cfg.server_url, cfg.event_name, cfg.mention_permission),
                         ("t", "https://bindy.example.com", "issue_comment", "read"))
        self.assertEqual(main.load_config({"BCR_SERVER_URL": "https://other", "GITHUB_SERVER_URL": "x"}).server_url,
                         "https://other")


class AnchorTest(unittest.TestCase):
    def test_only_lines_in_the_diff_are_anchored(self):
        lines = parse_unified_diff(DIFF)
        inside = Finding("src/app.py", 3, "new", "high", "t", "b")
        removed = Finding("docs/old.md", 2, "old", "low", "t", "b")
        outside = Finding("src/app.py", 99, "new", "low", "t", "b")
        unknown = Finding("other.py", 1, "new", "low", "t", "b")
        anchored, loose = split_anchorable([inside, removed, outside, unknown], lines)
        self.assertEqual(anchored, [inside, removed])
        self.assertEqual(loose, [outside, unknown])

    def test_fingerprint_ignores_case_and_spacing(self):
        a = Finding("src/app.py", 3, "new", "high", "Off  by one", "x")
        b = Finding("src/app.py", 9, "new", "low", "off by ONE", "y")
        self.assertEqual(fingerprint(a), fingerprint(b))


class MarkersTest(unittest.TestCase):
    def test_marker_texts_without_a_review_id(self):
        legacy = Markers()
        self.assertEqual(legacy.summary, "<!-- bindy-claude-review:summary -->")
        self.assertEqual(legacy.finding("abcdef012345"), "<!-- bindy-claude-review:finding:abcdef012345 -->")
        self.assertEqual(legacy.fixed("111111111111"), "<!-- bindy-claude-review:fixed:111111111111 -->")
        self.assertEqual(legacy.finding_re.findall("x <!-- bindy-claude-review:finding:abcdef012345 --> y"), ["abcdef012345"])

    def test_any_review_patterns_recognise_gitea_claude_review_output(self):
        for body in ("<!-- gitea-claude-review:summary -->", "<!-- gitea-claude-review:design:summary -->"):
            self.assertTrue(ANY_SUMMARY_RE.search(body), body)
        self.assertTrue(ANY_REVIEW_MARKER_RE.search("text\n<!-- gitea-claude-review:reply -->"))
        self.assertIsNone(ANY_REVIEW_MARKER_RE.search("<!-- some-other-tool:summary -->"))

    def test_namespaced_markers_do_not_match_each_other(self):
        design, legacy = Markers("design"), Markers()
        self.assertEqual(design.summary, "<!-- bindy-claude-review:design:summary -->")
        body = design.finding("abcdef012345") + "\n" + design.fixed("111111111111")
        self.assertEqual(design.finding_re.findall(body), ["abcdef012345"])
        self.assertTrue(design.fixed_re.search(body))
        self.assertEqual(legacy.finding_re.findall(body), [])
        self.assertIsNone(legacy.fixed_re.search(body))
        self.assertEqual(Markers("sec").finding_re.findall(body), [])
        self.assertNotIn(legacy.summary, design.summary)
        for marker in (design.summary, legacy.summary):
            self.assertTrue(ANY_SUMMARY_RE.search(marker))
        self.assertIsNone(ANY_SUMMARY_RE.search(design.finding("abcdef012345")))

    def test_review_id_charset(self):
        for ok in ("design", "sec-2", "a_b", "x" * 32):
            self.assertTrue(REVIEW_ID_RE.fullmatch(ok), ok)
        for bad in ("Design", "has space", "-lead", "x" * 33, "a:b", "design\n"):
            self.assertIsNone(REVIEW_ID_RE.fullmatch(bad), bad)


class RetryTest(unittest.TestCase):
    def client(self, responses):
        calls = []

        def transport(method, url, headers, data):
            calls.append(method)
            result = responses.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        sleeps = []
        bindy = Bindy("https://bindy.example.com/", "t", "pr_7", transport=transport, sleep=sleeps.append)
        return bindy, calls, sleeps

    def test_reads_retry_on_gateway_errors_and_timeouts(self):
        bindy, calls, sleeps = self.client([(502, b"bad gateway"), TimeoutError("read timed out"), (200, b'{"id": "usr_bot"}')])
        self.assertEqual(bindy.current_user(), {"id": "usr_bot"})
        self.assertEqual(calls, ["GET", "GET", "GET"])
        self.assertEqual(sleeps, [3, 10])

    def test_reads_give_up_with_the_path_in_the_error(self):
        bindy, _, _ = self.client([TimeoutError("t1"), TimeoutError("t2"), TimeoutError("t3")])
        with self.assertRaisesRegex(BindyError, r"GET /me got no response: request failed after 3 attempt"):
            bindy.current_user()

    def test_writes_are_never_retried(self):
        bindy, calls, sleeps = self.client([TimeoutError("read timed out")])
        with self.assertRaisesRegex(BindyError, r"POST /pulls/pr_7/comments"):
            bindy.create_comment("hi")
        self.assertEqual((calls, sleeps), (["POST"], []))
        bindy, calls, _ = self.client([(502, b"bad gateway")])
        with self.assertRaises(BindyError):
            bindy.create_comment("hi")
        self.assertEqual(calls, ["POST"])

    def test_errors_show_the_servers_code_and_message(self):
        bindy, _, _ = self.client([(403, b'{"error": {"code": "forbidden", "message": "Only the author can edit"}}')])
        with self.assertRaisesRegex(BindyError, r"PATCH /pulls/pr_7/comments/dsp_1 returned HTTP 403: "
                                                r"forbidden: Only the author can edit") as caught:
            bindy.edit_comment("dsp_1", "x")
        self.assertEqual(caught.exception.status, 403)
        bindy, _, _ = self.client([(500, b"<html>oops</html>")])
        with self.assertRaisesRegex(BindyError, r"HTTP 500: <html>oops</html>"):
            bindy.edit_comment("dsp_1", "x")

    def test_a_review_for_an_older_head_is_refused(self):
        bindy, calls, _ = self.client([(409, b'{"error": {"code": "conflict", "message": "head moved"}}')])
        with self.assertRaises(HeadMoved):
            bindy.create_review("a" * 40, "body", [])
        self.assertEqual(calls, ["POST"])

    def test_pull_requests_take_the_event_payload_shape(self):
        raw = (b'{"id": "pr_7", "repoId": "rep_1", "number": 7, "title": "T", "description": "D", "state": "open", "draft": false,'
               b' "source": "feature", "target": "main", "head": "h1", "base": "b1", "url": "https://x/a/pr_7"}')
        bindy, _, _ = self.client([(200, raw)])
        self.assertEqual(bindy.pull(), {
            "id": "pr_7", "repo_id": "rep_1", "number": 7, "title": "T", "body": "D", "state": "open", "draft": False,
            "html_url": "https://x/a/pr_7", "head": {"ref": "feature", "sha": "h1"}, "base": {"ref": "main", "sha": "b1"},
        })


class SubprocessTest(unittest.TestCase):
    def test_nonzero_claude_exit_never_publishes_stdout_as_a_review(self):
        for stdout in ("Partial review text", '{"is_error": false, "result": "Looks fine"}'):
            def stream(cmd, prompt, cwd, env, timeout, log, receive):
                receive({"type": "result", "result": stdout, "is_error": False})
                return 1
            with self.subTest(stdout=stdout), mock.patch.object(claude, "run_stream", side_effect=stream):
                with self.assertRaisesRegex(RuntimeError, "Claude Code exited with 1"):
                    claude.run_claude("review", ["claude"], ".", 30)

    def test_claude_runs_without_the_bindy_token_and_envelope_is_read(self):
        # A stand-in for Claude Code: reports the prompt length and any leaked Bindy variables.
        script = textwrap.dedent("""\
            import json, os, sys
            prompt = sys.stdin.read()
            leaked = [k for k in os.environ if 'BINDY' in k or k.startswith('BCR_')]
            summary = 'ok ' + str(len(prompt)) + ' ' + ','.join(leaked)
            block = 'BEGIN_BINDY_REVIEW_JSON' + json.dumps({'summary': summary, 'findings': []}) + 'END_BINDY_REVIEW_JSON'
            print(json.dumps({'type': 'result', 'result': block, 'is_error': False, 'total_cost_usd': 0.1, 'num_turns': 2}))
        """)
        with tempfile.TemporaryDirectory() as tmp:
            fake = os.path.join(tmp, "fake_claude.py")
            with open(fake, "w", encoding="utf-8") as f:
                f.write(script)
            env = {"PATH": os.environ.get("PATH", ""), "BCR_BINDY_TOKEN": "secret", "BINDY_REVIEW_TOKEN": "secret",
                   "SYSTEMROOT": os.environ.get("SYSTEMROOT", "")}
            with mock.patch.dict(os.environ, env, clear=True):
                answer = claude.run_claude("hello", [sys.executable, fake], tmp, 30)
        self.assertEqual(answer.summary.strip(), "ok 5")
        self.assertEqual((answer.cost_usd, answer.turns), (0.1, 2))


if __name__ == "__main__":
    unittest.main()
