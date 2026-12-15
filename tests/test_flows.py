from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import BOT, PULL_ID, FakeBindy

from bindy_claude_review import main, publish
from bindy_claude_review.claude import ClaudeAnswer, Finding, Resolution

ALICE = {"id": "usr_alice", "name": "alice"}


def config(workspace: str, event_name: str, event: dict, **overrides) -> main.Config:
    cfg = main.Config(
        bindy_token="secret-token", server_url="https://bindy.example.com",
        event_name=event_name, event=event, workspace=workspace, model="opus",
        allowed_bash=["git diff:*"],
    )
    for key, value in overrides.items():
        setattr(cfg, key, value)
    return cfg


def pull_event(head_sha: str = "", node_id: str = PULL_ID) -> dict:
    pull = {"number": 7, "node_id": node_id, "head": {"ref": "feature", "sha": head_sha}, "base": {"ref": "main"}}
    return {"action": "synchronize", "number": 7, "pull_request": pull}


def comment_event(author: str, body: str, association: str = "COLLABORATOR", user_id: str = "") -> dict:
    return {
        "action": "created",
        "comment": {"id": "dsp_event", "node_id": "dsp_event", "body": body,
                    "user": {"login": author, "id": user_id or f"usr_{author}"}, "author_association": association},
        "issue": {"number": 7, "title": "Add feature", "body": "", "node_id": PULL_ID,
                  "pull_request": {"node_id": PULL_ID}},
    }


ANSWER = ClaudeAnswer(
    summary="One real problem.",
    findings=[
        Finding("src/app.py", 3, "new", "high", "Wrong default", "y must be 2."),
        Finding("src/app.py", 40, "new", "low", "Outside the diff", "still worth knowing"),
    ],
    cost_usd=0.42, turns=5,
)


class FlowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = self.tmp.name
        self.bindy = FakeBindy()
        self.prompts: list[str] = []
        patches = [
            mock.patch.object(main, "checkout_pull_head"),
            mock.patch.object(main, "strip_checkout_credentials"),
            mock.patch.object(main, "run_model", side_effect=self._fake_model),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.answer = ANSWER

    def tearDown(self):
        self.tmp.cleanup()

    def _fake_model(self, cfg, prompt):
        self.prompts.append(prompt)
        return self.answer

    def review(self, **overrides) -> int:
        cfg = config(self.workspace, "pull_request", pull_event(), **overrides)
        return main.dispatch(cfg, self.bindy.client())

    def summaries(self, markers: publish.Markers = publish.Markers()) -> list[dict]:
        return [c for c in self.bindy.conversation() if markers.summary in c["body"]]

    def test_review_posts_summary_and_inline_findings_once(self):
        self.assertEqual(self.review(), 0)
        summaries = self.summaries()
        self.assertEqual(len(summaries), 1)
        self.assertIn("One real problem.", summaries[0]["body"])
        self.assertIn("src/app.py:40", summaries[0]["body"])  # outside the diff → summary
        self.assertEqual(len(self.bindy.reviews), 1)
        inline = self.bindy.reviews[0]["comments"]
        self.assertEqual([(c["anchor"]["path"], c["anchor"]["line"], c["anchor"]["side"]) for c in inline],
                         [("src/app.py", 3, "new")])
        self.assertEqual(self.bindy.reviews[0]["head"], "abcdef1234567890")
        review_call = next(body for method, path, body in self.bindy.calls if path.endswith("/reviews"))
        self.assertEqual(review_call["verdict"], "comment")
        # The diff is handed to Claude as a file inside the workspace, ignored by git.
        diff_file = Path(self.workspace) / ".bindy-claude-review" / "pr-7.diff"
        self.assertTrue(diff_file.read_text(encoding="utf-8").startswith("diff --git"))
        self.assertIn(".bindy-claude-review/pr-7.diff", self.prompts[0])

        # Second run on a new commit: summary edited in place, no duplicate inline comment.
        self.bindy.pull["head"] = "1234567890abcdef"
        self.answer = ClaudeAnswer(summary="Still one problem.", findings=[Finding("src/app.py", 2, "new", "high", "wrong  DEFAULT", "again")])
        self.assertEqual(self.review(), 0)
        self.assertEqual(len(self.summaries()), 1)
        self.assertIn("Still one problem.", self.summaries()[0]["body"])
        self.assertEqual(len(self.bindy.reviews), 1)
        posted_id = self.bindy.reviews[0]["comments"][0]["id"]
        self.assertTrue(posted_id.startswith("dsp_"))
        self.assertIn(f"id {posted_id}: `src/app.py` (line 3 when posted) — Wrong default", self.prompts[1])

    def test_summary_is_found_beyond_the_first_page_of_comments(self):
        self.review()
        for index in range(7):
            self.bindy.add_comment(ALICE, f"chatter {index}")
        self.bindy.pull["head"] = "1234567890abcdef"
        self.answer = ClaudeAnswer(summary="Second pass.")
        self.review()
        self.assertEqual(len(self.summaries()), 1)
        self.assertIn("Second pass.", self.summaries()[0]["body"])

    def first_finding(self) -> dict:
        """Run one review that posts the "Wrong default" finding; return its line comment."""
        self.review()
        return self.bindy.reviews[0]["comments"][0]

    def push(self, sha: str, answer: ClaudeAnswer) -> None:
        self.bindy.pull["head"] = sha
        self.answer = answer
        self.assertEqual(self.review(), 0)

    def test_fixed_findings_are_marked_and_resolved(self):
        comment = self.first_finding()
        self.push("1111111111110000", ClaudeAnswer(summary="Fixed.", resolved=[Resolution(comment["id"], "y is now 2.")]))
        self.assertTrue(comment["body"].startswith("<!-- bindy-claude-review:fixed:111111111111 -->\n✅ **Fixed in `111111111111`**: y is now 2."))
        self.assertIn("**[high] Wrong default**", comment["body"])  # original text kept below the banner
        self.assertTrue(comment["resolved"])
        self.assertIn(("POST", f"/pulls/{PULL_ID}/comments/{comment['id']}/resolve", None), self.bindy.calls)
        summary = self.summaries()[0]["body"]
        self.assertIn("#### Fixed since the previous review\n- ✅ `src/app.py` — Wrong default\n  y is now 2.", summary)

        # A fixed finding is no longer handed to Claude; if it comes back, it is posted again.
        self.push("2222222222220000", ClaudeAnswer(summary="Regressed.", findings=[Finding("src/app.py", 3, "new", "high", "Wrong default", "back")]))
        self.assertNotIn(f"id {comment['id']}", self.prompts[-1])
        self.assertEqual(len(self.bindy.reviews), 2)
        self.assertNotIn("Fixed since", self.summaries()[0]["body"])

    def test_only_open_findings_of_the_bot_can_be_marked_fixed(self):
        comment = self.first_finding()
        comment["resolved"] = True  # a person resolved it: their decision stands
        before = comment["body"]
        self.push("1111111111110000", ClaudeAnswer(
            summary="s", resolved=[Resolution(comment["id"], "x"), Resolution("dsp_made_up", "made up")],
            findings=[Finding("src/app.py", 3, "new", "high", "Wrong default", "again")],
        ))
        self.assertEqual(comment["body"], before)
        self.assertNotIn(f"id {comment['id']}", self.prompts[-1])
        self.assertEqual(len(self.bindy.reviews), 1)  # accepted by a person: not posted again
        self.assertFalse(any(m in ("PATCH", "POST") and comment["id"] in p for m, p, _ in self.bindy.calls))

    def test_findings_of_other_members_are_not_the_bots(self):
        human = self.bindy.add_comment(ALICE, "**[high] Wrong default**\n\n" + publish.Markers().finding("abcdef012345"),
                                       anchor={"commit": "abc", "path": "src/app.py", "side": "new", "line": 3},
                                       resolved=False)
        self.review()
        self.assertNotIn(f"id {human['id']}", self.prompts[0])

    def test_reviews_with_different_ids_share_a_pull_request_without_touching_each_other(self):
        self.review()  # the default review posts its summary and the "Wrong default" finding
        default_finding = self.bindy.reviews[0]["comments"][0]
        self.answer = ClaudeAnswer(summary="Wrong layer.", findings=[Finding("src/app.py", 3, "new", "medium", "Belongs elsewhere", "move it")])
        self.assertEqual(self.review(review_id="design"), 0)
        summaries = sorted(c["body"].splitlines()[0] for c in self.bindy.conversation() if "summary -->" in c["body"])
        self.assertEqual(summaries, ["<!-- bindy-claude-review:design:summary -->", "<!-- bindy-claude-review:summary -->"])
        self.assertEqual(len(self.bindy.reviews), 2)
        design_finding = self.bindy.reviews[1]["comments"][0]
        self.assertIn("<!-- bindy-claude-review:design:finding:", design_finding["body"])
        # The design review was not told about the default review's open finding.
        self.assertNotIn(f"id {default_finding['id']}", self.prompts[1])

        # Each review edits only its own summary, and may only close out its own findings.
        self.bindy.pull["head"] = "1234567890abcdef"
        self.answer = ClaudeAnswer(summary="Design ok now.", resolved=[Resolution(default_finding["id"], "not mine")])
        self.assertEqual(self.review(review_id="design"), 0)
        self.assertEqual(len(self.summaries()) + len(self.summaries(publish.Markers("design"))), 2)
        self.assertIn("Design ok now.", self.summaries(publish.Markers("design"))[0]["body"])
        self.assertIn("One real problem.", self.summaries()[0]["body"])
        self.assertNotIn("Fixed in", default_finding["body"])
        self.assertFalse(default_finding["resolved"])
        self.assertIn(f"id {design_finding['id']}", self.prompts[2])
        self.assertNotIn(f"id {default_finding['id']}", self.prompts[2])

        self.answer = ClaudeAnswer(summary="Still one problem.")
        self.assertEqual(self.review(), 0)
        self.assertIn(f"id {default_finding['id']}", self.prompts[3])
        self.assertNotIn(f"id {design_finding['id']}", self.prompts[3])
        self.assertEqual(len(self.summaries()) + len(self.summaries(publish.Markers("design"))), 2)

    def test_repository_rules_file_is_used(self):
        rules = Path(self.workspace) / ".gitea" / "claude"
        rules.mkdir(parents=True)
        (rules / "REVIEW.md").write_text("Public functions need docstrings.", encoding="utf-8")
        self.review(extra_prompt="Mind the units.")
        self.assertIn("Public functions need docstrings.", self.prompts[0])
        self.assertIn("Mind the units.", self.prompts[0])
        self.assertNotIn("Review priorities, highest first", self.prompts[0])

    def test_wip_pull_requests_are_skipped_or_failed(self):
        self.bindy.pull["title"] = "WIP: half done"
        self.assertEqual(self.review(), 0)
        self.assertEqual(self.prompts, [])
        self.assertEqual(self.review(wip_policy="fail"), 1)
        self.assertEqual(self.bindy.comments, [])

    def test_fail_on_gates_the_job(self):
        self.assertEqual(self.review(fail_on="high"), 1)
        self.assertEqual(self.review(fail_on="blocker"), 0)

    def test_results_are_discarded_when_the_pull_request_moved_on(self):
        def model(cfg, prompt):
            self.bindy.pull["head"] = "fffffffffff00000"  # someone pushed meanwhile
            return self.answer
        with mock.patch.object(main, "run_model", side_effect=model):
            self.assertEqual(self.review(), 0)
        self.assertEqual(self.bindy.comments, [])
        self.assertEqual(self.bindy.reviews, [])

    def test_inline_findings_are_refused_when_the_head_moves_while_posting(self):
        upsert = publish.upsert_summary

        def upsert_then_push(*args, **kwargs):
            upsert(*args, **kwargs)
            self.bindy.pull["head"] = "fffffffffff00000"
        with mock.patch.object(publish, "upsert_summary", side_effect=upsert_then_push):
            self.assertEqual(self.review(fail_on="high"), 0)  # the newer run reviews and gates
        self.assertEqual(self.bindy.reviews, [])
        self.assertEqual(self.bindy.line_comments(), [])

    def test_superseded_runs_do_not_review(self):
        self.assertEqual(main.dispatch(config(self.workspace, "pull_request", pull_event("0000000older0000")), self.bindy.client()), 0)
        self.assertEqual(self.prompts, [])
        main.dispatch(config(self.workspace, "pull_request", pull_event("abcdef1234567890")), self.bindy.client())
        self.assertEqual(len(self.prompts), 1)

    def mention(self, author: str, body: str, association: str = "COLLABORATOR", user_id: str = "", **overrides) -> int:
        cfg = config(self.workspace, "issue_comment", comment_event(author, body, association, user_id), **overrides)
        return main.dispatch(cfg, self.bindy.client())

    def test_mention_reply_requires_permission(self):
        self.answer = ClaudeAnswer(summary="Because x is read twice.")
        self.assertEqual(self.mention("mallory", "@claude why?", association="NONE"), 0)
        self.assertEqual(self.prompts, [])
        self.assertEqual(self.mention("alice", "@claude why is y 3?"), 0)
        self.assertEqual(len(self.prompts), 1)
        self.assertIn("why is y 3?", self.prompts[0])
        reply = self.bindy.comments[-1]["body"]
        self.assertTrue(reply.startswith(publish.Markers().reply + "\n> @claude why is y 3?"))
        self.assertIn("@alice Because x is read twice.", reply)
        self.assertNotIn(publish.Markers().summary, reply)
        # mention_permission: read lets members without edit access ask too.
        self.assertEqual(self.mention("mallory", "@claude and now?", association="NONE", mention_permission="read"), 0)
        self.assertEqual(len(self.prompts), 2)

    def test_mention_findings_are_posted_inline(self):
        self.answer = ClaudeAnswer(summary="See inline.", findings=[Finding("src/app.py", 2, "old", "medium", "Old value", "x")])
        self.assertEqual(self.mention("alice", "@claude review"), 0)
        self.assertEqual(len(self.bindy.reviews), 1)
        self.assertTrue(self.bindy.reviews[0]["body"].startswith("Claude: 1 inline finding(s) for @alice."))
        self.assertEqual(self.bindy.reviews[0]["comments"][0]["anchor"]["side"], "old")

    def test_mentions_without_trigger_or_from_the_bot_are_ignored(self):
        self.assertEqual(self.mention("alice", "no trigger here"), 0)
        # The bot is recognised by member id, not by its display name.
        self.assertEqual(self.mention("Renamed bot", "@claude loop?", user_id=BOT["id"]), 0)
        self.assertEqual(self.prompts, [])

    def test_design_mentions_exclude_all_summaries_and_namespace_findings(self):
        self.answer = ClaudeAnswer(summary="Legacy automated summary.")
        self.review()
        self.answer = ClaudeAnswer(summary="Design automated summary.")
        self.review(review_id="design", inline_comments=False)
        self.answer = ClaudeAnswer(summary="New design answer.", findings=[
            Finding("src/app.py", 3, "new", "medium", "Wrong layer", "Move it.")])
        self.assertEqual(self.mention("alice", "@design-review explain", review_id="design",
                                      trigger_phrase="@design-review"), 0)
        self.assertNotIn("Legacy automated summary.", self.prompts[-1])
        self.assertNotIn("Design automated summary.", self.prompts[-1])
        finding = self.bindy.reviews[-1]["comments"][0]["body"]
        self.assertIn("<!-- bindy-claude-review:design:finding:", finding)

    def test_four_review_namespaces_only_receive_their_own_previous_findings(self):
        review_ids = ["", "design", "claude-correctness", "claude-design"]
        for index, review_id in enumerate(review_ids):
            self.answer = ClaudeAnswer(summary=f"Summary {index}", findings=[
                Finding("src/app.py", 3, "new", "high", f"Isolated concern {index}", f"Evidence {index}")])
            self.review(review_id=review_id)
            self.assertNotIn("Isolated concern", self.prompts[-1])

        self.answer = ClaudeAnswer(summary="Rechecked")
        for index, review_id in enumerate(review_ids):
            self.review(review_id=review_id)
            for other in range(4):
                if other == index:
                    self.assertIn(f"Isolated concern {other}", self.prompts[-1])
                else:
                    self.assertNotIn(f"Isolated concern {other}", self.prompts[-1])
        self.assertEqual(len([c for c in self.bindy.conversation() if "summary -->" in c["body"]]), 4)
        self.assertEqual(len(self.bindy.reviews), 4)

    def test_mentions_only_receive_own_replies_and_human_discussion(self):
        reviews = [("", "@claude"), ("design", "@design-review"),
                   ("claude-correctness", "@claude-correctness"), ("claude-design", "@design-claude")]
        other_bot = {"id": "usr_other", "name": "other-bot"}
        self.bindy.add_comment(ALICE, "Human context about requirements")
        self.bindy.add_comment({"id": BOT["id"], "name": "Old name"}, "Old unmarked reply")
        self.bindy.add_comment(other_bot, "Legacy other bot answer\n<sub>Claude review · model `opus`</sub>")
        self.bindy.add_comment(other_bot, "Foreign marked answer" + "x" * 1600 + publish.Markers("foreign").reply)
        self.bindy.add_comment(other_bot, "<!-- gitea-claude-review:summary -->\nGitea era summary")
        self.bindy.add_comment(ALICE, "Deleted remark", deleted=True)
        self.bindy.add_comment(ALICE, "Line remark", anchor={"commit": "abc", "path": "src/app.py", "side": "new", "line": 3},
                               resolved=False)
        current = self.bindy.add_comment(ALICE, "Current event duplicate")
        current["id"] = "dsp_event"
        for index, (review_id, trigger) in enumerate(reviews):
            self.answer = ClaudeAnswer(summary=f"Private reply {index}")
            self.mention("alice", trigger + " explain", review_id=review_id, trigger_phrase=trigger)
            self.assertTrue(self.bindy.comments[-1]["body"].startswith(publish.Markers(review_id).reply + "\n"))

        self.answer = ClaudeAnswer(summary="Follow-up answer")
        for index, (review_id, trigger) in enumerate(reviews):
            self.mention("alice", trigger + " elaborate", review_id=review_id, trigger_phrase=trigger)
            prompt = self.prompts[-1]
            self.assertIn("@alice: Human context about requirements", prompt)
            for hidden in ("Old unmarked reply", "Legacy other bot answer", "Foreign marked answer",
                           "Gitea era summary", "Deleted remark", "Line remark", "Current event duplicate"):
                self.assertNotIn(hidden, prompt)
            for other in range(4):
                if other == index:
                    self.assertIn(f"Private reply {other}", prompt)
                else:
                    self.assertNotIn(f"Private reply {other}", prompt)


class MainTest(unittest.TestCase):
    """main(): configuration checks, the pull request id from the event, failures as annotations."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.bindy = FakeBindy()
        self.bound: list[str] = []

    def client(self, server_url, token, pull_id):
        self.bound.append(pull_id)
        return self.bindy.client(pull_id)

    def run_main(self, cfg: main.Config):
        with mock.patch.object(main, "load_config", return_value=cfg), \
                mock.patch.object(main, "Bindy", side_effect=self.client), \
                mock.patch.object(main, "checkout_pull_head"), \
                mock.patch.object(main, "strip_checkout_credentials"), \
                mock.patch.object(main, "run_model", return_value=ClaudeAnswer(summary="ok")), \
                mock.patch.object(main, "annotate") as annotate:
            return main.main(), annotate

    def test_invalid_review_id_or_permission_fails_before_anything_runs(self):
        for override in ({"review_id": "Design Review"}, {"mention_permission": "admin"}):
            code, annotate = self.run_main(config(self.tmp.name, "pull_request", pull_event(), **override))
            self.assertEqual(code, 1)
            self.assertEqual(annotate.call_args.args[0], "error")
        self.assertEqual(self.bindy.calls, [])

    def test_the_client_is_bound_to_the_events_pull_request_id(self):
        code, _ = self.run_main(config(self.tmp.name, "pull_request", pull_event()))
        self.assertEqual(code, 0)
        code, _ = self.run_main(config(self.tmp.name, "issue_comment", comment_event("alice", "@claude hi")))
        self.assertEqual(code, 0)
        self.assertEqual(self.bound, [PULL_ID, PULL_ID])

    def test_events_without_a_pull_request_id_fail(self):
        event = pull_event()
        del event["pull_request"]["node_id"]
        code, annotate = self.run_main(config(self.tmp.name, "pull_request", event))
        self.assertEqual((code, annotate.call_args.args[0]), (1, "error"))
        code, annotate = self.run_main(config(self.tmp.name, "push", {}))
        self.assertEqual(code, 0)
        self.assertEqual(self.bound, [])

    def test_api_errors_always_fail(self):
        for legacy_setting in (False, True):
            broken = config(self.tmp.name, "pull_request", pull_event(node_id="pr_404"), fail_on_error=legacy_setting)
            with self.subTest(fail_on_error=legacy_setting):
                code, annotate = self.run_main(broken)
                self.assertEqual(code, 1)
                kind, message = annotate.call_args.args
                self.assertEqual(kind, "error")
                self.assertIn("HTTP 404: not_found: No such pull request", message)


class AuthenticationFailureTest(unittest.TestCase):
    def test_revoked_oauth_token_fails_reviews_and_mentions_without_publishing(self):
        # Claude can report is_error in a JSON envelope even with exit code 0.
        # Exercise the real parser and event dispatch, not only an injected exception.
        error = "Failed to authenticate. API Error: 401 OAuth access token has been revoked."
        def stream(cmd, prompt, cwd, env, timeout, log, receive):
            receive({"type": "result", "is_error": True, "result": error})
            return 0
        events = {"pull_request": pull_event(), "issue_comment": comment_event("alice", "@claude review")}
        with tempfile.TemporaryDirectory() as workspace:
            for event_name, event in events.items():
                for legacy_setting in (False, True):
                    server = FakeBindy()
                    old_summary = server.add_comment(server.bot, publish.Markers().summary + "Previous review")
                    snapshot = dict(old_summary)
                    cfg = config(workspace, event_name, event, fail_on_error=legacy_setting)
                    with self.subTest(event=event_name, fail_on_error=legacy_setting), \
                            mock.patch.object(main, "load_config", return_value=cfg), \
                            mock.patch.object(main, "Bindy", return_value=server.client()), \
                            mock.patch.object(main, "checkout_pull_head"), \
                            mock.patch.object(main, "strip_checkout_credentials"), \
                            mock.patch.object(main.claude, "run_stream", side_effect=stream), \
                            mock.patch.object(main, "annotate") as annotate:
                        self.assertEqual(main.main(), 1)
                        kind, message = annotate.call_args.args
                        self.assertEqual(kind, "error")
                        self.assertIn(error, message)
                    self.assertEqual(server.comments, [snapshot])
                    self.assertEqual(server.reviews, [])
                    self.assertFalse(any(method in ("POST", "PATCH") for method, _, _ in server.calls))


class CredentialTest(unittest.TestCase):
    def git(self, *args: str) -> str:
        return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout.strip()

    def test_persisted_checkout_header_is_removed(self):
        with tempfile.TemporaryDirectory() as repo:
            subprocess.run(["git", "init", "-q", repo], check=True)
            key = "http.https://bindy.example.com/.extraheader"
            subprocess.run(["git", "-C", repo, "config", "--local", key, "AUTHORIZATION: basic c2VjcmV0"], check=True)
            main.strip_checkout_credentials(repo)
            out = subprocess.run(["git", "-C", repo, "config", "--local", "--get-regexp", "extraheader"],
                                 capture_output=True, text=True)
            self.assertEqual(out.stdout.strip(), "")

    def test_missing_head_is_fetched_from_the_source_branch_with_a_one_shot_header(self):
        with tempfile.TemporaryDirectory() as tmp:
            origin, workspace = str(Path(tmp) / "origin"), str(Path(tmp) / "work")
            self.git("init", "-q", "-b", "main", origin)
            ident = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
            self.git("-C", origin, *ident, "commit", "-q", "--allow-empty", "-m", "base")
            self.git("-C", origin, "checkout", "-q", "-b", "feature")
            self.git("-C", origin, *ident, "commit", "-q", "--allow-empty", "-m", "head")
            head = self.git("-C", origin, "rev-parse", "HEAD")
            # --no-local: a plain local clone would share every object, the feature head included.
            self.git("clone", "-q", "--no-local", "--single-branch", "--branch", "main", origin, workspace)
            pr = {"number": 7, "head": {"sha": head, "ref": "feature"}}

            with mock.patch.object(main.subprocess, "run", wraps=subprocess.run) as run:
                main.checkout_pull_head(workspace, pr, "secret-token")
            self.assertEqual(self.git("-C", workspace, "rev-parse", "HEAD"), head)
            fetch = next(c for c in run.call_args_list if c.args[0][:2] == ["git", "fetch"])
            self.assertEqual(fetch.args[0][-1], "+refs/heads/feature:refs/remotes/origin/pr-7")
            # base64("x-access-token:secret-token")
            self.assertEqual(fetch.kwargs["env"]["GIT_CONFIG_VALUE_0"],
                             "Authorization: Basic eC1hY2Nlc3MtdG9rZW46c2VjcmV0LXRva2Vu")
            self.assertNotIn("secret", Path(workspace, ".git", "config").read_text(encoding="utf-8"))

            # Already present (the trial merge's second parent, say): no fetch at all.
            self.git("-C", workspace, "checkout", "-q", "main")
            with mock.patch.object(main.subprocess, "run", wraps=subprocess.run) as run:
                main.checkout_pull_head(workspace, pr, "secret-token")
            self.assertEqual(self.git("-C", workspace, "rev-parse", "HEAD"), head)
            self.assertFalse(any(c.args[0][:2] == ["git", "fetch"] for c in run.call_args_list))


if __name__ == "__main__":
    unittest.main()
