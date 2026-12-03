"""hermes fetch github (hermes-github.timer, hourly; "Check now" on the Delivery page): watch `main` of each allowlisted
repository and send Zeus a deploy request when it moves (docs/design.md §4, docs/fetch-github.md, issue #10).

Hermes carries requests, never code. Each run asks `git ls-remote <url> refs/heads/main` once per repository: a few
hundred bytes, no clone, no fetch, and nothing is written when nothing moved. Only when main moved does it ask the
GitHub REST API, anonymously: the compare from the commit it saw last (which way main moved), the compare from what Zeus
has deployed (the subject, the changelog lines and VERSION; the same call when the two are the same commit), VERSION
when it did not change, the check runs. The request is one small JSON message, `<name>-<sha7>.json`, staged on the
deploy-request route and put through the door, so Janus checks it before it lands in Zeus's requests/. Its `previous`
is what Zeus has deployed (his state/<owner>--<name>.json, as `zeus request` reads it), so Zeus's file count and his
"changes the realm's own rules" badge cover every commit not approved yet. Zeus treats it as a hint: he fetches main
from his own allowlist and checks the commit is on it before anything else.
- The first look at a repository records its commit and sends nothing, so installing this floods nothing.
- main moving backwards (a force-push to an older commit) is a warning, never a request. When GitHub cannot say which
  way main moved (the rate limit, no network), nothing is sent and the state stays, so the next run asks again.
- A private repository is watched only with Hermes's own read-only deploy key (fetch.github "keys"); its request
  carries only the commits, because the anonymous API cannot see it. Without a key it is skipped with one line.
- While the route is closed (enabled: false) the requests are kept in the state file for the Delivery page; when it
  opens, a kept request goes only if its commit is still main's tip, with `seen` set to that moment. A request Janus
  could not check yet (held) gets the same check on every run, and is set aside when it no longer holds.
- One repository's trouble (an odd value from GitHub, a failure) is said and counted; the others go on."""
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
ZEUS_DATA = "~/.local/share/zeus"                # or $ZEUS_DATA: state/<owner>--<name>.json says what Zeus deployed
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
# Control characters (C0, DEL, C1), zero-width and direction marks, line and paragraph separators, bidi embeddings,
# overrides and isolates, the word joiner and the byte-order mark: text that could hide or reorder what a card says.
INVISIBLE = re.compile("[\x00-\x1f\x7f-\x9f​-‏ -‮⁠-⁩﻿]+")
# What git says when GitHub wants a login: the repository is private (or not there). Without a key that is a skip.
LOGIN = ("could not read username", "terminal prompts disabled", "authentication failed", "not found")
FAILED = ("failure", "timed_out", "cancelled", "action_required", "startup_failure")
GONE = (404, 422)                                # the compare: GitHub no longer has a commit, or no common history
REFRESH = 24 * 3600                              # a held request older than this goes again as a fresh copy (Zeus: 72 h)
SENDER = {"via": "fetch", "fetch": NAME, "key": None, "node": None, "user": None}


class Skip(Exception):
    """This repository is not looked at on purpose (private without a key, a staged-pack repository ...)."""


class Problem(Exception):
    """This repository could not be looked at (GitHub unreachable, git missing, a key GitHub refused)."""


class Retry(Exception):
    """main moved, but GitHub could not say how (the rate limit, no network): nothing is sent, the state stays."""


class ApiError(Exception):
    def __init__(self, text, code=None):
        super().__init__(text)
        self.code = code


def clip(text, most):
    """Text for a message: never a lone surrogate (it could not be written as UTF-8), invisible and control characters
    become one space, and it is cut to `most` characters with an ellipsis."""
    s = str(text or "").encode("utf-8", "replace").decode("utf-8")
    s = INVISIBLE.sub(" ", s).strip()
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
                                % clip(kind, 40)))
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


def zeus_deployed(repo, env):
    """The commit Zeus has deployed of the repository: `deployed.sha` in his state/<owner>--<name>.json (Zeus's
    docs/contract.md §4a), read as `zeus request` reads it. None before his first deploy or when the file can't be read."""
    path = Path(os.path.expanduser(env.get("ZEUS_DATA") or ZEUS_DATA)) / "state" / (repo.replace("/", "--") + ".json")
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    deployed = doc.get("deployed") if isinstance(doc, dict) else None
    sha = deployed.get("sha") if isinstance(deployed, dict) else None
    return sha if isinstance(sha, str) and SHA.match(sha) else None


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
    """The GitHub REST API without a token. It counts its calls, and after GitHub refuses one for a rate limit (the
    hourly one, or the secondary one that says Retry-After) it asks nothing more this run."""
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
            headers = e.headers or {}
            if e.code == 429 or (e.code == 403 and (headers.get("X-RateLimit-Remaining") == "0" or headers.get("Retry-After"))):
                try:
                    until = " until %s" % datetime.fromtimestamp(int(headers.get("X-RateLimit-Reset"))).astimezone().strftime("%H:%M")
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


def compare(api, repo, base, sha, known=False):
    """The compare base...sha, or None when GitHub no longer has base or the two share no history (a force-push).
    A 404 can also mean the API has not caught up with the push that ls-remote already sees, so unless `sha` is known
    to GitHub already, one more call asks for the commit itself: GitHub not knowing it yet is Retry, not a force-push.
    Raises Retry when GitHub could not answer (the rate limit, no network, its own error)."""
    try:
        return api.json("/repos/%s/compare/%s...%s" % (repo, base, sha))
    except ApiError as e:
        if e.code not in GONE:
            raise Retry("GitHub could not compare %s...%s (%s)" % (base[:7], sha[:7], e))
    if not known:
        try:
            api.get("/repos/%s/commits/%s" % (repo, sha), accept="application/vnd.github.sha")   # the sha alone, as text
        except ApiError as e:
            if e.code in GONE:
                raise Retry("GitHub does not know %s yet" % sha[:7])
            raise Retry("GitHub could not say whether it knows %s (%s)" % (sha[:7], e))
    return None


def details(api, w, seen, base, sha):
    """What Zeus shows about the new commit -> (info, way, problems).
    - way: the compare seen...sha says how main moved since Hermes last looked: ahead, behind, diverged, or gone (GitHub
      no longer has `seen`: a force-push). It must answer; when GitHub can't, Retry (nothing is sent, the state stays).
      "older" when main is behind what Zeus deployed (a force-push back past his deploy): no request either.
    - info: the subject, the changelog bullets and VERSION from the compare base...sha, base being what Zeus has
      deployed (one call when base is seen); VERSION itself when it did not change; the check runs. A VERSION or check
      call that fails only leaves its field out and adds a problem."""
    info, problems = {}, []
    doc = compare(api, w.repo, seen, sha)
    way = doc.get("status") if doc is not None else "gone"
    if way == "behind":
        return info, way, problems                   # no request, so no more calls
    if base != seen:
        since = compare(api, w.repo, base, sha, known=True)   # GitHub knows sha by now: the call above said so
        if since is not None and since.get("status") == "behind":
            return info, "older", problems
        doc = since or doc                           # Zeus's commit gone from GitHub: what changed since `seen`
    doc = doc or {}
    head = next((c for c in doc.get("commits") or [] if isinstance(c, dict) and c.get("sha") == sha), None)
    if head and isinstance(head.get("commit"), dict):
        info["subject"] = subject(head["commit"].get("message"))
    files = [f for f in doc.get("files") or [] if isinstance(f, dict)]
    info["changelog"] = changelog(added(files, "CHANGELOG.md"))
    ver = next((l.strip() for l in added(files, "VERSION") if l.strip()), None)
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
    """Atomically, and on the disk before the rename: a power cut leaves the old file or the new one, never an empty one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(doc, ensure_ascii=False, indent=1) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


# ---------- a run ----------
def run(env=None, out=None):
    """hermes fetch github: look at main of every watched repository; a new commit becomes one deploy request through
    the door. Exit 0 when every repository was looked at (or skipped on purpose) and every request went through;
    1 when one could not be looked at (or GitHub could not say how main moved), a request did not go through, or
    Hermes itself failed."""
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


def look_at(w, last, api, env, say, warn):
    """One repository: -> (sha, message or None, the new state entry or None). Raises Skip, Problem or Retry; the
    caller keeps the repository's state as it was on any exception."""
    sha = ls_remote(w, env)
    seen = last.get("sha") if isinstance(last, dict) and SHA.match(str(last.get("sha"))) else None
    if seen == sha:
        return sha, None, None                           # quiet: nothing is asked, nothing is written
    entry = {"sha": sha, "since": log.now()}
    if seen is None:
        say("%s: first look, main is %s; recorded (a first look sends nothing)" % (w.repo, sha[:7]))
        return sha, None, entry
    deployed = zeus_deployed(w.repo, env)
    if deployed == sha:
        say("%s: main is %s, which Zeus has deployed already; no request" % (w.repo, sha[:7]))
        return sha, None, entry
    base = deployed or seen                              # what Zeus shows is everything since what he deployed
    info, way, problems = ({}, None, []) if w.private else details(api, w, seen, base, sha)
    for p in problems:
        say("%s: no details from %s; the request goes without them" % (w.repo, p))
    if way == "behind":
        warn("warning: %s: main moved back from %s to %s (a force-push?); no deploy request" % (w.repo, seen[:7], sha[:7]))
        return sha, None, entry
    if way == "older":
        warn("warning: %s: main is %s, older than %s that Zeus deployed (a force-push?); no deploy request"
             % (w.repo, sha[:7], base[:7]))
        return sha, None, entry
    if way in ("diverged", "gone"):
        warn("warning: %s: main was rewritten (%s is not after %s; a force-push?); Zeus checks the commit is on main "
             "before anything else" % (w.repo, sha[:7], seen[:7]))
    msg = request(w.repo, base, sha, info, log.now())
    what = (sha[:7], msg.get("version"), "(%s)" % msg["subject"] if msg.get("subject") else None)
    say("%s: new on main: %s" % (w.repo, " ".join(x for x in what if x)))
    return sha, msg, entry


def stale(seen):
    """True when `seen` is over REFRESH old, or not a time at all."""
    try:
        return time.time() - datetime.fromisoformat(str(seen)).timestamp() > REFRESH
    except (TypeError, ValueError, OverflowError, OSError):
        return True


def set_aside(item, why):
    """As `hermes discard` does: the held arrival moves to the dated set-aside folder (never deleted), and the log says
    why. Raises door.DoorError when it cannot be moved (the door took it meanwhile)."""
    aside = Path(os.path.expanduser(door.SET_ASIDE)) / time.strftime(".set-aside-%Y%m%d-%H%M%S") / item["id"]
    door.move(Path(item["path"]), aside)
    meta = door.read_meta(aside) or {"id": item["id"], "route": item["route"], "name": item["name"]}
    log.write(door.entry(meta, "discarded", to=config.short(aside), reasons=["Set aside by hermes fetch github: %s." % why]))


def held_requests(cfg, route, tips, going, env, say, warn):
    """Requests on the route that Janus could not check yet (held) get the same re-check as kept ones, before anything
    new is staged. One goes through the door again only while its commit is still main's tip, Zeus has not deployed it
    and no other request of its repository goes this run (`going`, which it joins); otherwise it is set aside, never
    deleted. One whose `seen` is over a day old, or whose `previous` is no longer what Zeus deployed, is set aside for a
    fresh copy (Zeus's 72 hours count from `seen`); a recent one goes again as it is, so the path unit can't take it
    first. A repository not looked at this run keeps its held request for the next.
    -> ({id: name} to put through the door again, fresh copies to stage)"""
    again, fresh, moved = {}, [], False
    for item in log.items(cfg, "held"):
        if item["route"] != route.id:
            continue
        msg = log.read_json(Path(item["path"]) / "data")
        if not (isinstance(msg, dict) and msg.get("type") == "deploy-request" and isinstance(msg.get("repo"), str)):
            again[item["id"]] = item["name"]           # not a request Hermes can read: Janus judges it
            continue
        repo, sha = msg["repo"], msg.get("sha")
        if repo not in tips:
            continue                                   # not looked at this run: it waits for the next one
        deployed = zeus_deployed(repo, env)
        why = ("another request of %s goes this run" % repo if repo in going else
               "it is no longer main's tip" if tips[repo] != sha else
               "Zeus deployed it" if deployed == sha else None)
        previous = deployed or msg.get("previous")
        if why is None and previous == msg.get("previous") and not stale(msg.get("seen")):
            going.add(repo)
            again[item["id"]] = item["name"]
            continue
        try:
            set_aside(item, why or "a fresh copy goes instead")
            moved = True
        except door.DoorError as e:
            warn("warning: %s: the held request for %s could not be set aside: %s" % (repo, str(sha)[:7], e))
            continue
        if why:
            say("%s: the held request for %s is set aside: %s" % (repo, str(sha)[:7], why))
        else:
            going.add(repo)
            fresh.append(dict(msg, previous=previous, seen=log.now()))
            say("%s: the held request for %s goes again as a fresh copy (seen now, previous what Zeus deployed)"
                % (repo, str(sha)[:7]))
    if moved:
        log.update_alert(cfg)
    return again, fresh


def look(cfg, route, watches, path, env, out):
    def say(text):
        print("hermes fetch github: " + text, file=out)

    def warn(text):
        print("hermes fetch github: " + text, file=sys.stderr)

    state = read_state(path)
    api = Api(env)
    failures, new, changed, tips = 0, [], False, {}
    for w in watches:
        if w.skip:
            say("%s: skipped: %s" % (w.repo, w.skip))
            continue
        try:
            sha, msg, entry = look_at(w, state["repos"].get(w.repo), api, env, say, warn)
        except Skip as e:
            say("%s: skipped: %s" % (w.repo, e))
            continue
        except Retry as e:
            warn("%s: main moved, but %s; nothing is sent, the next run asks again" % (w.repo, e))
            failures += 1
            continue
        except Problem as e:
            warn("%s: %s" % (w.repo, e))
            failures += 1
            continue
        except Exception as e:                           # one repository's trouble never stops the others
            log.error(e, "fetch")
            warn("%s: unexpected error (see %s/fetch-errors.log); its state is kept" % (w.repo, config.short(log.log_dir())))
            failures += 1
            continue
        tips[w.repo] = sha
        if entry is not None:
            state["repos"][w.repo] = entry
            changed = True
        if msg is not None:
            new.append(msg)
    looked = len(tips)

    kept = dict(state.get("kept") or {})
    ids, again, bad = {}, {}, 0
    if not route.enabled:
        for msg in new:
            kept[msg["repo"]] = msg                      # the newest per repository; the Delivery page lists them
            say("%s: route %s is closed, so the request is kept for the Delivery page" % (msg["repo"], route.id))
        state["kept"] = kept
    else:
        going = {n["repo"] for n in new}
        outgoing = list(new)
        for repo, msg in sorted(kept.items()):
            if repo in going:
                del kept[repo]                           # a newer request replaces it
            elif repo not in tips:
                continue                                 # not looked at this run: it waits for the next one
            elif tips[repo] != msg.get("sha") or zeus_deployed(repo, env) == msg.get("sha"):
                del kept[repo]
                say("%s: the kept request for %s is dropped: it is no longer main's tip, or Zeus deployed it"
                    % (repo, str(msg.get("sha"))[:7]))
            else:
                del kept[repo]
                going.add(repo)
                outgoing.append(dict(msg, previous=zeus_deployed(repo, env) or msg.get("previous"), seen=log.now()))
        again, fresh = held_requests(cfg, route, tips, going, env, say, warn)   # before staging: the stale ones leave first
        outgoing += fresh
        for msg in outgoing:
            name = file_name(msg)
            ids[send.stage_arrival(route, name, data=encode(msg), sender=dict(SENDER), message={"type": "deploy-request"})] = name
        if kept != (state.get("kept") or {}):
            state["kept"] = kept
            changed = True
    if changed:
        write_state(path, state)       # after staging: a crash in between sends a request twice, never loses one
    if ids or again:                   # a held request still worth sending goes through the door again
        door.run(env, out, only=set(ids) | set(again), cfg=cfg, quiet=True)
        bad = send.report(cfg, {**again, **ids}, out)
    n = sum(1 for w in watches if not w.skip)
    summary = "%d repositor%s looked at, %s" % (looked, "y" if looked == 1 else "ies",
                                                 "%d new on main" % len(new) if new else "nothing new on main")
    if api.calls:
        summary += ", %d GitHub API call%s" % (api.calls, "" if api.calls == 1 else "s")
    if failures:
        summary += "; %d of %d could not be looked at" % (failures, n)
    say(summary)
    return 1 if failures or bad else 0
