# Watching `main`: `hermes fetch github`

Design §4 (`hermes-github`), issue #10. When a commit lands on `main` of a repository Zeus deploys, Hermes tells Zeus with one small **deploy-request** message, so the Throne shows it without anyone pressing Re-check. Hermes carries the request, never the code: Zeus fetches `main` from his own allowlist and checks the commit is on it before anything else, and nothing deploys without the owner's yes.

```
hermes-github.timer (hourly, Persistent) ─▶ hermes fetch github
   per repository: git ls-remote https://github.com/<owner>/<name>.git refs/heads/main     (no clone, no fetch)
   same commit as last time ─▶ nothing (no API call, nothing written)
   first look ─▶ the commit is recorded, nothing is sent
   main moved ─▶ GitHub REST API, anonymous: compare, VERSION, check runs ─▶ <name>-<sha7>.json
                 ─▶ <stage>/in/ ─▶ the door: janus check ─▶ ~/.local/share/zeus/requests/ ─▶ zeus-queue.path ─▶ Throne
   main moved back (force-push) ─▶ a warning, no request
```

## Settings: `fetch.github` in `routes.json`
```json
"github": { "job": "hermes-github", "route": "deploy-request",
            "keys": { "you/realm": "~/.config/hermes/keys/realm" } }
```
| Setting | Meaning |
|---|---|
| `route` | the route the requests take: `deploy-request`, whose `to` is Zeus's `~/.local/share/zeus/requests/` |
| `repos` | optional: the repositories to watch, as `owner/name`. **Left out, Hermes watches Zeus's allowlist** (`~/.config/zeus/repos.json`, or `$ZEUS_CONFIG`): every repository of kind `git` there. A `staged-pack` repository is skipped (Zeus takes its deploys only from a pack staged on the server), and so is anything that is not `owner/name` |
| `keys` | optional: Hermes's own **read-only deploy key** for a private repository, by `owner/name`. Zeus's keys and ssh aliases are never used |

The address is always made from `owner/name`: `https://github.com/<owner>/<name>.git`, anonymous, or `git@github.com:<owner>/<name>.git` with the key alone (`ssh -i <key> -o IdentitiesOnly=yes -o BatchMode=yes`). No url, command or branch is ever taken from a config; the branch is `main`, fixed in code.

**Private repositories.** One that Zeus's allowlist marks `"private": true` is skipped with one line until `keys` names a key that exists. A repository in `repos` that GitHub wants a login for (private, or not there) is skipped with one line too; it does not fail the run. With a key, Hermes watches it, but the anonymous API cannot see it, so its request carries only `repo`, `sha`, `previous` and `seen`, and Hermes cannot tell a backwards move from a forward one (Zeus still checks the commit is on `main`).

**While the route is closed** (`"enabled": false`), each new request is kept in the state file (`kept`, the newest per repository) for the Delivery page's "New on main" list. On the first run after the route opens, the kept requests are sent.

## The request
`<name>-<sha7>.json` (e.g. `argus-ui-3fa9c1b.json`), one JSON object, the fields of Zeus's `docs/contract.md` §1:
```json
{ "type": "deploy-request", "repo": "you/argus-ui", "sha": "<40 hex>", "previous": "<40 hex>",
  "subject": "Say why a plugin folder is left out (4.72.1) (#90)", "version": "4.72.1", "checks": "pending",
  "changelog": ["- **Say why a plugin folder is left out.** …"], "seen": "2026-12-02T21:05:12-07:00" }
```
- `previous` is the commit Hermes saw on `main` before (not necessarily what Zeus deployed).
- `subject` is the commit's first line; for a pull request's merge commit ("Merge pull request #90 from …") it is the pull request's title with its number. At most 200 characters.
- `version` is the commit's `VERSION` file: the line the compare shows it gained, otherwise the file itself.
- `checks` is the commit's GitHub check runs at the moment Hermes looked: `success`, `failure`, `pending` or `none` (nothing ran yet). A merge's tests often still run when Hermes looks, so `pending` is common; Zeus shows it as it was.
- `changelog` is the top-level bullets (`- …`) that `CHANGELOG.md` gained between `previous` and `sha`, at most 10, each at most 300 characters, as `zeus request` keeps them.
- The whole message stays under **4 KB**, the size Janus's `deploy-request` kind allows (Zeus takes up to 64 KB): changelog lines are dropped from the end until it fits. Control characters become spaces.
- A field the API could not give (no answer, the rate limit) is left out, with one line saying so; the request still goes.

It is staged like any arrival (`meta.json`: `"sender": { "via": "fetch", "fetch": "github" }`, `"message": { "type": "deploy-request" }`), so **Janus checks it at the door** (sender `fetch:github`, kind `deploy-request`, his `deploy-request-fields` shape check) and the log has one line for it, `from` `github`.

## What a run costs
| Run | git | GitHub REST API |
|---|---|---|
| nothing moved (most hours) | one `ls-remote` per repository, a few hundred bytes each | **0 calls**; nothing is written |
| a repository's `main` moved | the same | **2 or 3 calls** for it: the compare, `VERSION` (only when the compare does not show it), the check runs |
| `main` moved back | the same | 1 call (the compare), then a warning |

`ls-remote` is git over https, not the REST API, so it does not count against the API's limit. GitHub allows 60 anonymous API calls an hour per address: with 4 repositories checked hourly the worst hour (all four moved) costs **12 calls**, and a quiet hour none. When GitHub refuses a call for the limit, Hermes asks nothing more that run and the requests go without details. Between runs nothing of Hermes runs.

## What it never does
- It never clones, fetches, checks out or stores a repository: `git ls-remote` lists one ref, and the API gives text Hermes copies a few lines of. The tests run a fake `git` that refuses anything but `ls-remote` and check every call.
- It never sends a token or a login: no credential helper, no prompt (`GIT_TERMINAL_PROMPT=0`), no `Authorization` header.
- It never sends a request on a first look (installing it floods nothing), never sends one when `main` moved backwards, and sends one request per move of `main`, however many commits the move holds.
- It never deploys and never decides: Janus checks the message, Zeus re-checks the commit, the owner approves.

## Exit status and lines
One line per repository that changed or was skipped, then `hermes fetch github: 4 repositories looked at, 1 new on main, 2 GitHub API calls`. Exit **0** when every repository was looked at (or skipped on purpose) and every request went through; **1** when one could not be looked at (GitHub unreachable, no `main`, a key GitHub refused), a request did not go through the door (quarantined, held), or Hermes itself failed (config, state file, disk). The state file is `~/.local/state/hermes/github.json` (`docs/files.md`); one run at a time (`github.lock` beside it).

## Install on {{SERVER}}
Each step needs the owner's yes. Nothing here changes the door, the other routes or Zeus.
1. **Hermes.** Build this version from the checkout (`bash scripts/build.sh`) and put `dist/hermes` in place of `~/.local/bin/hermes`, the old file set aside with a date. `hermes --version` says the new version.
2. **Janus's file** (from the private realm repo): `~/.config/janus/routes.json` needs the sender `"fetch:github": { "via": "fetch", "fetch": "github" }`, the kind `"deploy-request": { "ext": [".json"], "sniff": "json", "max_bytes": 4096, "shape": ["deploy-request-fields"] }` and the route `"deploy-request": { "from": ["fetch:github"], "kinds": ["deploy-request"] }` (all three are in Janus's `examples/routes.example.json`). `janus check-config` stays clean.
3. **Hermes's file** (from the private realm repo): the `deploy-request` route without `"enabled": false`, and `fetch.github` as above (leave `repos` out to watch Zeus's allowlist). `hermes check-config` has no errors and no warning that Janus's file doesn't mention `deploy-request`.
4. **The first look, by hand:** `hermes fetch github`. Every watched repository says `first look … recorded`; nothing is sent, and `~/.local/share/zeus/requests/` stays empty.
5. **The timer:** `cp units/hermes-github.service units/hermes-github.timer ~/.config/systemd/user/ && systemctl --user daemon-reload && systemctl --user enable --now hermes-github.timer`, then `systemctl --user list-timers hermes-github.timer` shows the next run. The service tells the door where Janus is (`HERMES_JANUS=%h/.local/bin/janus`), because a user unit's PATH has no `~/.local/bin`.
6. **The check:** after the next merge to `main`, within the hour (or at once: `systemctl --user start hermes-github.service`, or Check now on the Delivery page) `journalctl --user -u hermes-github` shows `new on main` and `<name>-<sha7>.json: delivered`, `hermes log` has the line, and the Throne shows the request.

To see the current `main` on the Throne right away instead of waiting for the next merge, Zeus's own `zeus request <owner/name>` makes the same request.

## Undo
- `systemctl --user disable --now hermes-github.timer`, move both unit files out of `~/.config/systemd/user/` into a dated set-aside folder, `systemctl --user daemon-reload`. Nothing else of Hermes changes.
- To stop requests but keep watching, set `"enabled": false` on the `deploy-request` route again: requests are then kept for the Delivery page instead.
- The state file `~/.local/state/hermes/github.json` can stay; set aside, the next run is a first look again (nothing sent).
- The old `hermes` file from step 1's set-aside goes back in place of `~/.local/bin/hermes`.
