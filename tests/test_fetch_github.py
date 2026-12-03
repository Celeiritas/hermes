"""hermes fetch github: watch main, send Zeus deploy requests, never code (docs/design.md §4, docs/fetch-github.md,
issue #10). Each test builds its own HOME and talks to the fake git and the fake Janus in tests/fixtures/ and to a fake
GitHub API on 127.0.0.1; nothing on this machine is read or written and nothing leaves it."""
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from hermes import config, door, log
from hermes.fetch import github

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"
A1, A2, A3, A4 = "a1" * 20, "a2" * 20, "a3" * 20, "a4" * 20   # main of you/argus-ui, one after the other
H1, H2 = "b1" * 20, "b2" * 20                          # main of you/hermes
R1, R2 = "c1" * 20, "c2" * 20                          # main of you/realm (private)
ISO = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:\d\d$")
CHANGELOG = ("@@ -1,4 +1,9 @@\n # Changelog\n \n+## 4.72.1 – 2026-12-02\n+- **Say why a plugin folder is left out.** The "
             "log names it.\n+  - a sub-bullet\n+- Tests: the skip reason.\n+\n ## 4.72.0 – 2026-12-01\n")
MERGE = "Merge pull request #90 from you/fix/plugin-skip-reason\n\nSay why a plugin folder is left out (4.72.1)"


class FakeGitHub:
    """A stand-in for api.github.com: canned answers by path; every call is recorded with its headers."""
    def __init__(self):
        self.answers, self.calls = {}, []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                fake.calls.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}})
                status, body, headers = fake.answers.get(self.path, (404, {"message": "Not Found"}, {}))
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def paths(self):
        return [c["path"] for c in self.calls]


class FetchGithubTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        self.stage = self.home / ".local/share/hermes/stage"
        self.requests = self.home / ".local/share/zeus/requests"
        self.state = self.home / ".local/state/hermes/github.json"
        for d in (self.stage, self.requests, self.home / ".config/hermes", self.home / ".config/zeus"):
            d.mkdir(parents=True)
        self.routes = self.home / ".config/hermes/routes.json"
        self.job = {"job": "hermes-github", "route": "deploy-request", "repos": ["you/argus-ui", "you/hermes"]}
        self.write_routes()
        self.zeus = self.home / ".config/zeus/repos.json"
        self.remotes = Path(self.tmp.name) / "remotes.json"       # outside HOME, like GitHub
        self.gitlog = Path(self.tmp.name) / "git.log"
        self.heads = {}
        self.main("you/argus-ui", A1)
        self.main("you/hermes", H1)
        self.api = FakeGitHub()
        self.addCleanup(self.api.close)
        env = {"HOME": str(self.home), "HERMES_CONFIG": str(self.routes), "JANUS_CONFIG": str(self.home / "no-janus"),
               "LEAFY_REALM": str(self.home / "no-realm"), "HERMES_JANUS": str(FIXTURES / "janus"),
               "HERMES_GIT": str(FIXTURES / "git"), "HERMES_FAKE_REMOTES": str(self.remotes),
               "HERMES_FAKE_GIT_LOG": str(self.gitlog), "HERMES_GITHUB_API": self.api.url, "ZEUS_CONFIG": str(self.zeus),
               "USER": "owner", "no_proxy": "127.0.0.1", "NO_PROXY": "127.0.0.1"}
        patch = mock.patch.dict(os.environ, env)
        patch.start()
        self.addCleanup(patch.stop)
        for var in ("HERMES_FAKE_JANUS", "HERMES_JANUS_TIMEOUT", "http_proxy", "HTTP_PROXY", "GIT_SSH_COMMAND"):
            os.environ.pop(var, None)

    # --- helpers ---
    def write_routes(self, enabled=True):
        route = {"to": "~/.local/share/zeus/requests/", "stage": "home"}
        if not enabled:
            route["enabled"] = False
        self.routes.write_text(json.dumps({"version": 1, "stages": {"home": "~/.local/share/hermes/stage"},
                                           "routes": {"deploy-request": route}, "fetch": {"github": self.job}}))

    def main(self, repo, answer, ssh=False):
        url = ("git@github.com:%s.git" if ssh else "https://github.com/%s.git") % repo
        self.heads[url] = answer
        self.remotes.write_text(json.dumps(self.heads))

    def compare(self, repo, base, head, status="ahead", message=MERGE, changelog=CHANGELOG, version="4.72.1"):
        files = [{"filename": "hermes/door.py", "patch": "@@ -1 +1 @@\n-old\n+new"}]
        if changelog is not None:
            files.append({"filename": "CHANGELOG.md", "patch": changelog})
        if version is not None:
            files.append({"filename": "VERSION", "patch": "@@ -1 +1 @@\n-4.72.0\n+%s" % version})
        commits = [] if status == "behind" else [{"sha": "f" * 40, "commit": {"message": "an earlier commit"}},
                                                  {"sha": head, "commit": {"message": message}}]
        self.api.answers["/repos/%s/compare/%s...%s" % (repo, base, head)] = (200, {"status": status, "commits": commits, "files": files}, {})

    def check_runs(self, repo, sha, *runs):
        self.api.answers["/repos/%s/commits/%s/check-runs?per_page=100" % (repo, sha)] = (
            200, {"total_count": len(runs), "check_runs": [{"status": s, "conclusion": c} for s, c in runs]}, {})

    def fetch(self, **env):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env), contextlib.redirect_stderr(err):
            code = github.run(out=out)
        return code, out.getvalue(), err.getvalue()

    def git_calls(self):
        return [json.loads(l) for l in self.gitlog.read_text().splitlines()] if self.gitlog.exists() else []

    def delivered(self):
        return {p.name: json.loads(p.read_text()) for p in sorted(self.requests.iterdir())}

    def everything(self):
        return sorted((str(p.relative_to(self.home)), p.stat().st_mtime_ns, p.stat().st_size)
                      for p in self.home.rglob("*") if p.is_file())

    def first_look(self):
        code, out, err = self.fetch()
        self.assertEqual((code, err), (0, ""), err)
        return out

    # --- the first look, a quiet run ---
    def test_first_look_records_every_commit_and_sends_nothing(self):
        out = self.first_look()
        self.assertIn("you/argus-ui: first look, main is a1a1a1a; recorded (a first look sends nothing)", out)
        self.assertIn("you/hermes: first look, main is b1b1b1b", out)
        self.assertIn("2 repositories looked at, nothing new on main", out)
        self.assertEqual(self.delivered(), {})
        self.assertEqual(self.api.calls, [])                               # no API call on a first look
        st = json.loads(self.state.read_text())
        self.assertEqual({r: s["sha"] for r, s in st["repos"].items()}, {"you/argus-ui": A1, "you/hermes": H1})
        self.assertTrue(ISO.match(st["repos"]["you/argus-ui"]["since"]))
        self.assertEqual(st["kept"], {})
        self.assertFalse((self.home / ".local/share/hermes/log").exists())

    def test_a_quiet_run_asks_only_ls_remote_and_writes_nothing(self):
        self.first_look()
        before = self.everything()
        calls_before = len(self.git_calls())
        code, out, err = self.fetch()
        self.assertEqual((code, err), (0, ""), err)
        self.assertEqual(out.strip(), "hermes fetch github: 2 repositories looked at, nothing new on main")
        self.assertEqual(self.everything(), before)                        # not even the state file is rewritten
        self.assertEqual(self.api.calls, [])                               # the API is asked only when main moved
        calls = self.git_calls()[calls_before:]
        self.assertEqual([c["args"][-2] for c in calls], ["https://github.com/you/argus-ui.git", "https://github.com/you/hermes.git"])

    def test_git_only_ever_lists_main(self):
        self.first_look()
        self.main("you/argus-ui", A2)
        self.compare("you/argus-ui", A1, A2)
        self.fetch()
        calls = self.git_calls()
        self.assertEqual(len(calls), 4)
        for c in calls:                                                    # never clone, fetch, pull or checkout
            self.assertEqual(c["args"][:2], ["-c", "credential.helper="])  # no stored login is ever offered
            self.assertEqual(c["args"][2:], ["ls-remote", c["args"][3], "refs/heads/main"])
            self.assertRegex(c["args"][3], r"^https://github\.com/you/[a-z-]+\.git$")
            self.assertEqual((c["prompt"], c["ssh"], c["cwd"]), ("0", None, os.path.abspath("/")))
        self.assertFalse(list(self.home.rglob("*.git")))                   # nothing of the repository is stored

    # --- a new commit ---
    def test_a_new_commit_becomes_one_deploy_request_through_the_door(self):
        self.first_look()
        self.main("you/argus-ui", A2)
        self.compare("you/argus-ui", A1, A2)
        self.check_runs("you/argus-ui", A2, ("completed", "success"), ("completed", "skipped"))
        code, out, err = self.fetch()
        self.assertEqual((code, err), (0, ""), err)
        self.assertIn("you/argus-ui: new on main: a2a2a2a 4.72.1 (Say why a plugin folder is left out (4.72.1) (#90))", out)
        self.assertIn("argus-ui-a2a2a2a.json: delivered", out)
        self.assertIn("2 repositories looked at, 1 new on main, 2 GitHub API calls", out)
        got = self.delivered()
        self.assertEqual(list(got), ["argus-ui-a2a2a2a.json"])
        msg = got["argus-ui-a2a2a2a.json"]
        self.assertTrue(ISO.match(msg.pop("seen")))
        self.assertEqual(msg, {"type": "deploy-request", "repo": "you/argus-ui", "sha": A2, "previous": A1,
                               "subject": "Say why a plugin folder is left out (4.72.1) (#90)", "version": "4.72.1",
                               "checks": "success",
                               "changelog": ["- **Say why a plugin folder is left out.** The log names it.", "- Tests: the skip reason."]})
        # VERSION came with the compare, so two calls: the compare and the check runs; anonymous, with a User-Agent
        self.assertEqual(self.api.paths(), ["/repos/you/argus-ui/compare/%s...%s" % (A1, A2),
                                            "/repos/you/argus-ui/commits/%s/check-runs?per_page=100" % A2])
        for c in self.api.calls:
            self.assertNotIn("authorization", c["headers"])
            self.assertTrue(c["headers"]["user-agent"].startswith("hermes/"))
        aid = [p.name for p in (self.stage / "delivered").iterdir()][0]
        meta = json.loads((self.stage / "delivered" / aid / "meta.json").read_text())
        self.assertEqual((meta["route"], meta["direction"], meta["name"], meta["sender"], meta["message"]),
                         ("deploy-request", "in", "argus-ui-a2a2a2a.json",
                          {"via": "fetch", "fetch": "github", "key": None, "node": None, "user": None}, {"type": "deploy-request"}))
        self.assertTrue((self.stage / "delivered" / aid / "verdict.json").exists())     # Janus passed it
        e = log.entries()[-1]
        self.assertEqual((e["route"], e["from"], e["outcome"], e["name"], e["to"]),
                         ("deploy-request", "github", "delivered", "argus-ui-a2a2a2a.json",
                          "~/.local/share/zeus/requests/argus-ui-a2a2a2a.json"))
        self.assertEqual(json.loads(self.state.read_text())["repos"]["you/argus-ui"]["sha"], A2)
        code, out, _ = self.fetch()                                        # the next run: nothing new, nothing sent
        self.assertEqual((code, len(self.delivered()), len(self.api.calls)), (0, 1, 2))
        self.assertIn("nothing new on main", out)

    def test_version_read_when_it_did_not_change_and_checks_in_words(self):
        self.first_look()
        self.main("you/argus-ui", A2)
        self.compare("you/argus-ui", A1, A2, version=None, message="Fix a typo\n\nbody")
        self.api.answers["/repos/you/argus-ui/contents/VERSION?ref=" + A2] = (200, b"4.72.0\n", {})
        self.check_runs("you/argus-ui", A2, ("completed", "success"), ("in_progress", None))
        code, out, err = self.fetch()
        self.assertEqual((code, err), (0, ""), err)
        msg = self.delivered()["argus-ui-a2a2a2a.json"]
        self.assertEqual((msg["subject"], msg["version"], msg["checks"]), ("Fix a typo", "4.72.0", "pending"))
        self.assertEqual(self.api.calls[1]["headers"]["accept"], "application/vnd.github.raw+json")
        self.assertEqual(len(self.api.calls), 3)
        self.assertEqual(github.checks({"check_runs": []}), "none")
        self.assertEqual(github.checks({"check_runs": [{"status": "completed", "conclusion": "failure"},
                                                       {"status": "queued", "conclusion": None}]}), "failure")
        self.assertEqual(github.checks({"check_runs": [{"status": "completed", "conclusion": "neutral"}]}), "success")

    def test_one_request_per_move_of_main_whatever_happened_between(self):
        self.first_look()
        self.main("you/argus-ui", A3)                                      # two merges within the hour: one request
        self.compare("you/argus-ui", A1, A3)
        self.main("you/hermes", H2)
        self.compare("you/hermes", H1, H2, message="Watch main (0.4.3)", version="0.4.3")
        code, out, err = self.fetch()
        self.assertEqual((code, err), (0, ""), err)
        self.assertEqual(sorted(self.delivered()), ["argus-ui-a3a3a3a.json", "hermes-b2b2b2b.json"])
        self.assertEqual(self.delivered()["argus-ui-a3a3a3a.json"]["previous"], A1)
        self.assertIn("2 new on main, 4 GitHub API calls", out)

    def test_the_message_stays_under_janus_4_kb(self):
        self.first_look()
        self.main("you/argus-ui", A2)
        long = "".join("+- line %02d %s\n" % (i, "é" * 400) for i in range(30))     # two bytes a letter
        self.compare("you/argus-ui", A1, A2, changelog="@@ -1 +1,30 @@\n" + long, message="m" * 500)
        code, out, err = self.fetch()
        self.assertEqual((code, err), (0, ""), err)
        path = self.requests / "argus-ui-a2a2a2a.json"
        self.assertLessEqual(path.stat().st_size, github.MESSAGE_MAX)
        msg = json.loads(path.read_text())
        self.assertTrue(0 < len(msg["changelog"]) < github.CHANGELOG_LINES)
        self.assertTrue(all(len(l) <= github.LINE_MAX and l.endswith("…") for l in msg["changelog"]))
        self.assertEqual(len(msg["subject"]), github.SUBJECT_MAX)
        self.assertEqual(github.clip("a\x1b[31mb\nc", 50), "a [31mb c")             # no escape reaches a terminal

    # --- main moving the wrong way ---
    def test_main_moving_backwards_is_a_warning_not_a_request(self):
        self.first_look()
        self.main("you/argus-ui", A3)
        self.compare("you/argus-ui", A1, A3, status="behind")
        code, out, err = self.fetch()
        self.assertEqual(code, 0)
        self.assertIn("warning: you/argus-ui: main moved back from a1a1a1a to a3a3a3a (a force-push?); no deploy request", err)
        self.assertEqual(self.delivered(), {})
        self.assertEqual(len(self.api.calls), 1)                           # no more calls once it is known
        self.assertEqual(json.loads(self.state.read_text())["repos"]["you/argus-ui"]["sha"], A3)
        code, out, err = self.fetch()                                      # said once, not every hour
        self.assertEqual((code, err), (0, ""))

    def test_a_rewritten_main_is_sent_with_a_warning(self):
        self.first_look()
        self.main("you/argus-ui", A2)
        self.compare("you/argus-ui", A1, A2, status="diverged")
        code, out, err = self.fetch()
        self.assertEqual(code, 0, err)
        self.assertIn("main was rewritten", err)
        self.assertEqual(list(self.delivered()), ["argus-ui-a2a2a2a.json"])

    # --- GitHub saying no, or not answering ---
    def test_when_github_cannot_say_how_main_moved_nothing_is_sent_and_the_next_run_asks_again(self):
        self.first_look()
        self.main("you/argus-ui", A2)
        self.main("you/hermes", H2)
        limit = (403, {"message": "API rate limit exceeded"}, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1767225600"})
        self.api.answers["/repos/you/argus-ui/compare/%s...%s" % (A1, A2)] = limit
        code, out, err = self.fetch()
        self.assertEqual(code, 1)
        self.assertIn("you/argus-ui: main moved, but GitHub could not compare a1a1a1a...a2a2a2a (GitHub's anonymous limit "
                      "is used up until", err)
        self.assertIn("nothing is sent, the next run asks again", err)
        self.assertIn("you/hermes: main moved, but GitHub could not compare", err)
        self.assertEqual(len(self.api.calls), 1)                           # nothing more asked this run
        self.assertEqual(self.delivered(), {})
        st = json.loads(self.state.read_text())
        self.assertEqual((st["repos"]["you/argus-ui"]["sha"], st["repos"]["you/hermes"]["sha"]), (A1, H1))   # unchanged
        self.compare("you/argus-ui", A1, A2)                               # the next hour GitHub answers
        self.compare("you/hermes", H1, H2)
        code, out, err = self.fetch()
        self.assertEqual((code, err), (0, ""), err)
        self.assertEqual(sorted(self.delivered()), ["argus-ui-a2a2a2a.json", "hermes-b2b2b2b.json"])
        self.assertEqual(self.delivered()["argus-ui-a2a2a2a.json"]["version"], "4.72.1")

    def test_a_backwards_move_while_github_fails_is_never_a_request(self):
        self.first_look()
        self.main("you/argus-ui", A2)
        self.compare("you/argus-ui", A1, A2)
        self.fetch()
        self.main("you/argus-ui", A1)                                      # force-pushed back while GitHub fails
        for answer in [(503, {"message": "busy"}, {}), (403, {"message": "secondary"}, {"Retry-After": "60", "X-RateLimit-Remaining": "40"})]:
            with self.subTest(answer[0]):
                self.api.answers["/repos/you/argus-ui/compare/%s...%s" % (A2, A1)] = answer
                code, out, err = self.fetch()
                self.assertEqual(code, 1)
                self.assertIn("nothing is sent, the next run asks again", err)
                self.assertEqual(list(self.delivered()), ["argus-ui-a2a2a2a.json"])
        code, out, err = self.fetch(HERMES_GITHUB_API="http://127.0.0.1:9")   # nobody listens: no network
        self.assertEqual(code, 1)
        self.assertIn("GitHub could not be asked", err)
        self.compare("you/argus-ui", A2, A1, status="behind")             # GitHub answers again: a warning, no request
        code, out, err = self.fetch()
        self.assertEqual(code, 0)
        self.assertIn("main moved back from a2a2a2a to a1a1a1a", err)
        self.assertEqual(list(self.delivered()), ["argus-ui-a2a2a2a.json"])

    def test_a_compare_github_no_longer_has_is_sent_as_rewritten(self):
        self.first_look()
        self.main("you/argus-ui", A2)                                      # no compare answer: GitHub says 404
        self.api.answers["/repos/you/argus-ui/commits/%s" % A2] = (200, A2.encode(), {})   # but it knows the new commit
        code, out, err = self.fetch()
        self.assertEqual(code, 0, err)
        self.assertIn("main was rewritten", err)
        self.assertEqual(self.delivered()["argus-ui-a2a2a2a.json"]["previous"], A1)
        self.assertEqual(self.api.calls[1]["headers"]["accept"], "application/vnd.github.sha")   # the sha alone

    def test_a_commit_the_api_does_not_know_yet_is_asked_again_not_called_rewritten(self):
        self.first_look()
        self.main("you/argus-ui", A2)                  # ls-remote sees the push; the API answers 404 for both calls
        code, out, err = self.fetch()
        self.assertEqual(code, 1)
        self.assertIn("you/argus-ui: main moved, but GitHub does not know a2a2a2a yet; nothing is sent, the next run asks again", err)
        self.assertNotIn("rewritten", err)
        self.assertEqual(self.api.paths(), ["/repos/you/argus-ui/compare/%s...%s" % (A1, A2), "/repos/you/argus-ui/commits/%s" % A2])
        self.assertEqual((self.delivered(), json.loads(self.state.read_text())["repos"]["you/argus-ui"]["sha"]), ({}, A1))
        self.compare("you/argus-ui", A1, A2)                               # the API caught up
        code, out, err = self.fetch()
        self.assertEqual((code, err), (0, ""), err)
        self.assertEqual(self.delivered()["argus-ui-a2a2a2a.json"]["version"], "4.72.1")

    def test_main_older_than_what_zeus_deployed_is_a_warning_not_a_request(self):
        self.first_look()
        self.zeus_deployed("you/argus-ui", A3)         # Zeus deployed A3 (Re-check) before Hermes looked again
        self.main("you/argus-ui", A2)                  # then main was force-pushed back to A2, between A1 and A3
        self.compare("you/argus-ui", A1, A2)
        self.compare("you/argus-ui", A3, A2, status="behind")
        code, out, err = self.fetch()
        self.assertEqual(code, 0, err)
        self.assertIn("warning: you/argus-ui: main is a2a2a2a, older than a3a3a3a that Zeus deployed (a force-push?); "
                      "no deploy request", err)
        self.assertEqual(self.delivered(), {})
        self.assertEqual(len(self.api.calls), 2)
        self.assertEqual(json.loads(self.state.read_text())["repos"]["you/argus-ui"]["sha"], A2)   # said once

    # --- previous is what Zeus deployed (H1) ---
    def zeus_deployed(self, repo, sha):
        p = self.home / ".local/share/zeus/state" / (repo.replace("/", "--") + ".json")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"repo": repo, "deployed": {"sha": sha, "version": "4.72.0", "at": "x", "id": "y"},
                                 "previous": None, "history": []}))

    def test_previous_is_what_zeus_deployed_so_every_unapproved_commit_counts(self):
        self.zeus_deployed("you/argus-ui", A1)
        self.first_look()
        self.main("you/argus-ui", A2)                                      # C1, not approved yet
        self.compare("you/argus-ui", A1, A2)
        self.fetch()
        self.main("you/argus-ui", A3)                                      # C2 while Zeus still runs A1
        self.compare("you/argus-ui", A2, A3, changelog="@@ -1 +1,2 @@\n+- only the newest\n")
        self.compare("you/argus-ui", A1, A3, changelog="@@ -1 +1,3 @@\n+- the newest\n+- and the one before\n")
        calls = len(self.api.calls)
        code, out, err = self.fetch()
        self.assertEqual((code, err), (0, ""), err)
        msg = self.delivered()["argus-ui-a3a3a3a.json"]
        self.assertEqual((msg["previous"], msg["changelog"]), (A1, ["- the newest", "- and the one before"]))
        self.assertEqual(self.api.paths()[calls:calls + 2], ["/repos/you/argus-ui/compare/%s...%s" % (A2, A3),   # which way
                                                             "/repos/you/argus-ui/compare/%s...%s" % (A1, A3)])  # what changed
        self.assertEqual(json.loads(self.state.read_text())["repos"]["you/argus-ui"]["sha"], A3)
        self.zeus_deployed("you/argus-ui", "broken")                       # a record Hermes can't use: last seen
        self.main("you/argus-ui", A4)
        self.compare("you/argus-ui", A3, A4)
        self.fetch()
        self.assertEqual(self.delivered()["argus-ui-a4a4a4a.json"]["previous"], A3)

    def test_nothing_is_sent_for_what_zeus_deployed_already(self):
        self.first_look()
        self.main("you/argus-ui", A2)
        self.zeus_deployed("you/argus-ui", A2)                             # zeus request, approved before Hermes looked
        code, out, err = self.fetch()
        self.assertEqual((code, err), (0, ""), err)
        self.assertIn("you/argus-ui: main is a2a2a2a, which Zeus has deployed already; no request", out)
        self.assertEqual((self.delivered(), self.api.calls), ({}, []))

    # --- one repository's trouble (M3) ---
    def test_odd_values_from_github_never_stop_the_run(self):
        self.first_look()
        self.main("you/argus-ui", A2)
        self.main("you/hermes", H2)
        self.compare("you/argus-ui", A1, A2, message="Fix \ud800 the\u202eend")    # a lone surrogate, a bidi override
        self.compare("you/hermes", H1, H2)
        self.api.answers["/repos/you/hermes/compare/%s...%s" % (H1, H2)][1]["commits"][-1]["commit"] = "not an object"
        code, out, err = self.fetch()
        self.assertEqual((code, err), (0, ""), err)
        got = self.delivered()
        self.assertEqual(got["argus-ui-a2a2a2a.json"]["subject"], "Fix ? the end")
        self.assertNotIn("subject", got["hermes-b2b2b2b.json"])
        for bad in ("\u0085", "\u200b", "\u2028", "\u202e", "\u2066", "\ufeff", "\x1b"):
            self.assertEqual(github.clip("a%sb" % bad, 10), "a b")

    def test_one_repository_failing_leaves_its_state_and_the_others_go(self):
        self.first_look()
        self.main("you/argus-ui", A2)
        self.main("you/hermes", H2)
        self.compare("you/hermes", H1, H2)
        real = github.details

        def details(api, w, *args):
            if w.repo == "you/argus-ui":
                raise KeyError("something odd")
            return real(api, w, *args)
        with mock.patch.object(github, "details", side_effect=details):
            code, out, err = self.fetch()
        self.assertEqual(code, 1)
        self.assertIn("you/argus-ui: unexpected error (see ~/.local/share/hermes/log/fetch-errors.log); its state is kept", err)
        self.assertEqual(list(self.delivered()), ["hermes-b2b2b2b.json"])
        self.assertEqual(json.loads(self.state.read_text())["repos"]["you/argus-ui"]["sha"], A1)
        self.assertIn("KeyError", (self.home / ".local/share/hermes/log/fetch-errors.log").read_text())

    # --- held requests (Janus did not answer) get the kept requests' check ---
    def hold(self, *moves):
        """main moves (repo, old, new) while Janus is away: each request is held."""
        self.first_look()
        for repo, old, new in moves:
            self.main(repo, new)
            self.compare(repo, old, new)
        code, out, err = self.fetch(HERMES_JANUS=str(self.home / "no-janus"))
        self.assertEqual(code, 1)
        held = {i["name"]: i for i in self.held()}
        self.assertEqual(sorted(held), sorted("%s-%s.json" % (r.split("/")[1], n[:7]) for r, o, n in moves))
        return held

    def held(self):
        return log.items(door.load(os.environ), "held")

    def set_aside(self):
        return sorted(p.name for p in (self.home / ".local/share/hermes").glob(".set-aside-*/*"))

    def test_a_held_request_goes_through_the_door_again_while_it_is_main_s_tip(self):
        held = self.hold(("you/argus-ui", A1, A2))
        seen = json.loads((Path(held["argus-ui-a2a2a2a.json"]["path"]) / "data").read_text())["seen"]
        self.main("you/argus-ui", "offline")                               # not looked at: it stays held
        code, out, err = self.fetch()
        self.assertEqual((code, self.delivered()), (1, {}))
        self.assertEqual(list({i["name"] for i in self.held()}), ["argus-ui-a2a2a2a.json"])
        self.main("you/argus-ui", A2)
        code, out, err = self.fetch()                                      # Janus is back, main still A2: it goes
        self.assertEqual((code, err), (0, ""), err)
        self.assertIn("argus-ui-a2a2a2a.json: delivered", out)
        self.assertEqual(self.delivered()["argus-ui-a2a2a2a.json"]["seen"], seen)   # the same arrival, as it was
        self.assertEqual((self.held(), self.set_aside()), ([], []))

    def test_a_held_request_is_set_aside_when_a_newer_one_goes(self):
        held = self.hold(("you/argus-ui", A1, A2))
        self.main("you/argus-ui", A3)                                      # main moved on while it was held
        self.compare("you/argus-ui", A2, A3)
        code, out, err = self.fetch()
        self.assertEqual((code, err), (0, ""), err)
        self.assertIn("you/argus-ui: the held request for a2a2a2a is set aside: another request of you/argus-ui goes this run", out)
        self.assertEqual(list(self.delivered()), ["argus-ui-a3a3a3a.json"])   # never the older one beside it
        self.assertEqual(self.set_aside(), [held["argus-ui-a2a2a2a.json"]["id"]])
        lines = [e for f in log.files() for e in map(json.loads, f.read_text(encoding="utf-8").splitlines())]
        self.assertIn(("argus-ui-a2a2a2a.json", "discarded", "github"), [(e["name"], e["outcome"], e["from"]) for e in lines])

    def test_a_held_request_no_longer_at_the_tip_or_deployed_is_set_aside(self):
        self.hold(("you/argus-ui", A1, A2), ("you/hermes", H1, H2))
        self.main("you/argus-ui", A1)                                      # force-pushed back
        self.compare("you/argus-ui", A2, A1, status="behind")
        self.zeus_deployed("you/hermes", H2)                               # Zeus took the other one by Re-check
        code, out, err = self.fetch()
        self.assertEqual(code, 0, err)
        self.assertIn("you/argus-ui: the held request for a2a2a2a is set aside: it is no longer main's tip", out)
        self.assertIn("you/hermes: the held request for b2b2b2b is set aside: Zeus deployed it", out)
        self.assertEqual((self.delivered(), self.held()), ({}, []))
        self.assertEqual(len(self.set_aside()), 2)

    def test_a_held_request_goes_as_a_fresh_copy_when_old_or_zeus_moved(self):
        held = self.hold(("you/argus-ui", A1, A2), ("you/hermes", H1, H2))
        self.zeus_deployed("you/argus-ui", "f" * 40)                       # Zeus deployed something else meanwhile
        with mock.patch.object(github, "REFRESH", 10 ** 9):
            code, out, err = self.fetch()
        self.assertEqual((code, err), (0, ""), err)
        self.assertIn("you/argus-ui: the held request for a2a2a2a goes again as a fresh copy", out)
        got = self.delivered()
        self.assertEqual(got["argus-ui-a2a2a2a.json"]["previous"], "f" * 40)
        self.assertEqual(got["hermes-b2b2b2b.json"]["previous"], H1)       # recent and unchanged: as it was
        self.assertEqual(self.set_aside(), [held["argus-ui-a2a2a2a.json"]["id"]])
        held = self.hold(("you/argus-ui", A2, A3))                         # and one held for over a day
        with mock.patch.object(github, "REFRESH", -1):
            code, out, err = self.fetch()
        self.assertEqual((code, err), (0, ""), err)
        self.assertIn("you/argus-ui: the held request for a3a3a3a goes again as a fresh copy", out)
        self.assertIn("argus-ui-a3a3a3a.json", self.delivered())
        self.assertIn(held["argus-ui-a3a3a3a.json"]["id"], self.set_aside())
        self.assertTrue(github.stale("2026-01-01T00:00:00+00:00") and github.stale(None) and not github.stale(log.now()))

    def test_github_unreachable_is_a_failure_and_the_others_still_go(self):
        self.first_look()
        self.main("you/argus-ui", "offline")
        self.main("you/hermes", H2)
        self.compare("you/hermes", H1, H2)
        code, out, err = self.fetch()
        self.assertEqual(code, 1)
        self.assertIn("you/argus-ui: git ls-remote failed (exit 128): fatal: unable to access", err)
        self.assertIn("hermes-b2b2b2b.json: delivered", out)
        self.assertIn("1 of 2 could not be looked at", out)
        self.assertEqual(json.loads(self.state.read_text())["repos"]["you/argus-ui"]["sha"], A1)   # kept for the next try
        self.main("you/argus-ui", "nomain")
        code, _, err = self.fetch()
        self.assertEqual(code, 1)
        self.assertIn("you/argus-ui: it has no main branch", err)
        code, _, err = self.fetch(HERMES_GIT=str(self.home / "no-git"))
        self.assertEqual(code, 1)
        self.assertIn("git is not installed", err)

    def test_a_listed_repository_that_wants_a_login_is_skipped(self):
        self.job["repos"].append("you/secret")
        self.write_routes()
        code, out, err = self.fetch()
        self.assertEqual((code, err), (0, ""), err)
        self.assertIn('you/secret: skipped: GitHub wants a login for it, so it is private (or not there); give Hermes '
                      'a read-only key for it under fetch.github "keys" to watch it', out)

    # --- Zeus's allowlist, private repositories ---
    def zeus_allowlist(self):
        del self.job["repos"]
        self.write_routes()
        self.zeus.write_text(json.dumps({"version": 1, "repos": {
            "you/argus-ui": {"url": "https://github.com/you/argus-ui.git", "path": "~/src/argus-ui"},
            "you/realm": {"url": "git@github-realm-zeus:you/realm.git", "key": "~/.config/zeus/keys/realm",
                          "private": True, "path": "~/src/realm"},
            "you/game": {"kind": "staged-pack", "staging": "~/staging/game", "install": "~/games/game"}}}))

    def test_without_repos_hermes_watches_zeus_allowlist(self):
        self.zeus_allowlist()
        code, out, err = self.fetch()
        self.assertEqual((code, err), (0, ""), err)
        self.assertIn("you/argus-ui: first look", out)
        self.assertIn("you/realm: skipped: private, and fetch.github \"keys\" holds no read-only key of Hermes's for it", out)
        self.assertIn("you/game: skipped: a staged-pack repository: Zeus takes its deploys only from a pack staged on the server", out)
        self.assertEqual([c["args"][3] for c in self.git_calls()], ["https://github.com/you/argus-ui.git"])
        self.zeus.unlink()
        code, out, err = self.fetch()
        self.assertEqual(code, 1)
        self.assertIn("Zeus's allowlist ~/.config/zeus/repos.json cannot be read", err)

    def test_a_private_repository_with_hermes_own_key(self):
        self.zeus_allowlist()
        self.job["keys"] = {"you/realm": "~/.config/hermes/keys/realm"}
        self.write_routes()
        code, out, err = self.fetch()
        self.assertIn("you/realm: skipped: its key ~/.config/hermes/keys/realm is missing", out)
        key = self.home / ".config/hermes/keys/realm"
        key.parent.mkdir(parents=True)
        key.write_text("a private key stands here\n")
        self.main("you/realm", R1, ssh=True)
        code, out, err = self.fetch()
        self.assertEqual((code, err), (0, ""), err)
        self.assertIn("you/realm: first look, main is c1c1c1c", out)
        call = self.git_calls()[-1]
        self.assertEqual(call["args"][3], "git@github.com:you/realm.git")  # github.com itself, never Zeus's ssh alias
        self.assertEqual(call["ssh"], "ssh -i %s -o IdentitiesOnly=yes -o BatchMode=yes" % key)
        self.main("you/realm", R2, ssh=True)
        code, out, err = self.fetch()
        self.assertEqual((code, err), (0, ""), err)
        self.assertEqual(self.api.calls, [])                               # the anonymous API can't see a private repo
        msg = self.delivered()["realm-c2c2c2c.json"]
        self.assertEqual(sorted(msg), ["changelog", "previous", "repo", "seen", "sha", "type"])
        self.assertEqual((msg["repo"], msg["sha"], msg["previous"]), ("you/realm", R2, R1))
        self.main("you/realm", "denied", ssh=True)                         # a key GitHub refuses is a failure, not a skip
        code, out, err = self.fetch()
        self.assertEqual(code, 1)
        self.assertIn("you/realm: git ls-remote failed (exit 128): fatal: Could not read from remote repository.", err)

    # --- the route closed, Janus saying no ---
    def test_a_closed_route_keeps_the_request_until_it_opens(self):
        self.write_routes(enabled=False)
        self.first_look()
        self.main("you/argus-ui", A2)
        self.compare("you/argus-ui", A1, A2)
        code, out, err = self.fetch()
        self.assertEqual((code, err), (0, ""), err)
        self.assertIn("you/argus-ui: route deploy-request is closed, so the request is kept for the Delivery page", out)
        self.assertEqual(self.delivered(), {})
        kept = json.loads(self.state.read_text())["kept"]
        self.assertEqual((list(kept), kept["you/argus-ui"]["sha"]), (["you/argus-ui"], A2))
        self.main("you/argus-ui", A3)                                      # a newer one replaces it
        self.compare("you/argus-ui", A2, A3)
        self.fetch()
        self.assertEqual(json.loads(self.state.read_text())["kept"]["you/argus-ui"]["sha"], A3)
        self.write_routes(enabled=True)
        code, out, err = self.fetch()                                      # nothing new, but the kept one goes now
        self.assertEqual((code, err), (0, ""), err)
        self.assertEqual(list(self.delivered()), ["argus-ui-a3a3a3a.json"])
        self.assertEqual(self.delivered()["argus-ui-a3a3a3a.json"]["previous"], A2)
        self.assertEqual(json.loads(self.state.read_text())["kept"], {})

    def test_a_kept_request_goes_only_while_it_is_main_s_tip_and_with_a_fresh_seen(self):
        self.write_routes(enabled=False)
        self.first_look()
        self.main("you/argus-ui", A2)
        self.compare("you/argus-ui", A1, A2)
        self.fetch()
        st = json.loads(self.state.read_text())
        st["kept"]["you/argus-ui"]["seen"] = "2026-01-01T00:00:00+00:00"   # kept for a long time
        self.state.write_text(json.dumps(st))
        self.write_routes(enabled=True)
        self.main("you/argus-ui", "offline")                               # not looked at: it waits
        code, out, err = self.fetch()
        self.assertEqual((code, self.delivered()), (1, {}))
        self.assertIn("you/argus-ui", json.loads(self.state.read_text())["kept"])
        self.main("you/argus-ui", A2)
        self.zeus_deployed("you/argus-ui", "f" * 40)
        code, out, err = self.fetch()
        self.assertEqual((code, err), (0, ""), err)
        msg = self.delivered()["argus-ui-a2a2a2a.json"]
        self.assertNotEqual(msg["seen"], "2026-01-01T00:00:00+00:00")      # Zeus counts 72 hours from now, not from then
        self.assertTrue(ISO.match(msg["seen"]))
        self.assertEqual(msg["previous"], "f" * 40)                         # and against what Zeus runs now
        self.assertEqual(json.loads(self.state.read_text())["kept"], {})

    def test_a_kept_request_that_is_no_longer_the_tip_is_dropped(self):
        self.write_routes(enabled=False)
        self.first_look()
        self.main("you/argus-ui", A2)
        self.compare("you/argus-ui", A1, A2)
        self.main("you/hermes", H2)
        self.compare("you/hermes", H1, H2)
        self.fetch()
        self.write_routes(enabled=True)
        self.main("you/argus-ui", A1)                                      # force-pushed back while the route was closed
        self.compare("you/argus-ui", A2, A1, status="behind")
        self.zeus_deployed("you/hermes", H2)                               # and Zeus deployed the other one himself
        code, out, err = self.fetch()
        self.assertEqual(code, 0, err)
        self.assertIn("you/argus-ui: the kept request for a2a2a2a is dropped", out)
        self.assertIn("you/hermes: the kept request for b2b2b2b is dropped", out)
        self.assertEqual(self.delivered(), {})
        self.assertEqual(json.loads(self.state.read_text())["kept"], {})

    def test_a_quarantined_request_is_said_and_not_sent_again(self):
        self.first_look()
        self.main("you/argus-ui", A2)
        self.compare("you/argus-ui", A1, A2)
        code, out, err = self.fetch(HERMES_FAKE_JANUS="quarantine")
        self.assertEqual(code, 1)
        self.assertIn("argus-ui-a2a2a2a.json: quarantined: The fake Janus was told to answer quarantine.", out)
        self.assertEqual(self.delivered(), {})
        self.assertEqual(len(list((self.stage / "quarantine").iterdir())), 1)
        code, out, err = self.fetch()
        self.assertEqual((code, len(list((self.stage / "quarantine").iterdir()))), (0, 1))

    # --- the state file, config, the command line, the units ---
    def test_a_broken_state_file_is_set_aside_and_nothing_is_sent(self):
        self.first_look()
        self.state.write_text("{ not json")
        self.main("you/argus-ui", A2)
        code, out, err = self.fetch()
        self.assertEqual(code, 0)
        self.assertIn("could not be read; it is set aside as github.json.set-aside-", err)
        self.assertIn("you/argus-ui: first look, main is a2a2a2a", out)
        self.assertEqual(self.delivered(), {})
        self.assertEqual(len(list(self.state.parent.glob("github.json.set-aside-*"))), 1)

    def test_config(self):
        self.assertEqual(config.check().errors, [])
        for job, fragment in [(dict(self.job, repos="you/argus-ui"), 'fetch.github: "repos" must be a list'),
                              (dict(self.job, repos=["argus-ui"]), 'fetch.github: "repos" must be a list'),
                              (dict(self.job, keys={"you/realm": 7}), 'fetch.github: "keys" must map owner/name')]:
            with self.subTest(job):
                self.job = job
                self.write_routes()
                errors = config.check().errors
                self.assertTrue(any(fragment in e for e in errors), errors)
        self.routes.write_text(json.dumps({"version": 1, "stages": {"home": "~/.local/share/hermes/stage"},
                                           "routes": {"deploy-request": {"to": "~/.local/share/zeus/requests/", "stage": "home"}}}))
        code, out, err = self.fetch()
        self.assertEqual(code, 1)
        self.assertIn("routes.json has no fetch.github", err)

    def test_subject_of_a_merge_commit(self):
        self.assertEqual(github.subject(MERGE), "Say why a plugin folder is left out (4.72.1) (#90)")
        self.assertEqual(github.subject("Merge pull request #3 from you/x"), "Merge pull request #3 from you/x")
        self.assertEqual(github.subject("Plain commit\n\nwith a body"), "Plain commit")
        self.assertEqual(github.subject(None), "")

    def test_command_line_and_units(self):
        r = subprocess.run([sys.executable, "-m", "hermes", "fetch", "github"], capture_output=True, text=True, cwd=ROOT)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("you/argus-ui: first look", r.stdout)
        r = subprocess.run([sys.executable, "-m", "hermes", "fetch", "nope"], capture_output=True, text=True, cwd=ROOT)
        self.assertEqual(r.returncode, 2)
        timer = (ROOT / "units/hermes-github.timer").read_text()
        for line in ("OnCalendar=hourly", "Persistent=true", "Unit=hermes-github.service", "WantedBy=timers.target"):
            self.assertIn(line, timer)
        service = (ROOT / "units/hermes-github.service").read_text()
        for line in ("Type=oneshot", "ExecStart=%h/.local/bin/hermes fetch github", "Environment=HERMES_JANUS=%h/.local/bin/janus"):
            self.assertIn(line, service)


if __name__ == "__main__":
    unittest.main()
