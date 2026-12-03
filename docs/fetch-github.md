# Watching `main`: `hermes fetch github`

Design §4 (`hermes-github`), issue #10. When a commit lands on `main` of a repository Zeus deploys, Hermes tells Zeus with one small **deploy-request** message, so the Throne shows it without anyone pressing Re-check. Hermes carries the request, never the code: Zeus fetches `main` from his own allowlist and checks the commit is on it before anything else, and nothing deploys without the owner's yes.

```
hermes-github.timer (hourly, Persistent) ─▶ hermes fetch github
   per repository: git ls-remote https://github.com/<owner>/<name>.git refs/heads/main     (no clone, no fetch)
   same commit as last time ─▶ nothing (no API call, nothing written)
   first look ─▶ the commit is recorded, nothing is sent
   already what Zeus deployed ─▶ recorded, nothing is sent
   main moved ─▶ GitHub REST API, anonymous: which way it moved, what changed since Zeus's deploy, VERSION, checks
                 ─▶ <name>-<sha7>.json ─▶ <stage>/in/ ─▶ the door: janus check
                 ─▶ ~/.local/share/zeus/requests/ ─▶ zeus-queue.path ─▶ Throne
   main moved back (force-push) ─▶ a warning, no request
   GitHub can't say which way it moved (rate limit, no network) ─▶ nothing sent, state kept, the next run asks again
```

## Settings: `fetch.github` in `routes.json`
```json
"github": { "job": "hermes-github", "route": "deploy-request",
            "keys": { "you/realm": "~/.config/hermes/keys/realm" } }
```
| Setting | Meaning |
|---|---|
| `route` | the route the requests take: `deploy-request`, whose `to` is Zeus's `~/.local/share/zeus/requests/` |
| `repos` | optional: the repositories to watch, as `owner/name`. **Left out, Hermes watches Zeus's allowlist** (`~/.config/zeus/repos.json`, or `$ZEUS_CONFIG`): every repository of kind `git` there. A `staged-pack` repository is skipped (Zeus takes its deploys only from a pack staged on the server), and so is anything that is not `owner/name`. An explicit list has no such filter: what Zeus doesn't allow, he refuses into his History |
| `keys` | optional: Hermes's own **read-only deploy key** for a private repository, by `owner/name`. Zeus's keys and ssh aliases are never used |

The address is always made from `owner/name`: `https://github.com/<owner>/<name>.git`, anonymous, or `git@github.com:<owner>/<name>.git` with the key alone (`ssh -i <key> -o IdentitiesOnly=yes -o BatchMode=yes`). No url, command or branch is ever taken from a config; the branch is `main`, fixed in code.

**Private repositories.** One that Zeus's allowlist marks `"private": true` is skipped with one line until `keys` names a key that exists. A repository in `repos` that GitHub wants a login for (private, or not there) is skipped with one line too; it does not fail the run. With a key, Hermes watches it, but the anonymous API cannot see it, so its request carries only `repo`, `sha`, `previous` and `seen`, and **Hermes cannot tell a backwards move from a forward one there**: such a move is sent as a request. Zeus still checks the commit is on `main`, and the owner approves every deploy.

**While the route is closed** (`"enabled": false`), each new request is kept in the state file (`kept`, the newest per repository) for the Delivery page's "New on main" list. On a run after the route opens, a kept request is sent only if its commit is still `main`'s tip and not what Zeus deployed (otherwise it is dropped with one line), with `previous` and `seen` set at that moment, so Zeus's 72-hour expiry counts from the send. A repository that could not be looked at keeps its kept request for the next run.

## The request
`<name>-<sha7>.json` (e.g. `argus-ui-3fa9c1b.json`), one JSON object, the fields of Zeus's `docs/contract.md` §1:
```json
{ "type": "deploy-request", "repo": "you/argus-ui", "sha": "<40 hex>", "previous": "<40 hex>",
  "subject": "Say why a plugin folder is left out (4.72.1) (#90)", "version": "4.72.1", "checks": "pending",
  "changelog": ["- **Say why a plugin folder is left out.** …"], "seen": "2026-12-02T21:05:12-07:00" }
```
- **`previous` is what Zeus has deployed**: `deployed.sha` in his `~/.local/share/zeus/state/<owner>--<name>.json` (`$ZEUS_DATA`; Zeus's contract §4a), read the way `zeus request` reads it. Zeus counts the changed files and raises "changes the realm's own rules" from `previous..sha`, so every commit not approved yet is covered, not only the last one. Before Zeus's first deploy of a repository (or when his file can't be read) it is the commit Hermes saw on `main` before.
- `subject` is the commit's first line; for a pull request's merge commit ("Merge pull request #90 from …") it is the pull request's title with its number. At most 200 characters.
- `version` is the commit's `VERSION` file: the line the compare shows it gained, otherwise the file itself.
- `checks` is the commit's GitHub check runs at the moment Hermes looked: `success`, `failure`, `pending` or `none` (nothing ran yet). A merge's tests often still run when Hermes looks, so `pending` is common; Zeus shows it as it was.
- `changelog` is the top-level bullets (`- …`) that `CHANGELOG.md` gained between `previous` and `sha`, at most 10, each at most 300 characters, as `zeus request` keeps them.
- The whole message stays under **4 KB**, the size Janus's `deploy-request` kind allows (Zeus takes up to 64 KB): changelog lines are dropped from the end until it fits. Control characters, zero-width and direction-changing characters become spaces, and a character that cannot be written as UTF-8 becomes `?`, so a pull request's title cannot hide or reorder what the Throne's card says.
- A `version` or `checks` that the API could not give is left out, with one line saying so; the request still goes. The compares are not optional: see "What a run costs".

It is staged like any arrival (`meta.json`: `"sender": { "via": "fetch", "fetch": "github" }`, `"message": { "type": "deploy-request" }`), so **Janus checks it at the door** (sender `fetch:github`, kind `deploy-request`, his `deploy-request-fields` shape check) and the log has one line for it, `from` `github`. A request Janus could not check yet (held) goes through the door again on every run.

## What a run costs
| Run | git | GitHub REST API |
|---|---|---|
| nothing moved (most hours) | one `ls-remote` per repository, a few hundred bytes each | **0 calls**; nothing is written |
| a repository's `main` moved | the same | **2 to 4 calls** for it: the compare from the commit Hermes saw last (which way `main` moved), the compare from what Zeus deployed (only when that is another commit), `VERSION` (only when the compare does not show it), the check runs |
| `main` moved back | the same | 1 call (the first compare), then a warning |
| `main` is what Zeus deployed | the same | 0 calls |

`ls-remote` is git over https, not the REST API, so it does not count against the API's limit. GitHub allows 60 anonymous API calls an hour per address: with 4 repositories checked hourly the worst hour (all four moved, none deployed since) costs **16 calls**, and a quiet hour none. Between runs nothing of Hermes runs.

**When a compare gets no answer** (the rate limit, GitHub's secondary limit, no network, an error on GitHub's side), Hermes cannot tell a new commit from a force-push back, so it **sends nothing for that repository and keeps its state**: the next run asks again, and this run exits 1 so Argus shows it. After a rate-limit refusal Hermes asks GitHub nothing more that run. When GitHub answers that it no longer has the old commit (404, or no shared history: a force-push), the request goes, with a warning that `main` was rewritten.

## What it never does
- It never clones, fetches, checks out or stores a repository: `git ls-remote` lists one ref, and the API gives text Hermes copies a few lines of. The tests run a fake `git` that refuses anything but `ls-remote` and check every call.
- It never sends a token or a login: no credential helper, no prompt (`GIT_TERMINAL_PROMPT=0`), no `Authorization` header.
- It never sends a request on a first look (installing it floods nothing), never sends one when `main` moved backwards or when it cannot tell which way it moved, and sends one request per move of `main`, however many commits the move holds.
- It never deploys and never decides: Janus checks the message, Zeus re-checks the commit, the owner approves.

## Exit status and lines
One line per repository that changed or was skipped, then `hermes fetch github: 4 repositories looked at, 1 new on main, 2 GitHub API calls`. Exit **0** when every repository was looked at (or skipped on purpose) and every request went through; **1** when one could not be looked at (GitHub unreachable, no `main`, a key GitHub refused, a compare with no answer, an odd value from GitHub), a request did not go through the door (quarantined, held), or Hermes itself failed (config, state file, disk). One repository's trouble is said and counted, its state stays as it was, and the others go on. The state file is `~/.local/state/hermes/github.json` (`docs/files.md`); one run at a time (`github.lock` beside it).

## Install on {{SERVER}}
Each step needs the owner's yes. Nothing here changes the door, the other routes or Zeus.

**Check first:**
- **Zeus is installed** and his queue is on: `systemctl --user is-active zeus-queue.path` says `active`, and `~/.local/share/zeus/requests/` exists (the `deploy-request` route's `to` must be a folder, or `hermes check-config` fails).
- **Janus is installed** as `~/.local/bin/janus`.
- **The door's unit.** `hermes fetch github` runs the door for its own requests and retries a held one on every run, so it does not need `hermes-door.path`. If `hermes-door.path` is installed, its `hermes-door.service` (and `hermes-taildrop.service`) should carry the line `hermes-github.service` has, `Environment=HERMES_JANUS=%h/.local/bin/janus`, because a user unit's PATH may have no `~/.local/bin` (`systemctl --user show-environment` shows it). Otherwise the path unit can reach a new request first, find no Janus and hold it until the next run.
- **A private repository** (optional; without this it is skipped every hour with one line): make Hermes's own key, `ssh-keygen -t ed25519 -N '' -C hermes-github -f ~/.config/hermes/keys/<name>`, keep it at mode 600, add `~/.config/hermes/keys/<name>.pub` on GitHub as a **deploy key of that repository with write access left off**, and make sure `github.com` is in `~/.ssh/known_hosts` with the fingerprints GitHub publishes (`BatchMode` refuses an unknown host). Then name it under `fetch.github.keys`.

**Steps:**
1. **Hermes.** Build this version from the checkout (`bash scripts/build.sh`) and put `dist/hermes` in place of `~/.local/bin/hermes`, the old file set aside with a date. `hermes --version` says the new version.
2. **Janus's file** (from the private realm repo): `~/.config/janus/routes.json` needs the sender `"fetch:github": { "via": "fetch", "fetch": "github" }`, the kind `"deploy-request": { "ext": [".json"], "sniff": "json", "max_bytes": 4096, "shape": ["deploy-request-fields"] }` and the route `"deploy-request": { "from": ["fetch:github"], "kinds": ["deploy-request"] }` (all three are in Janus's `examples/routes.example.json`). `janus check-config` stays clean.
3. **Hermes's file** (from the private realm repo): the `deploy-request` route without `"enabled": false`, and `fetch.github` as above (leave `repos` out to watch Zeus's allowlist). `hermes check-config` has no errors and no warning that Janus's file doesn't mention `deploy-request`.
4. **The first look, by hand:** `hermes fetch github`. Every watched repository says `first look … recorded`; nothing is sent, and `~/.local/share/zeus/requests/` stays empty.
5. **The timer**, from the Hermes checkout's folder: `cp units/hermes-github.service units/hermes-github.timer ~/.config/systemd/user/ && systemctl --user daemon-reload && systemctl --user enable --now hermes-github.timer`, then `systemctl --user list-timers hermes-github.timer` shows the next run. The service tells the door where Janus is (`HERMES_JANUS=%h/.local/bin/janus`).
6. **The check:** after the next merge to `main`, within the hour (or at once: `systemctl --user start hermes-github.service`, or Check now on the Delivery page) `journalctl --user -u hermes-github` shows `new on main` and `<name>-<sha7>.json: delivered`, `hermes log` has the line, and the Throne shows the request.

To see the current `main` on the Throne right away instead of waiting for the next merge, Zeus's own `zeus request <owner/name>` makes the same request.

## Undo
- `systemctl --user disable --now hermes-github.timer`, move both unit files out of `~/.config/systemd/user/` into a dated set-aside folder, `systemctl --user daemon-reload`, and `systemctl --user reset-failed hermes-github.service` so Argus forgets a last failed run. Nothing else of Hermes changes.
- Requests already waiting on the Throne stay until they expire (72 hours) or are declined there (Decline, or `zeus decline <id> --reason <word>`). Nothing deploys without an approval.
- To stop requests but keep watching, set `"enabled": false` on the `deploy-request` route again: requests are then kept for the Delivery page, and when it opens again only those still at `main`'s tip go, with a fresh `seen`.
- The state file `~/.local/state/hermes/github.json` can stay; set aside, the next run is a first look again (nothing sent).
- The old `hermes` file from step 1's set-aside goes back in place of `~/.local/bin/hermes`.
