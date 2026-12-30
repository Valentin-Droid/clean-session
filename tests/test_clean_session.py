"""End-to-end tests on throwaway repositories. Nothing outside a temporary directory is touched."""
import datetime
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "skills", "clean-session", "scripts", "clean_session.py")
PAST = "2020-01-01T00:00:00Z"


def now(offset=0):
    t = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=offset)
    return t.strftime("%Y-%m-%dT%H:%M:%S.000Z")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="clean-session-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.repo, self.remote = self.path("app"), self.path("remote.git")
        self.github = {"merged": [], "open": [], "issues": {}}
        os.makedirs(self.path("bin"))
        os.symlink(os.path.join(HERE, "fake_gh.py"), self.path("bin", "gh"))
        self.me = str(uuid.uuid4())
        self.env = dict(os.environ, PATH=self.path("bin") + os.pathsep + os.environ["PATH"],
                        FAKE_GITHUB=self.path("github.json"), CLAUDE_CONFIG_DIR=self.path("config"),
                        CLAUDE_CODE_TMPDIR=self.path("tmp"), CLAUDE_CODE_SESSION_ID=self.me,
                        GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
        for who in ("AUTHOR", "COMMITTER"):
            self.env["GIT_%s_NAME" % who], self.env["GIT_%s_EMAIL" % who] = "t", "t@example.com"
        subprocess.run(["git", "init", "-q", "--bare", self.remote], check=True, env=self.env)
        subprocess.run(["git", "init", "-q", "-b", "main", self.repo], check=True, env=self.env)
        self.write(self.repo, "README", "x")
        self.write(self.repo, ".gitignore", ".env\nnode_modules/\n.claude/worktrees/\nshots-ignored.png\n")
        self.git("add", ".")
        self.git("commit", "-qm", "init")
        self.git("remote", "add", "origin", self.remote)
        self.git("branch", "develop")
        self.git("push", "-q", "origin", "main", "develop")
        self.session(self.me, [("main", self.repo)], live=True)

    # helpers
    def path(self, *parts):
        return os.path.join(self.tmp, *parts)

    def write(self, *parts):
        path = os.path.join(*parts[:-1])
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(parts[-1])
        return path

    def git(self, *args, cwd=None):
        return subprocess.run(["git"] + list(args), cwd=cwd or self.repo, env=self.env, check=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True).stdout.strip()

    def feature(self, branch="feature/7-login", number=10, issue=7, state="CLOSED", base="develop",
                link="body", worktree=True):
        """A feature branch with two commits, squash-merged on the remote."""
        wt = self.path("app", ".claude", "worktrees", branch.replace("/", "-"))
        self.git("worktree", "add", "-q", "-b", branch, wt, base)
        for n in "ab":
            self.write(wt, "%s-%s" % (branch.replace("/", "-"), n), n)
            self.git("add", ".", cwd=wt)
            self.git("commit", "-qm", n, cwd=wt)
        self.git("push", "-qu", "origin", branch, cwd=wt)
        head = self.git("rev-parse", branch)
        merge = self.path("merge-%d" % number)
        self.git("worktree", "add", "-q", "--detach", merge, "origin/" + base)
        self.git("merge", "-q", "--squash", branch, cwd=merge)
        self.git("commit", "-qm", "squash", cwd=merge)
        self.git("push", "-q", "origin", "HEAD:" + base, cwd=merge)
        self.git("worktree", "remove", merge)
        if not worktree:
            self.git("worktree", "remove", wt)
        nodes = [{"number": issue, "title": "i", "state": state, "url": "u"}] if issue and link == "github" else []
        self.github["merged"].append({
            "number": number, "title": "Login", "url": "u", "headRefName": branch, "headRefOid": head,
            "baseRefName": base, "mergedAt": now(), "closingIssuesReferences": {"nodes": nodes},
            "body": "Closes #%d" % issue if issue and link == "body" else ""})
        if issue:
            self.github["issues"][str(issue)] = {"title": "i", "state": state, "url": "u", "createdAt": PAST}
        return wt

    def session(self, sid, work, live=False, age=7200, tools=(), scratch=False):
        """A transcript whose entries ran on the given (branch, cwd) pairs, oldest first."""
        project = self.path("config", "projects", "".join(c if c.isalnum() else "-" for c in self.repo))
        os.makedirs(project, exist_ok=True)
        with open(os.path.join(project, sid + ".jsonl"), "w") as f:
            f.write(json.dumps({"type": "custom-title", "customTitle": "T-" + sid[:4]}) + "\n")
            for branch, cwd in work:
                content = [{"type": "tool_use", "name": n, "input": i} for n, i in tools]
                f.write(json.dumps({"type": "assistant", "gitBranch": branch, "cwd": cwd,
                                    "timestamp": now(-age), "message": {"content": content}}) + "\n")
            f.write(json.dumps({"type": "user", "gitBranch": work[-1][0], "cwd": work[-1][1],
                                "timestamp": now(-age + 1800)}) + "\n")
        if live:
            os.makedirs(self.path("config", "sessions"), exist_ok=True)
            self.write(self.tmp, "config", "sessions", sid + ".json",
                       json.dumps({"pid": os.getpid(), "sessionId": sid}))
        if scratch:
            pad = self.path("tmp", "claude-%d" % os.getuid(), "enc", sid, "scratchpad")
            self.write(pad, "deep", "shot.png", "png")
            return pad

    def call(self, *args, cwd=None, stdin=None):
        self.write(self.tmp, "github.json", json.dumps(self.github))
        return subprocess.run([sys.executable, SCRIPT] + list(args), cwd=cwd or self.repo, env=self.env,
                              input=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def scan(self, *args, cwd=None):
        p = self.call("scan", "--json", *args, cwd=cwd)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def find(self, result, kind, status=None):
        return [i for i in result["items"] if i["kind"] == kind and status in (None, i["status"])]

    def clean(self, items):
        return self.call("clean", *[i["id"] for i in items])

    def assertKept(self, result, reason):
        self.assertEqual([i for i in result["items"] if i["kind"] in ("branch", "worktree")], [])
        self.assertIn(reason, json.dumps(result["kept"]))

    def branches(self):
        return self.git("branch", "--format=%(refname:short)").split()


class Merge(Base):
    def test_squash_merge_is_cleaned(self):
        wt = self.feature()
        self.write(wt, "node_modules", "x", "x")
        self.assertNotIn("feature/7-login", self.git("branch", "--merged", "origin/develop"))
        result = self.scan()
        self.assertEqual({i["kind"] for i in result["items"]}, {"worktree", "branch"})
        self.assertEqual({i["status"] for i in result["items"]}, {"ready"})
        sha = self.git("rev-parse", "feature/7-login")
        p = self.clean(result["items"])
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertIn("git branch 'feature/7-login' " + sha, p.stdout)
        self.assertFalse(os.path.exists(wt))
        self.assertEqual(sorted(self.branches()), ["develop", "main"])

    def test_scan_changes_nothing(self):
        wt = self.feature()
        pad = self.session(str(uuid.uuid4()), [("feature/7-login", wt)], scratch=True)
        before = self.git("for-each-ref"), self.git("worktree", "list")
        self.scan()
        self.assertEqual(before, (self.git("for-each-ref"), self.git("worktree", "list")))
        self.assertTrue(os.path.exists(pad))

    def test_uncommitted_changes(self):
        wt = self.feature()
        self.write(wt, "README", "edited")
        self.assertKept(self.scan(), "1 uncommitted file(s): README")

    def test_untracked_file(self):
        self.write(self.feature(), "notes.md", "n")
        self.assertKept(self.scan(), "notes.md")

    def test_unpushed_commit(self):
        wt = self.feature()
        self.git("commit", "-q", "--allow-empty", "-m", "later", cwd=wt)
        self.assertKept(self.scan(), "1 unpushed commit(s)")

    def test_pushed_but_never_merged_commit(self):
        wt = self.feature()
        self.git("commit", "-q", "--allow-empty", "-m", "later", cwd=wt)
        self.git("push", "-q", cwd=wt)
        self.assertKept(self.scan(), "pushed, never merged")

    def test_local_branch_behind_the_pr(self):
        wt = self.feature()
        self.git("reset", "-q", "--hard", "HEAD~1", cwd=wt)
        self.assertEqual(len(self.find(self.scan(), "branch", "ready")), 1)

    def test_no_pr_and_gone_upstream(self):
        self.feature()
        self.git("push", "-q", "origin", ":feature/7-login")
        self.github["merged"] = []
        self.assertEqual(self.scan()["items"], [])

    def test_open_pr_on_the_same_branch(self):
        self.feature()
        self.github["open"] = [{"number": 11, "headRefName": "feature/7-login"}]
        self.assertKept(self.scan(), "PR #11 is still open")

    def test_protected_branches(self):
        for number, name in enumerate(("release/1.0", "develop", "main")):
            if name not in self.branches():
                self.git("branch", name)
            self.github["merged"].append(dict(
                number=number + 20, title="r", url="u", body="Closes #7", headRefName=name,
                headRefOid=self.git("rev-parse", name), baseRefName="main", mergedAt=now(),
                closingIssuesReferences={"nodes": []}))
        self.github["issues"]["7"] = {"title": "i", "state": "CLOSED", "url": "u", "createdAt": PAST}
        self.assertEqual(self.scan()["items"], [])

    def test_missing_worktree_directory(self):
        shutil.rmtree(self.feature())
        self.assertEqual(self.clean(self.scan()["items"]).returncode, 0)
        self.assertEqual(sorted(self.branches()), ["develop", "main"])

    def test_locked_worktree(self):
        self.git("worktree", "lock", self.feature())
        self.assertKept(self.scan(), "locked")

    def test_branch_name_with_a_quote(self):
        self.feature(branch="feature/7-it's;x")
        p = self.clean(self.scan()["items"])
        self.assertIn("git branch 'feature/7-it'\\''s;x'", p.stdout)
        self.assertEqual(sorted(self.branches()), ["develop", "main"])


class MainCheckout(Base):
    def setUp(self):
        super().setUp()
        self.feature(worktree=False)
        self.git("switch", "-q", "feature/7-login")

    def test_switches_to_the_base_then_deletes(self):
        self.write(self.repo, "untracked.md", "kept")
        self.assertEqual(self.clean(self.scan()["items"]).returncode, 0)
        self.assertEqual(self.git("branch", "--show-current"), "develop")
        self.assertNotIn("feature/7-login", self.branches())
        self.assertTrue(os.path.exists(self.path("app", "untracked.md")))

    def test_uncommitted_change(self):
        self.write(self.repo, "README", "edited")
        self.assertKept(self.scan(), "uncommitted change")

    def test_other_session_in_the_main_checkout(self):
        self.session(str(uuid.uuid4()), [("main", self.repo)], live=True)
        self.assertKept(self.scan(), "active session in the main checkout")


class Issues(Base):
    def test_open_issue(self):
        wt = self.feature(state="OPEN")
        pad = self.session(str(uuid.uuid4()), [("feature/7-login", wt)], scratch=True)
        result = self.scan()
        self.assertKept(result, "issue still open: #7")
        self.assertEqual(result["items"], [])
        self.assertTrue(os.path.exists(pad))

    def test_no_issue_must_be_named(self):
        self.feature(branch="feature/login", issue=None)
        result = self.scan()
        self.assertEqual({i["status"] for i in result["items"]}, {"ask"})
        self.assertIn("no issue linked", json.dumps(result["items"]))

    def test_github_link_wins(self):
        self.feature(link="github")
        self.github["issues"] = {}
        self.assertEqual(len(self.find(self.scan(), "branch", "ready")), 1)

    def test_number_in_branch_name(self):
        self.feature(link=None)
        self.assertEqual(len(self.find(self.scan(), "branch", "ready")), 1)
        self.github["issues"]["7"]["state"] = "OPEN"
        self.assertKept(self.scan(), "issue still open")

    def test_zero_padded_number_is_not_an_issue(self):
        self.feature(branch="refactor/07-planning", link=None)
        self.assertEqual(len(self.find(self.scan(), "branch", "ask")), 1)

    def test_number_that_is_a_pull_request(self):
        self.feature(link=None)
        self.github["issues"]["7"]["type"] = "PullRequest"
        self.assertEqual(len(self.find(self.scan(), "branch", "ask")), 1)

    def test_github_unreachable(self):
        self.feature()
        self.github["down"] = True
        p = self.call("scan")
        self.assertEqual((p.returncode, p.stdout), (2, ""))
        self.assertIn("GitHub lookup failed", p.stderr)


class Sessions(Base):
    def test_active_session_on_the_branch(self):
        wt = self.feature()
        pad = self.session(str(uuid.uuid4()), [("feature/7-login", wt)], live=True, scratch=True)
        self.assertKept(self.scan(), "active session")
        self.assertTrue(os.path.exists(pad))

    def test_active_session_working_from_the_main_checkout(self):
        wt = self.feature()
        self.session(str(uuid.uuid4()), [("main", self.repo)], live=True, age=1900,
                     tools=[("Edit", {"file_path": wt + "/a.ts"})])
        self.assertKept(self.scan(), "active session")

    def test_process_in_the_worktree(self):
        wt = self.feature()
        p = subprocess.Popen(["sleep", "60"], cwd=wt)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        self.assertKept(self.scan(), "in use by sleep (pid %d)" % p.pid)

    def test_run_from_inside_the_worktree(self):
        self.assertKept(self.scan(cwd=self.feature()), "this session is inside the worktree")

    def test_scratchpad_of_a_finished_session(self):
        pad = self.session(str(uuid.uuid4()), [("develop", self.repo), ("feature/7-login", self.feature())],
                           scratch=True)
        item, = self.find(self.scan(), "scratchpad", "ready")
        os.chmod(os.path.join(pad, "deep"), 0o500)  # read-only caches must not stop the removal
        self.assertEqual(self.clean([item]).returncode, 0)
        self.assertFalse(os.path.exists(pad))
        self.assertEqual(len(os.listdir(self.path("config", "projects", os.listdir(
            self.path("config", "projects"))[0]))), 2, "transcripts must stay")

    def test_scratchpad_shared_with_unfinished_work(self):
        wt = self.feature()
        self.git("branch", "feature/8-other", "develop")
        pad = self.session(str(uuid.uuid4()), [("feature/7-login", wt), ("feature/8-other", self.repo)], scratch=True)
        result = self.scan()
        self.assertEqual(self.find(result, "scratchpad"), [])
        self.assertIn("also used for feature/8-other", json.dumps(result["kept"]))
        self.assertEqual(self.clean(result["items"]).returncode, 0)
        self.assertTrue(os.path.exists(pad))

    def test_scratchpad_shared_between_finished_issues(self):
        a, b = self.feature(), self.feature(branch="feature/8-other", number=11, issue=8)
        self.session(str(uuid.uuid4()), [("feature/7-login", a), ("feature/8-other", b)], scratch=True)
        self.assertEqual(len(self.find(self.scan("--pr", "10"), "scratchpad", "ready")), 1)
        self.github["issues"]["8"]["state"] = "OPEN"
        self.assertEqual(self.find(self.scan("--pr", "10"), "scratchpad"), [])

    def test_scratchpad_without_a_feature_branch(self):
        self.session(str(uuid.uuid4()), [("develop", self.repo)], scratch=True)
        self.assertEqual(len(self.find(self.scan(), "scratchpad", "ask")), 1)

    def test_current_session_keeps_an_empty_scratchpad(self):
        pad = self.session(self.me, [("feature/7-login", self.feature()), ("main", self.repo)],
                           live=True, scratch=True)
        self.assertEqual(self.clean(self.find(self.scan(), "scratchpad", "ready")).returncode, 0)
        self.assertEqual(os.listdir(pad), [])

    def test_without_a_session_registry_recent_transcripts_are_active(self):
        shutil.rmtree(self.path("config", "sessions"))
        self.session(str(uuid.uuid4()), [("feature/7-login", self.feature())], scratch=True)
        self.assertKept(self.scan(), "active session")


class Media(Base):
    def shot(self, name, branch, **kw):
        path = self.write(self.repo, name, "png")
        self.session(str(uuid.uuid4()), [(branch, self.repo)], age=600,
                     tools=[("Bash", {"command": "xcrun simctl io booted screenshot " + name})], **kw)
        return path

    def test_screenshot_taken_for_finished_work(self):
        self.feature()
        path = self.shot("after.png", "feature/7-login")
        self.assertEqual(self.clean(self.find(self.scan(), "media", "ready")).returncode, 0)
        self.assertFalse(os.path.exists(path))

    def test_screenshot_of_unfinished_work(self):
        self.feature()
        self.git("branch", "feature/8-other")
        self.shot("wip.png", "feature/8-other")
        result = self.scan()
        self.assertEqual(self.find(result, "media"), [])
        self.assertIn("unfinished work", json.dumps(result["kept"]))

    def test_unknown_origin_is_listed_apart(self):
        self.write(self.repo, "logo.png", "png")
        self.write(self.repo, "shots-ignored.png", "png")
        item, = self.find(self.scan(), "media")
        self.assertEqual((item["status"], item["files"]), ("ask", ["logo.png", "shots-ignored.png"]))

    def test_tracked_image_is_never_listed(self):
        self.feature()
        self.shot("tracked.png", "feature/7-login")
        self.git("add", "tracked.png")
        self.git("commit", "-qm", "image")
        self.assertEqual(self.find(self.scan(), "media"), [])

    def test_unknown_media_in_the_worktree(self):
        self.write(self.feature(), "design.png", "png")
        item, = self.find(self.scan(), "worktree")
        self.assertEqual(item["status"], "ask")
        self.assertIn("design.png", json.dumps(item["reasons"]))

    def test_env_file_only_in_the_worktree(self):
        wt = self.feature()
        self.write(wt, ".env", "A=1")
        self.assertEqual(self.find(self.scan(), "worktree")[0]["status"], "ask")
        self.write(self.repo, ".env", "A=1")
        self.assertEqual(self.find(self.scan(), "worktree")[0]["status"], "ready")


class Clean(Base):
    def test_change_between_scan_and_clean(self):
        wt = self.feature()
        items = self.scan()["items"]
        self.write(wt, "new.ts", "work")
        p = self.clean(items)
        self.assertEqual(p.returncode, 1)
        self.assertEqual(p.stdout.count("REFUSED"), 2)
        self.assertTrue(os.path.exists(os.path.join(wt, "new.ts")))

    def test_new_screenshot_between_scan_and_clean(self):
        wt = self.feature()
        items = self.find(self.scan(), "worktree")
        self.write(wt, "new.png", "png")
        self.assertIn("REFUSED", self.clean(items).stdout)
        self.assertTrue(os.path.exists(wt))

    def test_only_named_items_are_deleted(self):
        wt = self.feature()
        self.feature(branch="feature/8-other", number=11, issue=8)
        self.clean([i for i in self.scan()["items"] if i["pr"] == 11])
        self.assertTrue(os.path.exists(wt))
        self.assertEqual(sorted(self.branches()), ["develop", "feature/7-login", "main"])

    def test_branch_without_its_worktree(self):
        wt = self.feature()
        self.assertIn("FAILED", self.clean(self.find(self.scan(), "branch")).stdout)
        self.assertTrue(os.path.exists(wt))


class Hook(Base):
    def hook(self):
        p = self.call("hook", stdin=json.dumps({"cwd": self.repo}))
        self.assertEqual((p.returncode, p.stderr), (0, ""))
        return p.stdout

    def test_reports_finished_work(self):
        self.feature()
        out = json.loads(self.hook())["hookSpecificOutput"]
        self.assertEqual(out["hookEventName"], "SessionStart")
        self.assertIn("PR #10", out["additionalContext"])

    def test_silent_when_there_is_nothing_to_say(self):
        self.assertEqual(self.hook(), "")
        self.feature(state="OPEN")
        self.assertEqual(self.hook(), "")
        self.github["down"] = True
        self.assertEqual(self.hook(), "")


if __name__ == "__main__":
    unittest.main()
