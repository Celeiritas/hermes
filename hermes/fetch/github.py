"""hermes fetch github (hermes-github.timer, hourly; "Check now" on the Delivery page): watch `main` of each allowlisted
repository and send Zeus a deploy request when it moves (docs/design.md §4, docs/fetch-github.md, issue #10).

Hermes carries requests, never code. Each run asks `git ls-remote <url> refs/heads/main` once per repository: a few
hundred bytes, no clone, no fetch, and nothing is written when nothing moved. Only when main moved does it ask the
GitHub REST API, anonymously, for what Zeus shows (the subject, VERSION, the changelog lines added, the checks): two or
three calls per new commit. The request is one small JSON message, `<name>-<sha7>.json`, staged on the deploy-request
route and put through the door, so Janus checks it before it lands in Zeus's requests/. Zeus treats it as a hint: he
fetches main from his own allowlist and checks the commit is on it before anything else.
- The first look at a repository records its commit and sends nothing, so installing this floods nothing.
- main moving backwards (a force-push to an older commit) is a warning, never a request.
- A private repository is watched only with Hermes's own read-only deploy key (fetch.github "keys"); its request
  carries only the commits, because the anonymous API cannot see it. Without a key it is skipped with one line.
- While the route is closed (enabled: false) the requests are kept in the state file for the Delivery page."""
import fcntl
import http.client
import json
import os
import re
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

from hermes import config, door, log, send, version

NAME = "github"                                  # the fetch section in routes.json; Janus's sender is fetch:github
BRANCH = "main"                                  # fixed in code, as in Zeus
STATE = "~/.local/state/hermes/github.json"      # the last commit seen on main, per repository
ZEUS_CONFIG = "~/.config/zeus/repos.json"        # or $ZEUS_CONFIG: Zeus's allowlist, read when fetch.github has no "repos"
GIT = "git"                                      # or $HERMES_GIT (tests)
API = "https://api.github.com"                   # or $HERMES_GITHUB_API (tests)
LS_TIMEOUT = 60                                  # seconds for one git ls-remote
API_TIMEOUT = 20                                 # seconds for one API call
API_MAX = 16 * 1024 * 1024                       # the most of one API answer Hermes reads
MESSAGE_MAX = 4096                               # Janus's deploy-request kind takes 4 KB at most (Zeus takes 64 KB)
CHANGELOG_LINES = 10                             # as many bullet lines as `zeus request` keeps
LINE_MAX = 300
SUBJECT_MAX = 200
VERSION_MAX = 40
SHA = re.compile(r"^[0-9a-f]{40}$")
MERGE = re.compile(r"^Merge pull request (#\d+) from \S+$")
CONTROL = re.compile(r"[\x00-\x1f\x7f]+")
# What git says when GitHub wants a login: the repository is private (or not there). Without a key that is a skip.
LOGIN = ("could not read username", "terminal prompts disabled", "authentication failed", "not found")
FAILED = ("failure", "timed_out", "cancelled", "action_required", "startup_failure")
SENDER = {"via": "fetch", "fetch": NAME, "key": None, "node": None, "user": None}


class Skip(Exception):
    """This repository is not looked at on purpose (private without a key, a staged-pack repository ...)."""


class Problem(Exception):
    """This repository could not be looked at (GitHub unreachable, git missing, a key GitHub refused)."""


class ApiError(Exception):
    def __init__(self, text, code=None):
        super().__init__(text)
        self.code = code


def clip(text, most):
    """Text for a message: control characters become one space, and it is cut to `most` characters with an ellipsis."""
    s = CONTROL.sub(" ", str(text or "")).strip()
    return s if len(s) <= most else s[:most - 1].rstrip() + "…"


# ---------- what to watch ----------
class Watch:
    """One repository to look at: owner/name, Hermes's own read-only key when it is private, or why it is skipped."""
    def __init__(self, repo, key=None, private=False, skip=None):
        self.repo, self.key, self.skip = repo, key, skip
        self.private = private or key is not None
        self.name = repo.split("/")[-1]

    @property
    def url(self):
        """Made here from owner/name, never taken from a config: always github.com, https or (with a key) ssh."""
        return ("git@github.com:%s.git" if self.key is not None else "https://github.com/%s.git") % self.repo


def watch_list(job, env):
    """The repositories to watch -> (watches, problem). fetch.github "repos" when it is there, else every git
    repository in Zeus's allowlist (Zeus refuses a request for anything else, and takes a staged-pack repository's
    deploys only from a staged pack). A private one needs Hermes's own key under fetch.github "keys"."""
    keys = {k: Path(os.path.expanduser(v)) for k, v in (job.get("keys") or {}).items()}
    private = set()
    if "repos" in job:
        entries = [(r, None) for r in job["repos"]]
    else:
        path = Path(os.path.expanduser(env.get("ZEUS_CONFIG") or ZEUS_CONFIG))
        try:
            repos = json.loads(path.read_text(encoding="utf-8"))["repos"]
            if not isinstance(repos, dict):
                raise TypeError
        except OSError as e:
            why = e.strerror or str(e)
        except ValueError:
            why = "not valid JSON"
        except (KeyError, TypeError):
            why = 'it has no "repos" object'
        else:
            why = None
        if why:
            return [], ('fetch.github lists no "repos", and Zeus\'s allowlist %s cannot be read (%s). Fix that file, '
                        'or list the repositories under fetch.github "repos" in routes.json.' % (config.short(path), why))
        entries = []
        for key, raw in repos.items():
            raw = raw if isinstance(raw, dict) else {}
            kind = raw.get("kind", "git")
            if not config.REPO.match(str(key)):
                entries.append((str(key), "not owner/name in Zeus's allowlist"))
            elif kind != "git":
                entries.append((key, "a %s repository: Zeus takes its deploys only from a pack staged on the server"
                                % kind))
            else:
                entries.append((key, None))
                if raw.get("private") is True:
                    private.add(key)
    watches = []
    for repo, why in entries:
        key = keys.get(repo)
        if why is None and key is None and repo in private:
            why = 'private, and fetch.github "keys" holds no read-only key of Hermes\'s for it'
        elif why is None and key is not None and not key.is_file():
            why = "its key %s is missing" % config.short(key)
        watches.append(Watch(repo, key, repo in private, why))
    return watches, None


# ---------- git: one ls-remote per repository ----------
def git_env(w, env):
    """No prompt, no helper and no stored login: anonymous over https, or Hermes's own key alone over ssh."""
    e = {k: v for k, v in env.items() if k not in ("GIT_ASKPASS", "SSH_ASKPASS", "GIT_SSH", "GIT_SSH_COMMAND", "GIT_DIR")}
    e.update(GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    if w.key is not None:
        e["GIT_SSH_COMMAND"] = "ssh -i %s -o IdentitiesOnly=yes -o BatchMode=yes" % shlex.quote(str(w.key))
    return e


def ls_remote(w, env):
    """The commit main points to. One `git ls-remote <url> refs/heads/main`: it lists that one ref and nothing else,
    so nothing of the repository is fetched, written or run. Raises Skip or Problem."""
    cmd = [env.get("HERMES_GIT") or GIT, "-c", "credential.helper=", "ls-remote", w.url, "refs/heads/" + BRANCH]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=LS_TIMEOUT, env=git_env(w, env), cwd="/")
    except FileNotFoundError:
        raise Problem("git is not installed")
    except subprocess.TimeoutExpired:
        raise Problem("git ls-remote gave no answer in %d s" % LS_TIMEOUT)
    except OSError as e:
        raise Problem("git ls-remote could not run: %s" % e)
    err = (r.stderr or "").strip()
    if r.returncode != 0:
        if w.key is None and any(s in err.lower() for s in LOGIN):
            raise Skip('GitHub wants a login for it, so it is private (or not there); give Hermes a read-only key for '
                       'it under fetch.github "keys" to watch it')
        raise Problem("git ls-remote failed (exit %d): %s" % (r.returncode, clip(err.splitlines()[-1] if err else "no output", 200)))
    for line in r.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == "refs/heads/" + BRANCH and SHA.match(parts[0]):
            return parts[0]
    raise Problem("it has no %s branch" % BRANCH)


# ---------- the GitHub REST API, anonymous ----------
class Api:
    """The GitHub REST API without a token. It counts its calls, and after GitHub refuses one for the rate limit it
    asks nothing more this run."""
    def __init__(self, env):
        self.base = (env.get("HERMES_GITHUB_API") or API).rstrip("/")
        self.calls = 0
        self.stopped = None

    def get(self, path, accept="application/vnd.github+json"):
        if self.stopped:
            raise ApiError(self.stopped)
        req = urllib.request.Request(self.base + path, headers={
            "Accept": accept, "User-Agent": "hermes/" + version(), "X-GitHub-Api-Version": "2022-11-28"})
        self.calls += 1
        try:
            with urllib.request.urlopen(req, timeout=API_TIMEOUT) as r:
                body = r.read(API_MAX + 1)
        except urllib.error.HTTPError as e:
            if e.code == 429 or (e.code == 403 and (e.headers or {}).get("X-RateLimit-Remaining") == "0"):
                reset = (e.headers or {}).get("X-RateLimit-Reset")
                try:
                    until = " until %s" % datetime.fromtimestamp(int(reset)).astimezone().strftime("%H:%M")
                except (TypeError, ValueError, OverflowError, OSError):
                    until = ""
                self.stopped = "GitHub's anonymous limit is used up%s" % until
                raise ApiError(self.stopped, e.code)
            raise ApiError("GitHub answered %d" % e.code, e.code)
        except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as e:
            raise ApiError("GitHub could not be asked (%s)" % clip(getattr(e, "reason", None) or e, 120))
        if len(body) > API_MAX:
            raise ApiError("GitHub's answer is larger than %d MB" % (API_MAX // (1024 * 1024)))
        return body

    def json(self, path):
        try:
            doc = json.loads(self.get(path).decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise ApiError("GitHub's answer is not JSON")
        if not isinstance(doc, dict):
            raise ApiError("GitHub's answer is not a JSON object")
        return doc


def subject(message):
    """The commit's first line. A pull request's merge commit ("Merge pull request #90 from …") says nothing, so its
    first body line (the pull request's title) is used, with the number: "Say why … (#90)"."""
    lines = [l.strip() for l in str(message or "").splitlines()]
    first = lines[0] if lines else ""
    m = MERGE.match(first)
    body = next((l for l in lines[1:] if l), "")
    if m and body:
        first = "%s (%s)" % (body, m.group(1))
    return clip(first, SUBJECT_MAX)


def added(files, name):
    """The lines a file gained in the compare's patch, or [] when it did not change (or GitHub left a huge patch out)."""
    for f in files:
        if f.get("filename") == name and isinstance(f.get("patch"), str):
            return [l[1:] for l in f["patch"].splitlines() if l.startswith("+")]
    return []


def changelog(lines):
    """The bullet lines ("- …") among the lines CHANGELOG.md gained, at most CHANGELOG_LINES, as `zeus request` keeps."""
    return [clip(l.rstrip(), LINE_MAX) for l in lines if l.startswith("- ")][:CHANGELOG_LINES]


def checks(doc):
    """One word for the commit's check runs: failure, pending, success, or none when nothing ran (yet)."""
    runs = [r for r in doc.get("check_runs") or [] if isinstance(r, dict)]
    if not runs:
        return "none"
    if any(r.get("conclusion") in FAILED for r in runs):
        return "failure"
    if any(r.get("status") != "completed" for r in runs):
        return "pending"
    return "success"


def details(api, w, previous, sha):
    """What Zeus shows about the new commit -> (info, way, problems). Two or three calls: the compare previous...sha
    (which way main moved, the subject, the lines CHANGELOG.md and VERSION gained), VERSION itself when it did not
    change, and the check runs. way is ahead, behind, diverged, or None when the API could not say. A call that fails
    leaves its fields out and adds a problem; the request goes without them."""
    info, way, problems, version_lines = {}, None, [], []
    try:
        doc = api.json("/repos/%s/compare/%s...%s" % (w.repo, previous, sha))
        way = doc.get("status") if doc.get("status") in ("ahead", "behind", "diverged", "identical") else None
        head = next((c for c in doc.get("commits") or [] if isinstance(c, dict) and c.get("sha") == sha), None)
        if head:
            info["subject"] = subject((head.get("commit") or {}).get("message"))
        files = [f for f in doc.get("files") or [] if isinstance(f, dict)]
        info["changelog"] = changelog(added(files, "CHANGELOG.md"))
        version_lines = [l.strip() for l in added(files, "VERSION") if l.strip()]
    except ApiError as e:
        problems.append("the compare: %s" % e)
    if way == "behind":
        return info, way, problems                   # no request, so no more calls
    ver = version_lines[0] if version_lines else None
    if ver is None:
        try:
            text = api.get("/repos/%s/contents/VERSION?ref=%s" % (w.repo, sha), accept="application/vnd.github.raw+json")
            ver = next((l.strip() for l in text.decode("utf-8", "replace").splitlines() if l.strip()), None)
        except ApiError as e:
            if e.code != 404:                        # no VERSION file is no version, not a problem
                problems.append("VERSION: %s" % e)
    if ver:
        info["version"] = clip(ver, VERSION_MAX)
    try:
        info["checks"] = checks(api.json("/repos/%s/commits/%s/check-runs?per_page=100" % (w.repo, sha)))
    except ApiError as e:
        problems.append("the checks: %s" % e)
    return info, way, problems


# ---------- the message ----------
def encode(msg):
    return (json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8")


def request(repo, previous, sha, info, seen):
    """The deploy-request message (Zeus docs/contract.md §1, docs/files.md). It stays under Janus's 4 KB: changelog
    lines go from the end until it fits."""
    msg = {"type": "deploy-request", "repo": repo, "sha": sha, "previous": previous}
    for k in ("subject", "version", "checks"):
        if info.get(k):
            msg[k] = info[k]
    msg["changelog"] = list(info.get("changelog") or [])
    msg["seen"] = seen
    while len(encode(msg)) > MESSAGE_MAX and msg["changelog"]:
        msg["changelog"].pop()
    return msg


def file_name(msg):
    """<name>-<sha7>.json, the name Zeus expects in requests/."""
    return "%s-%s.json" % (msg["repo"].split("/")[-1], msg["sha"][:7])


# ---------- the state file ----------
def state_path():
    return Path(os.path.expanduser(STATE))


def fresh():
    return {"version": 1, "repos": {}, "kept": {}}


def read_state(path):
    """The last commit seen per repository, and the requests kept while the route is closed. A file that cannot be
    read as that is set aside (never deleted) and every repository gets a first look again, so nothing is sent."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return fresh()
    try:
        doc = json.loads(text)
        if not isinstance(doc, dict) or not isinstance(doc.get("repos"), dict) or not isinstance(doc.get("kept", {}), dict):
            raise ValueError
    except ValueError:
        aside = path.with_name(path.name + time.strftime(".set-aside-%Y%m%d-%H%M%S"))
        os.rename(path, aside)
        print("hermes fetch github: warning: %s could not be read; it is set aside as %s, and every repository gets a "
              "first look (nothing is sent)" % (config.short(path), aside.name), file=sys.stderr)
        return fresh()
    doc.setdefault("kept", {})
    return doc


def write_state(path, doc):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    os.replace(tmp, path)


# ---------- a run ----------
def run(env=None, out=None):
    """hermes fetch github: look at main of every watched repository; a new commit becomes one deploy request through
    the door. Exit 0 when every repository was looked at (or skipped on purpose) and every request went through;
    1 when one could not be looked at, a request did not go through, or Hermes itself failed."""
    env = os.environ if env is None else env
    out = out or sys.stdout
    try:
        cfg = door.load(env)
        job = cfg.fetch.get(NAME)
        if not isinstance(job, dict):
            raise door.DoorError('routes.json has no fetch.github; add "github": { "job": "hermes-github", "route": '
                                 '"deploy-request" } under "fetch" (docs/fetch-github.md)')
        route = cfg.routes[job["route"]]
        if route.outbound:
            raise door.DoorError("fetch.github's route %s goes out to a device; deploy requests go to a folder (Zeus's "
                                 "requests/)" % route.id)
        watches, problem = watch_list(job, env)
        if problem:
            raise door.DoorError(problem)
        path = state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        lock = open(path.with_name("github.lock"), "a")    # one run at a time: the timer and Check now never race
    except (door.DoorError, OSError) as e:
        print("hermes fetch github: %s" % e, file=sys.stderr)
        return 1
    try:
        with lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return look(cfg, route, watches, path, env, out)
    except Exception as e:                                   # Hermes's own failure: say so; the state was not advanced
        log.error(e, "fetch")
        print("hermes fetch github: unexpected error, see %s/fetch-errors.log" % config.short(log.log_dir()), file=sys.stderr)
        return 1


def look(cfg, route, watches, path, env, out):
    def say(text):
        print("hermes fetch github: " + text, file=out)

    def warn(text):
        print("hermes fetch github: " + text, file=sys.stderr)

    state = read_state(path)
    api = Api(env)
    failures, new, changed, looked = 0, [], False, 0
    for w in watches:
        if w.skip:
            say("%s: skipped: %s" % (w.repo, w.skip))
            continue
        try:
            sha = ls_remote(w, env)
        except Skip as e:
            say("%s: skipped: %s" % (w.repo, e))
            continue
        except Problem as e:
            warn("%s: %s" % (w.repo, e))
            failures += 1
            continue
        looked += 1
        last = state["repos"].get(w.repo)
        previous = last.get("sha") if isinstance(last, dict) and SHA.match(str(last.get("sha"))) else None
        if previous == sha:
            continue                                         # quiet: nothing is asked, nothing is written
        state["repos"][w.repo] = {"sha": sha, "since": log.now()}
        changed = True
        if previous is None:
            say("%s: first look, main is %s; recorded (a first look sends nothing)" % (w.repo, sha[:7]))
            continue
        info, way, problems = ({}, None, []) if w.private else details(api, w, previous, sha)
        for p in problems:
            say("%s: no details from %s; the request goes without them" % (w.repo, p))
        if way == "behind":
            warn("warning: %s: main moved back from %s to %s (a force-push?); no deploy request" % (w.repo, previous[:7], sha[:7]))
            continue
        if way == "diverged":
            warn("warning: %s: main was rewritten (%s is not after %s; a force-push?); Zeus checks the commit is on main "
                 "before anything else" % (w.repo, sha[:7], previous[:7]))
        msg = request(w.repo, previous, sha, info, log.now())
        what = (sha[:7], msg.get("version"), "(%s)" % msg["subject"] if msg.get("subject") else None)
        say("%s: new on main: %s" % (w.repo, " ".join(x for x in what if x)))
        new.append(msg)

    kept = dict(state.get("kept") or {})
    ids, bad = {}, 0
    if not route.enabled:
        for msg in new:
            kept[msg["repo"]] = msg                          # the newest per repository; the Delivery page lists them
            say("%s: route %s is closed, so the request is kept for the Delivery page" % (msg["repo"], route.id))
        state["kept"] = kept
    else:
        for msg in [m for r, m in sorted(kept.items()) if r not in {n["repo"] for n in new}] + new:
            name = file_name(msg)
            ids[send.stage_arrival(route, name, data=encode(msg), sender=dict(SENDER), message={"type": "deploy-request"})] = name
        if kept:
            state["kept"] = {}
            changed = True
    if changed:
        write_state(path, state)       # after staging: a crash in between sends a request twice, never loses one
    if ids:
        door.run(env, out, only=set(ids), cfg=cfg, quiet=True)
        bad = send.report(cfg, ids, out)
    n = sum(1 for w in watches if not w.skip)
    summary = "%d repositor%s looked at, %s" % (looked, "y" if looked == 1 else "ies",
                                                 "%d new on main" % len(new) if new else "nothing new on main")
    if api.calls:
        summary += ", %d GitHub API call%s" % (api.calls, "" if api.calls == 1 else "s")
    if failures:
        summary += "; %d of %d could not be looked at" % (failures, n)
    say(summary)
    return 1 if failures or bad else 0
