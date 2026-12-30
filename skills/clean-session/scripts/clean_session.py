#!/usr/bin/env python3
"""Find and delete what a Claude Code session leaves behind once its PR is merged.

  scan  [--pr N ...] [--branch B ...] [--json]   read-only; prints items with an ID
  clean ID [ID ...]                              re-scans, then deletes only those IDs
  hook                                           SessionStart hook; read-only, silent on error

Standard library only, Python 3.9+. Needs git and an authenticated gh.
"""
import argparse
import datetime
import fnmatch
import filecmp
import glob
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

PROTECTED = ["main", "master", "develop", "dev", "trunk", "staging", "production",
             "gh-pages", "release/*", "releases/*"]
MEDIA = r"(?:png|jpe?g|gif|webp|heic|tiff|mp4|mov|webm)"
MEDIA_FILE = re.compile(r"\." + MEDIA + r"$", re.I)
MEDIA_NAME = re.compile(r"[\w@%+,.-]+\." + MEDIA + r"\b", re.I)
CAPTURE = re.compile(r"screen-?_?shot|screencapture|screencap|simctl\s+io|screenrecord|recordVideo", re.I)
# Ignored directories worth opening because tools drop captures there.
CAPTURE_DIR = re.compile(r"screen-?_?shots?|playwright|test-results", re.I)
# Ignored files that may hold something no other copy has.
PRECIOUS = re.compile(r"(^|/)(\.env[^/]*|[^/]+\.(pem|key|p8|p12|jks|keystore|mobileprovision|sqlite3?|db)|local\.properties)$", re.I)
CLOSING = re.compile(r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?):?\s+((?:#\d+(?:\s*(?:,|and|&)\s*)?)+)", re.I)
BRANCH_ISSUE = re.compile(r"(?:^|/)(?:issue[-_]?|gh-?)?([1-9]\d*)(?=[-_]|$)", re.I)
TITLE_ISSUE = re.compile(r"\(#([1-9]\d*)\)")
RECENT_TOUCH = 3600     # a live session blocks a branch it touched this recently
FALLBACK_ACTIVE = 1800  # transcript age that means "active" when no session registry exists
HOOK_WINDOW_DAYS = 14
MAX_PR_PAGES = 10

ENV = dict(os.environ, LC_ALL="C", GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0",
           GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1")


class Fatal(Exception):
    pass


def run(args, cwd=None, timeout=120):
    try:
        p = subprocess.run(args, cwd=cwd, env=ENV, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, timeout=timeout)
    except FileNotFoundError:
        raise Fatal("%s is not installed" % args[0])
    except subprocess.TimeoutExpired:
        raise Fatal("%s timed out" % " ".join(args[:3]))
    return p.returncode, os.fsdecode(p.stdout), os.fsdecode(p.stderr).strip()


def git(cwd, *args):
    code, out, err = run(["git", "-C", cwd] + list(args))
    if code:
        raise Fatal("git %s: %s" % (args[0], err))
    return out


def git_ok(cwd, *args):
    return run(["git", "-C", cwd] + list(args))[0] == 0


def under(path, root):
    return path == root or path.startswith(root.rstrip("/") + "/")


def is_protected(branch, default):
    return branch == default or any(fnmatch.fnmatchcase(branch, p) for p in PROTECTED)


# ---------------------------------------------------------------- git

class Repo:
    def __init__(self, cwd):
        if not git_ok(cwd, "rev-parse", "--git-dir"):
            raise Fatal("not inside a git repository")
        self.worktrees = []
        for block in git(cwd, "worktree", "list", "--porcelain", "-z").split("\0\0"):
            wt = {}
            for line in block.strip("\0").split("\0"):
                key, _, value = line.partition(" ")
                wt[key] = value or True
            if "worktree" in wt:
                self.worktrees.append({
                    "path": os.path.realpath(wt["worktree"]),
                    "branch": re.sub("^refs/heads/", "", wt["branch"]) if "branch" in wt else None,
                    "locked": "locked" in wt, "bare": "bare" in wt,
                })
        self.root = self.worktrees[0]["path"]
        self.branches = {}
        for line in git(cwd, "for-each-ref", "--format=%(refname)%00%(objectname)", "refs/heads").splitlines():
            ref, sha = line.split("\0")
            self.branches[ref[len("refs/heads/"):]] = sha

    def worktree_of(self, branch):
        return next((w for w in self.worktrees if w["branch"] == branch), None)

    def has(self, sha):
        return git_ok(self.root, "cat-file", "-e", sha + "^{commit}")

    def missing_commits(self, tip, pr, online=True):
        """Commits of `tip` the merged PR does not account for: (count, unpushed count)."""
        head = pr["headRefOid"]
        if tip == head:
            return 0, 0
        local_head = self.has(head)
        if local_head:
            if git_ok(self.root, "merge-base", "--is-ancestor", tip, head):
                return 0, 0
        elif online:
            code, out, _ = run(["gh", "api", "repos/{owner}/{repo}/compare/%s...%s" % (head, tip),
                                "--jq", ".status"], self.root)
            if code == 0 and out.strip() in ("identical", "behind"):
                return 0, 0
        known = [head] if local_head else []
        known += git(self.root, "for-each-ref", "--format=%(refname)",
                     "refs/remotes/*/" + pr["baseRefName"]).split()
        ahead = int(git(self.root, "rev-list", "--count", tip, "--not", *known))
        unpushed = int(git(self.root, "rev-list", "--count", tip, "--not", "--remotes", *known))
        return ahead, unpushed

    def status(self, path):
        """(tracked changes, untracked files, ignored entries), paths relative to the worktree."""
        out = git(path, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored=matching",
                  "--no-renames")
        changed, untracked, ignored = [], [], []
        for entry in filter(None, out.split("\0")):
            {"??": untracked, "!!": ignored}.get(entry[:2], changed).append(entry[3:])
        return changed, untracked, ignored


# ---------------------------------------------------------------- GitHub

PR_QUERY = """query($owner:String!,$name:String!,$after:String){repository(owner:$owner,name:$name){
defaultBranchRef{name}
open:pullRequests(states:OPEN,first:100,orderBy:{field:UPDATED_AT,direction:DESC}){nodes{number headRefName}}
merged:pullRequests(states:MERGED,first:100,after:$after,orderBy:{field:UPDATED_AT,direction:DESC}){
pageInfo{hasNextPage endCursor}
nodes{number title url body headRefName headRefOid baseRefName mergedAt
closingIssuesReferences(first:25){nodes{number title state url}}}}}}"""


def graphql(repo, query, **fields):
    args = ["gh", "api", "graphql", "-F", "owner={owner}", "-F", "name={repo}", "-f", "query=" + query]
    for key, value in fields.items():
        args += ["-f", "%s=%s" % (key, value)]
    _, out, err = run(args, repo.root, timeout=30)
    try:
        data = json.loads(out)["data"]["repository"]
    except (ValueError, KeyError, TypeError):
        data = None
    if not data:
        raise Fatal("GitHub lookup failed: " + (err or "no data"))
    return data


class GitHub:
    def __init__(self, repo, pages=MAX_PR_PAGES):
        self.repo, self.merged, after, self.truncated = repo, [], None, False
        for _ in range(pages):
            data = graphql(repo, PR_QUERY, **({"after": after} if after else {}))
            self.merged += data["merged"]["nodes"]
            info = data["merged"]["pageInfo"]
            after, self.truncated = info["endCursor"], info["hasNextPage"]
            if not self.truncated:
                break
        self.default = (data["defaultBranchRef"] or {}).get("name")
        self.open = {}
        for pr in data["open"]["nodes"]:
            self.open[pr["headRefName"]] = pr["number"]
        self.merged.sort(key=lambda p: p["mergedAt"], reverse=True)

    def resolve_issues(self, prs):
        """Set pr["issues"], each with its state and the evidence that links it to the PR."""
        guesses = {}
        for pr in prs:
            linked = pr["closingIssuesReferences"]["nodes"]
            pr["issues"] = [dict(i, source="GitHub link") for i in linked]
            if linked:
                continue
            found = {}
            for refs in CLOSING.findall(pr["body"] or ""):
                for n in re.findall(r"\d+", refs):
                    found.setdefault(int(n), "closing keyword in PR body")
            if not found:
                for n in TITLE_ISSUE.findall(pr["title"]):
                    found.setdefault(int(n), "number in PR title")
                for n in BRANCH_ISSUE.findall(pr["headRefName"])[:1]:
                    found.setdefault(int(n), "number in branch name")
            found.pop(pr["number"], None)
            if found:
                guesses[pr["number"]] = (pr, found)
        numbers = sorted({n for _, found in guesses.values() for n in found})
        details = {}
        for i in range(0, len(numbers), 50):
            query = "query($owner:String!,$name:String!){repository(owner:$owner,name:$name){%s}}" % " ".join(
                "i%d:issueOrPullRequest(number:%d){__typename ...on Issue{number title state url createdAt}}"
                % (n, n) for n in numbers[i:i + 50])
            details.update(graphql(self.repo, query))
        for pr, found in guesses.values():
            for n, source in sorted(found.items()):
                issue = details.get("i%d" % n)
                # A number may be a PR, or belong to an unrelated later issue.
                if issue and issue["__typename"] == "Issue" and issue["createdAt"] < pr["mergedAt"]:
                    pr["issues"].append(dict(issue, source=source))


def match_pr(repo, hub, branch, sha, online=True):
    """The merged PR that accounts for this branch: same name first, then same head commit."""
    named = [p for p in hub.merged if p["headRefName"] == branch]
    best = None
    for pr in named:
        gap = repo.missing_commits(sha, pr, online)
        if gap == (0, 0):
            return pr, gap
        best = best or (pr, gap)
    if best:
        return best
    pr = next((p for p in hub.merged if p["headRefOid"] == sha), None)
    return (pr, (0, 0)) if pr else (None, None)


def issue_verdict(pr):
    """(status, reason) from the issue side alone."""
    still_open = [i for i in pr["issues"] if i["state"] != "CLOSED"]
    if still_open:
        return "keep", "issue still open: " + ", ".join("#%d" % i["number"] for i in still_open)
    if not pr["issues"]:
        return "ask", "no issue linked to PR #%d" % pr["number"]
    return "ready", None


# ---------------------------------------------------------------- sessions

def config_dir():
    return os.path.realpath(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"))


def scratch_bases():
    roots = [os.environ.get("CLAUDE_CODE_TMPDIR"), "/private/tmp", "/tmp"]
    bases = []
    for root in filter(None, roots):
        base = os.path.realpath(os.path.join(root, "claude-%d" % os.getuid()))
        if os.path.isdir(base) and base not in bases:
            bases.append(base)
    return bases


def live_sessions():
    """(ids of running sessions, whether the registry can be trusted)."""
    ids, seen = {}, False
    for path in glob.glob(os.path.join(config_dir(), "sessions", "*.json")):
        try:
            with open(path) as f:
                entry = json.load(f)
            seen = True
            os.kill(int(entry["pid"]), 0)
        except (ValueError, KeyError, TypeError, OSError) as e:
            if not isinstance(e, PermissionError):
                continue
        ids[entry["sessionId"]] = entry
    return ids, seen


def process_cwds():
    """[(cwd, "name (pid N)")] for every visible process, or None if it cannot be determined."""
    found = []
    if os.path.isdir("/proc/self"):
        for link in glob.glob("/proc/[0-9]*/cwd"):
            try:
                with open(os.path.join(os.path.dirname(link), "comm")) as f:
                    found.append((os.readlink(link), "%s (pid %s)" % (f.read().strip(), link.split("/")[2])))
            except OSError:
                pass
        return found
    try:
        _, out, _ = run(["lsof", "-a", "-d", "cwd", "-Fpcn"], timeout=30)
    except Fatal:
        return None
    field = {}
    for line in out.splitlines():
        field[line[:1]] = line[1:]
        if line.startswith("n"):
            found.append((field["n"], "%s (pid %s)" % (field.get("c"), field.get("p"))))
    return found or None


def users_of(path, cwds):
    return sorted({who for cwd, who in cwds or [] if under(cwd, path)})


class Session:
    def __init__(self, path):
        self.id = os.path.basename(path)[:-len(".jsonl")]
        self.files = [path] + glob.glob(glob.escape(path[:-len(".jsonl")]) + "/**/*.jsonl", recursive=True)
        self.title, self.cwds, self.shots = "", {}, set()
        self.touched = {}     # branch -> last time seen
        self.start, self.end = None, 0
        self.mtime = max(os.path.getmtime(f) for f in self.files)
        self.live = self.current = False
        self.last = (None, None)  # (cwd, branch) of the latest main-thread entry

    def read(self, mentions):
        for n, name in enumerate(self.files):
            with open(name, "rb") as f:
                for raw in f:
                    self._line(raw, mentions, main=(n == 0))
        return self

    def _line(self, raw, mentions, main):
        if b'"gitBranch"' not in raw:
            if b'Title":' in raw[:400]:
                try:
                    d = json.loads(raw)
                    self.title = d.get("customTitle") or self.title or d.get("aiTitle") or ""
                except ValueError:
                    pass
            return
        try:
            d = json.loads(raw)
            when = datetime.datetime.fromisoformat(d["timestamp"].replace("Z", "+00:00")).timestamp()
        except (ValueError, KeyError, AttributeError):
            return
        self.start = min(self.start or when, when)
        self.end = max(self.end, when)
        branch, cwd = d.get("gitBranch"), d.get("cwd")
        if cwd:
            self.cwds[cwd] = when
        if branch and branch != "HEAD":
            self.touched[branch] = max(when, self.touched.get(branch, 0))
        if main:
            self.last = (cwd, branch)
        if d.get("type") != "assistant" or b'"tool_use"' not in raw:
            return
        for block in (d.get("message") or {}).get("content") or []:
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                continue
            text = json.dumps(block.get("input"), ensure_ascii=False)
            for pattern, target in mentions:
                if pattern.search(text):
                    self.touched[target] = max(when, self.touched.get(target, 0))
            if MEDIA_NAME.search(text) and CAPTURE.search("%s %s" % (block.get("name"), text)):
                self.shots.update(MEDIA_NAME.findall(text))

    def label(self):
        return self.title or "session " + self.id[:8]


def load_sessions(repo):
    """Every session that ran inside this repository or one of its worktrees."""
    encode = lambda p: re.sub(r"[^A-Za-z0-9]", "-", p)
    roots = [w["path"] for w in repo.worktrees]
    prefixes = tuple({encode(r) for r in roots})
    mentions = []
    for wt in repo.worktrees[1:]:
        if wt["branch"]:
            names = [wt["path"], os.path.relpath(wt["path"], repo.root)]
            mentions.append((re.compile("(?:%s)(?![\\w.-]*\\w)" % "|".join(map(re.escape, names))), wt["branch"]))
    live, trusted = live_sessions()
    current = os.environ.get("CLAUDE_CODE_SESSION_ID")
    trusted = trusted and (not current or current in live)
    sessions = []
    for project in glob.glob(os.path.join(glob.escape(config_dir()), "projects", "*")):
        if not os.path.basename(project).startswith(prefixes):
            continue
        for path in glob.glob(os.path.join(glob.escape(project), "*.jsonl")):
            s = Session(path).read(mentions)
            if not any(under(os.path.realpath(c), r) for c in s.cwds for r in roots):
                continue
            s.current = s.id == current
            s.live = s.id in live or (not trusted and time.time() - s.mtime < FALLBACK_ACTIVE)
            sessions.append(s)
    return sessions


# ---------------------------------------------------------------- scan

def size_of(path):
    code, out, _ = run(["du", "-sk", path], timeout=600)
    try:
        return int(out.split()[0]) * 1024
    except (IndexError, ValueError):
        return 0


def make_item(kind, status, target, identity="", **extra):
    key = "\0".join([kind, target, identity])
    return dict(extra, kind=kind, status=status, target=target,
                id=hashlib.sha256(os.fsencode(key)).hexdigest()[:8], size=0)


class Scan:
    def __init__(self, cwd, prs=(), branches=(), ids=None):
        self.repo = Repo(cwd)
        self.hub = GitHub(self.repo)
        self.cwd = os.path.realpath(cwd)
        self.filtered = bool(prs or branches)
        self.selected = lambda pr, branch: (not self.filtered or pr["number"] in prs or branch in branches)
        self.items, self.kept, self.tasks = [], [], {}
        self.sessions = load_sessions(self.repo)
        self.cwds = process_cwds()
        self.evaluate_branches()
        self.evaluate_scratchpads()
        self.evaluate_media()
        with ThreadPoolExecutor(8) as pool:
            on_disk = [i for i in self.items if i["kind"] in ("worktree", "scratchpad")
                       and (ids is None or i["id"] in ids)]
            for item, size in zip(on_disk, pool.map(lambda i: size_of(i["target"]), on_disk)):
                item["size"] = size

    def evaluate_branches(self):
        names = set(self.repo.branches)
        for s in self.sessions:
            names.update(s.touched)
        matches = {}
        for name in sorted(names):
            if is_protected(name, self.hub.default):
                continue
            sha = self.repo.branches.get(name)
            if sha:
                pr, gap = match_pr(self.repo, self.hub, name, sha)
            else:
                pr, gap = next((p for p in self.hub.merged if p["headRefName"] == name), None), (0, 0)
            if pr:
                matches[name] = (pr, gap)
        self.hub.resolve_issues(list({p["number"]: p for p, _ in matches.values()}.values()))
        for name, (pr, gap) in matches.items():
            self.tasks[name] = self.evaluate_task(name, pr, gap)

    def evaluate_task(self, name, pr, gap):
        status, reason = issue_verdict(pr)
        task = {"branch": name, "pr": pr, "status": status, "reasons": [reason] if reason else []}
        block = lambda why: (task.update(status="keep"), task["reasons"].append(why))
        if name in self.hub.open:
            block("PR #%d is still open on this branch" % self.hub.open[name])
        sha = self.repo.branches.get(name)
        if not sha:
            return task
        ahead, unpushed = gap
        if unpushed:
            block("%d unpushed commit(s) not in PR #%d" % (unpushed, pr["number"]))
        elif ahead:
            block("%d commit(s) not in PR #%d (pushed, never merged)" % (ahead, pr["number"]))
        wt, notes, missing, files = self.repo.worktree_of(name), [], False, []
        if wt:
            missing = not os.path.isdir(wt["path"])
            is_main = wt["path"] == self.repo.root
            if wt["locked"]:
                block("worktree is locked")
            if not missing:
                if is_main:
                    self.check_main(wt["path"], pr, block)
                else:
                    files = self.check_worktree(wt["path"], block, task, notes)
        for s in self.sessions:
            busy = s.last[1] == name or time.time() - s.touched.get(name, 0) < RECENT_TOUCH
            if s.live and not s.current and name in s.touched and busy:
                block("active session: " + s.label())
        if self.selected(pr, name):
            if task["status"] == "keep":
                self.kept.append({"target": name, "pr": pr["number"], "reasons": task["reasons"]})
                return task
            common = {"pr": pr["number"], "branch": name, "reasons": list(task["reasons"])}
            if wt and wt["path"] != self.repo.root:
                self.items.append(make_item("worktree", task["status"], wt["path"], "\0".join(
                    [sha] + files + task["reasons"]), files=files, notes=notes + (
                        ["directory already gone, only the registration is left"] if missing else []), **common))
            switch = pr["baseRefName"] if wt and wt["path"] == self.repo.root else None
            self.items.append(make_item("branch", task["status"], name, sha, sha=sha, switch=switch,
                                        notes=["switches the main checkout to " + switch] if switch else [],
                                        **common))
        return task

    def check_main(self, path, pr, block):
        changed, _, _ = self.repo.status(path)
        if changed:
            block("checked out in the main checkout with %d uncommitted change(s)" % len(changed))
        base = pr["baseRefName"]
        if base not in self.repo.branches:
            block("checked out in the main checkout and there is no local %s to switch to" % base)
        elif self.repo.worktree_of(base):
            block("checked out in the main checkout and %s is in use by another worktree" % base)
        others = [w["path"] for w in self.repo.worktrees[1:]]
        for s in self.sessions:
            cwd = os.path.realpath(s.last[0] or "/")
            if s.live and not s.current and under(cwd, path) and not any(under(cwd, o) for o in others):
                block("active session in the main checkout: " + s.label())

    def check_worktree(self, path, block, task, notes):
        """Returns the untracked media that would go with the worktree."""
        if under(self.cwd, path):
            block("this session is inside the worktree")
        elif self.cwds is None:
            block("cannot tell whether a process is using the worktree (lsof missing)")
        elif users_of(path, self.cwds):
            block("in use by " + preview(users_of(path, self.cwds)))
        if any(w["path"] != path and under(w["path"], path) for w in self.repo.worktrees):
            block("contains another worktree")
        changed, untracked, ignored = self.repo.status(path)
        media = [f for f in untracked if MEDIA_FILE.search(f)]
        work = changed + [f for f in untracked if f not in media]
        if work:
            block("%d uncommitted file(s): %s" % (len(work), preview(work)))
        unsure = [f for f in media if not self.captured_by(os.path.join(path, f))]
        shots = [f for f in media if f not in unsure]
        if shots:
            notes.append("includes %d screenshot(s) taken by Claude: %s" % (len(shots), preview(shots)))
        precious = [f for f in ignored if PRECIOUS.search(f) and not same_file(
            os.path.join(path, f), os.path.join(self.repo.root, f))]
        for files, why in ((unsure, "untracked media of unknown origin"),
                           (precious, "ignored files with no identical copy in the main checkout")):
            if files:
                task["reasons"].append("%s: %s" % (why, preview(files)))
                if task["status"] == "ready":
                    task["status"] = "ask"
        return sorted(media)

    def captured_by(self, path):
        """Sessions that took this screenshot: same name in a capture command, written while it ran."""
        try:
            mtime = os.lstat(path).st_mtime
        except OSError:
            return []
        return [s for s in self.sessions if os.path.basename(path) in s.shots
                and s.start - 60 <= mtime <= s.end + 60]

    def session_status(self, s):
        """(status, reasons, branches) of the work a session did, protected branches aside."""
        names = [b for b in s.touched if not is_protected(b, self.hub.default)]
        if not names:
            return "ask", ["never left " + (", ".join(sorted(s.touched)) or "the default branch")], names
        status, reasons = "ready", []
        for name in names:
            task = self.tasks.get(name)
            verdict = task["status"] if task else "keep"
            if verdict == "keep":
                status = "keep"
                reasons.append("also used for %s (not finished)" % name)
            elif verdict == "ask":
                status = "ask" if status == "ready" else status
                reasons.append("used for %s: %s" % (name, "; ".join(task["reasons"])))
        return status, reasons, names

    def in_scope(self, names):
        return not self.filtered or any(
            n in self.tasks and self.selected(self.tasks[n]["pr"], n) for n in names)

    def evaluate_scratchpads(self):
        for s in self.sessions:
            for base in scratch_bases():
                for path in glob.glob(os.path.join(glob.escape(base), "*", s.id, "scratchpad")):
                    status, reasons, names = self.session_status(s)
                    if os.path.realpath(path) != path or not os.listdir(path) or not self.in_scope(names):
                        continue
                    if s.live and not s.current:
                        status, reasons = "keep", ["active session"] + reasons
                    if any(under(w["path"], path) for w in self.repo.worktrees):
                        status, reasons = "keep", ["contains a registered worktree"] + reasons
                    if users_of(path, self.cwds):
                        status, reasons = "keep", ["in use by " + preview(users_of(path, self.cwds))] + reasons
                    if status == "keep":
                        self.kept.append({"target": path, "session": s.label(), "reasons": reasons})
                        continue
                    self.items.append(make_item(
                        "scratchpad", status, path, session=s.label(), session_id=s.id, current=s.current, branches=names, reasons=reasons,
                        last=time.strftime("%Y-%m-%d", time.localtime(s.end)),
                        notes=(["this session: contents only"] if s.current else []) + clones(path)))

    def evaluate_media(self):
        """Untracked or ignored media in the main checkout. Tracked files are never listed."""
        root = self.repo.root
        _, untracked, ignored = self.repo.status(root)
        files = [f for f in untracked + ignored if MEDIA_FILE.search(f)]
        for d in (d for d in ignored if d.endswith("/") and CAPTURE_DIR.search(os.path.basename(d[:-1]))):
            for parent, _, names in os.walk(os.path.join(root, d)):
                files += [os.path.relpath(os.path.join(parent, n), root) for n in names if MEDIA_FILE.search(n)]
        scoped = [s for s in self.sessions if self.in_scope(self.session_status(s)[2])]
        since = min((s.start for s in scoped if s.start), default=time.time()) if self.filtered else 0
        groups = {}
        for f in sorted(set(files)):
            path = os.path.join(root, f)
            info = os.lstat(path)
            authors = self.captured_by(path)
            if self.filtered and (info.st_mtime < since or (authors and not set(authors) & set(scoped))):
                continue
            verdicts = [self.session_status(s) for s in authors]
            if any(v[0] == "keep" for v in verdicts) or any(s.live and not s.current for s in authors):
                self.kept.append({"target": path, "reasons": ["screenshot of unfinished work: " +
                                                              ", ".join(s.label() for s in authors)]})
                continue
            ready = bool(verdicts) and all(v[0] == "ready" for v in verdicts)
            why = "" if ready else "taken in " + authors[0].label() if authors else "unknown origin"
            groups.setdefault((os.path.dirname(path), why), []).append((os.path.basename(path), info))
        for (folder, why), found in groups.items():
            item = make_item("media", "ask" if why else "ready", folder,
                             "\0".join("%s:%d:%d" % (n, i.st_size, i.st_mtime_ns) for n, i in found),
                             files=[n for n, _ in found], reasons=[why] if why else [],
                             notes=["%d file(s): %s" % (len(found), preview([n for n, _ in found]))])
            item["size"] = sum(i.st_size for _, i in found)
            self.items.append(item)


def clones(path):
    """A scratchpad can hold a repository of its own, with commits that exist nowhere else."""
    found = [g for depth in ("", "*/", "*/*/") for g in glob.glob(os.path.join(glob.escape(path), depth + ".git"))]
    names = [os.path.relpath(os.path.dirname(g), path) for g in found]
    return ["contains git repositories: " + preview(names)] if names else []


def same_file(a, b):
    try:
        return filecmp.cmp(a, b, shallow=False)
    except OSError:
        return False


def preview(files, n=4):
    return ", ".join(files[:n]) + (" +%d more" % (len(files) - n) if len(files) > n else "")


# ---------------------------------------------------------------- output

def human(size):
    for unit in ("B", "K", "M"):
        if size < 1024:
            return "%d%s" % (size, unit)
        size /= 1024.0
    return "%.1fG" % size


def describe(scan, item):
    lines = ["  [%s] %-10s %6s  %s" % (item["id"], item["kind"],
                                       human(item["size"]) if item["kind"] != "branch" else "", item["target"])]
    detail = []
    if item["kind"] == "branch":
        pr = scan.tasks[item["branch"]]["pr"]
        lines[0] += " @ " + item["sha"][:9]
        detail.append("PR #%d merged %s" % (pr["number"], pr["mergedAt"][:10]))
        detail += ["issue #%d closed (%s)" % (i["number"], i["source"]) for i in pr["issues"]]
    if item["kind"] == "scratchpad":
        detail.append("%s, last used %s" % (item["session"], item["last"]))
        if item["branches"]:
            detail.append("branches: " + ", ".join(sorted(item["branches"])))
    detail += item["notes"] + item["reasons"]
    return lines + (["      " + "; ".join(detail)] if detail else [])


def render(scan):
    order = {"worktree": 0, "branch": 1, "scratchpad": 2, "media": 3}
    out = ["Repository: " + scan.repo.root]
    if scan.hub.truncated:
        out.append("Only the %d most recently updated merged PRs were read." % len(scan.hub.merged))
    for status, title in (("ready", "READY: PR merged, issue closed, nothing to lose"),
                          ("ask", "ASK: delete only if the user names it")):
        items = sorted((i for i in scan.items if i["status"] == status),
                       key=lambda i: (order[i["kind"]], -i["size"]))
        out.append("\n%s (%d items, %s)" % (title, len(items), human(sum(i["size"] for i in items))))
        for item in items:
            out += describe(scan, item)
    out.append("\nKEPT (%d)" % len(scan.kept))
    for k in scan.kept:
        extra = " (PR #%d)" % k["pr"] if "pr" in k else " (%s)" % k["session"] if "session" in k else ""
        out.append("  %s%s: %s" % (k["target"], extra, "; ".join(k["reasons"])))
    others = [b for b in scan.repo.branches if b not in scan.tasks and not is_protected(b, scan.hub.default)]
    if others and not scan.filtered:
        out.append("\n%d local branch(es) match no merged PR and were left out." % len(others))
    return "\n".join(out)


# ---------------------------------------------------------------- clean

def remove_tree(path, keep_root):
    def retry(func, target, _):
        os.chmod(os.path.dirname(target), stat.S_IRWXU)
        if not os.path.islink(target):
            os.chmod(target, stat.S_IRWXU)
        func(target)
    for name in os.listdir(path):
        child = os.path.join(path, name)
        if os.path.isdir(child) and not os.path.islink(child):
            shutil.rmtree(child, onerror=retry)
        else:
            os.unlink(child)
    if not keep_root:
        os.rmdir(path)


def delete(scan, item):
    repo, target = scan.repo, item["target"]
    if item["kind"] == "worktree":
        if os.path.isdir(target):
            changed, untracked, _ = repo.status(target)
            if changed or sorted(untracked) != item["files"]:
                raise Fatal("the worktree changed since the scan")
            if users_of(target, process_cwds()):
                raise Fatal("a process entered the worktree since the scan")
            for f in untracked:
                os.unlink(os.path.join(target, f))
        git(repo.root, "worktree", "remove", target)  # no --force: git has the last word
        return "removed"
    if item["kind"] == "branch":
        ref = "refs/heads/" + target
        if git(repo.root, "rev-parse", "--verify", ref).strip() != item["sha"]:
            raise Fatal("the branch moved since the scan")
        if item["switch"]:
            git(repo.root, "switch", "--no-guess", item["switch"])
        git(repo.root, "branch", "-D", "--", target)
        return "removed; restore with: git branch '%s' %s" % (target.replace("'", "'\\''"), item["sha"])
    if item["kind"] == "scratchpad":
        if item["session_id"] in live_sessions()[0] and not item["current"]:
            raise Fatal("the session became active since the scan")
        remove_tree(target, keep_root=item["current"])
        return "removed"
    paths = [os.path.join(target, name) for name in item["files"]]
    if git(repo.root, "ls-files", "--", *[":(literal)" + os.path.relpath(p, repo.root) for p in paths]):
        raise Fatal("a file is now tracked by git")
    for path in paths:
        os.unlink(path)
    return "%d file(s) removed" % len(paths)


def clean(cwd, ids):
    scan = Scan(cwd, ids=ids)
    items = {i["id"]: i for i in scan.items}
    order = ["worktree", "branch", "scratchpad", "media"]
    failed, freed = 0, 0
    for i in ids:
        if i not in items:
            failed += 1
            print("REFUSED %s: no longer eligible, scan again" % i)
    for item in sorted((items[i] for i in set(ids) if i in items), key=lambda i: order.index(i["kind"])):
        try:
            print("OK      %s %s: %s" % (item["kind"], item["target"], delete(scan, item)), flush=True)
            freed += item["size"]
        except (Fatal, OSError) as e:
            failed += 1
            print("FAILED  %s %s: %s" % (item["kind"], item["target"], e), flush=True)
    print("Freed %s." % human(freed))
    return 1 if failed else 0


# ---------------------------------------------------------------- hook

def hook():
    """Tell Claude, at session start, which finished work still has a branch or worktree here."""
    try:
        event = json.load(sys.stdin)
        repo = Repo(event.get("cwd") or os.getcwd())
        if all(is_protected(b, None) for b in repo.branches):
            return
        hub = GitHub(repo, pages=1)
        since = (datetime.datetime.now(datetime.timezone.utc)
                 - datetime.timedelta(days=HOOK_WINDOW_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
        hub.merged = [p for p in hub.merged if p["mergedAt"] >= since]
        found = {}
        for name, sha in repo.branches.items():
            if not is_protected(name, hub.default) and name not in hub.open:
                pr, gap = match_pr(repo, hub, name, sha, online=False)
                if pr and gap == (0, 0):
                    found[name] = pr
        hub.resolve_issues(list({p["number"]: p for p in found.values()}.values()))
        numbers = sorted({p["number"] for p in found.values() if issue_verdict(p)[0] == "ready"})
    except Exception:  # a reminder must never get in the way of a session
        return
    if not numbers:
        return
    prs = ", ".join("#%d" % n for n in numbers[:8]) + (" and %d more" % (len(numbers) - 8) if len(numbers) > 8 else "")
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext":
        "clean-session: PR %s merged with the issue closed, but the local branch or worktree is still here. "
        "Handle the user's request first, then run the clean-session skill: it scans and asks once before "
        "deleting anything." % prs}}))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("scan")
    p.add_argument("--pr", type=int, action="append", default=[])
    p.add_argument("--branch", action="append", default=[])
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("clean")
    p.add_argument("ids", nargs="+", metavar="ID")
    sub.add_parser("hook")
    args = parser.parse_args()
    if args.command == "hook":
        hook()
        return 0
    try:
        if args.command == "clean":
            return clean(os.getcwd(), args.ids)
        scan = Scan(os.getcwd(), args.pr, args.branch)
        if args.json:
            print(json.dumps({"repository": scan.repo.root, "items": scan.items, "kept": scan.kept}, indent=2))
        else:
            print(render(scan))
        return 0
    except Fatal as e:
        print("error: %s" % e, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
