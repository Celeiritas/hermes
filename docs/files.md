# Hermes's files

Everything Hermes writes, where, and in what shape. Paths are on {{SERVER}}; `<stage>` is a stage folder from `routes.json` (one per drive, e.g. `~/.local/share/hermes/stage`).

## The stage folders
| `<stage>/…` | What waits there | Leaves by |
|---|---|---|
| `incoming/<id>/` | a transfer in progress (`hermes receive`) | one rename into `in/` when it is complete, or into `failed/` |
| `in/<id>/` | a complete arrival waiting for the door | the door: every arrival leaves `in/` on every run |
| `delivered/<id>/` | `meta.json` + `verdict.json` of a delivered arrival (the file itself is at its destination) | Poseidon's cleanup later |
| `quarantine/<id>/` | `data` (mode 0400), `meta.json`, `verdict.json` | `hermes release <id> --reason <word>` or `hermes discard <id>` |
| `held/<id>/` | `data`, `meta.json`, `held.txt` (one line per try: why Janus gave no verdict) | the next door run, `hermes retry <id>`, or `hermes discard <id>` |
| `skipped/<id>/` | duplicates (Janus) and `conflict: skip` arrivals, with `verdict.json` | `hermes discard`, Poseidon |
| `replaced/<id>/<name>` | the older copy a `conflict: replace` delivery set aside | Poseidon |
| `failed/<id>/` | a transfer that went wrong in `receive` (`data` so far, `error.txt`), junk found in `in/`, or a Taildrop of a kind no route takes | `hermes discard`, Poseidon |
| `outbox/<id>/` | a passed outbound item whose device is asleep: `<prefix><name>` (Hermes's hardlink), `meta.json`, `verdict.json`, `tries.txt` | `hermes collect`, every run, until it is sent (→ `delivered/`) or `retry_hours` are up |
| `undelivered/<id>/` | an outbound item whose device stayed asleep for `retry_hours` | `hermes release` (another try), `hermes discard` |
| `incoming/taildrop/` | where `tailscale file get` puts the phones' files for a moment; empty between runs | `hermes collect`, at once |

`hermes discard <id>` moves a folder to `~/.local/share/hermes/.set-aside-YYYYMMDD-HHMMSS/<id>/`. **Nothing is ever deleted**: only renames into these folders or the dated set-aside.

## `meta.json` (written by `hermes receive`)
```json
{ "id": "20261020-141203-3fa9c1", "route": "lesson", "direction": "in",
  "name": "git-basics.json", "bytes": 18234, "sha256": "…",
  "sender": { "via": "ssh", "key": "{{PC}}", "node": "{{PC}}", "user": "<tailnet login>", "ip": "100.x.y.z" },
  "received": "2026-10-20T14:12:03-06:00", "hermes": "0.1.4" }
```
- `id` is `YYYYMMDD-HHMMSS-<6 hex>`, the arrival's folder name everywhere.
- `sender.node` and `sender.user` are `null` when `tailscale whois` failed, and `sender.whois_error` says why.
- `subpath` (optional, subpath routes only): a relative folder under the route's `to`, e.g. `"Some Show"`. Fetch jobs set it.
- Outbound items (`hermes send`, `hermes message` on a `taildrop:` route) have `"direction": "out"`, `"sender": { "via": "local", "user": "<who ran it>" }` and, for a file, `"source"`: the original's path. The phones' files have `"sender": { "via": "taildrop", "key": null, "node": null, "user": null }` (Tailscale doesn't say which of the owner's devices sent a Taildrop). Fetch jobs write `"via": "fetch"` with `"fetch": "<name>"`, the fetch's name in `routes.json` (`github`; Janus's sender `fetch:github`).
- Messages carry `"message": { "type": "note" | "link" | "magnet" | "deploy-request" }`; their `data` is the text as it will be delivered (a magnet URI in `<hash8>.magnet`, the note or link in a `.txt`), so Janus checks exactly what lands.

## The deploy-request message (written by `hermes fetch github`)
A new commit on `main` of a watched repository becomes one arrival on the `deploy-request` route, named `<name>-<sha7>.json`, whose `data` is one JSON object (the fields of Zeus's `docs/contract.md` §1; how each is found: `docs/fetch-github.md`):
```json
{ "type": "deploy-request", "repo": "you/argus-ui", "sha": "<40 hex>", "previous": "<40 hex>",
  "subject": "Say why a plugin folder is left out (4.72.1) (#90)", "version": "4.72.1", "checks": "pending",
  "changelog": ["- **Say why a plugin folder is left out.** …"], "seen": "2026-12-02T21:05:12-07:00" }
```
- `type`, `repo` (`owner/name`), `sha`, `previous`, `changelog` (a list, maybe empty) and `seen` are always there; `subject`, `version` and `checks` (`success`, `failure`, `pending`, `none`) only when the GitHub API gave them, so never for a private repository (the anonymous API cannot see one).
- `previous` is what Zeus has deployed (`deployed.sha` in his `~/.local/share/zeus/state/<owner>--<name>.json`, as `zeus request` reads it), so the files Zeus counts and his "changes the realm's own rules" badge cover every commit not approved yet; before Zeus's first deploy it is the commit Hermes saw on `main` before. `changelog` is what `CHANGELOG.md` gained between `previous` and `sha`.
- 4 KB at most (Janus's `deploy-request` kind); changelog lines go from the end until it fits.
- `meta.json` has `"sender": { "via": "fetch", "fetch": "github", "key": null, "node": null, "user": null }` and `"message": { "type": "deploy-request" }`; the log line's `from` is `github`.
- **Zeus treats it as a hint.** He fetches `main` of the repository from his own allowlist and checks the commit is on it before anything else; a repository not in his allowlist is refused and nothing is fetched.

## `~/.local/state/hermes/github.json` (`hermes fetch github`'s state)
```json
{ "version": 1, "repos": { "you/argus-ui": { "sha": "<40 hex>", "since": "2026-12-02T21:05:12-07:00" } },
  "kept": { "you/hermes": { "type": "deploy-request", "repo": "you/hermes", "…": "…" } } }
```
- `repos`: the commit last seen on `main` of each watched repository and when Hermes first saw it. A repository that is not there yet gets a first look: recorded, nothing sent.
- `kept`: the newest request per repository while the `deploy-request` route is closed (the Delivery page's "New on main"). On a run after the route opens, each is sent if its commit is still `main`'s tip and not what Zeus deployed, with a fresh `previous` and `seen`, and dropped otherwise; one whose repository could not be looked at that run waits. A held request on the route gets the same check (`docs/fetch-github.md`); the ones that fail it are set aside like `hermes discard` does, with a `discarded` log line saying why.
- A repository that could not be looked at (no answer from git, a compare GitHub did not answer, an odd value) keeps its entry as it was, so the next run asks again.
- Written only when something changed (a quiet run writes nothing), atomically (a temporary file, flushed to disk, then renamed), after the requests are staged: a crash in between sends a request twice, never loses one. A file that cannot be read is set aside as `github.json.set-aside-YYYYMMDD-HHMMSS` and every repository gets a first look. `github.lock` beside it keeps runs one at a time.

## `verdict.json` (Janus's answer, saved by the door)
```json
{ "verdict": "quarantine", "janus": "0.2.2", "sha256": "…", "kind": null,
  "checks": { "route": "ok", "kind": "fail", "shape": "ok", "integrity": "fail" },
  "reasons": ["The file's SHA-256 does not match what the sender declared.", ".exe files are never allowed on any route."],
  "notes": [], "ms": 12 }
```
`verdict` is `pass`, `quarantine` or `duplicate` (`docs/janus-contract.md`). The file is Janus's answer as it came: every reason (Janus runs every check, so there may be several), the `kind` it detected, and its `notes` (remarks that change nothing, such as `archive contents unchecked (.7z)`). A verdict from an older Janus has no `kind` and no `notes`; Hermes reads that as none. When Hermes itself quarantines (a name it refuses, a route that no longer exists), `janus` is `null` and `hermes` is Hermes's version. A release adds `"released": { "at": "…", "user": "<ssh user>", "reason": "<word>", "node": …, "login": …, "ip": … }`.

## The log: `~/.local/share/hermes/log/deliveries-YYYY-MM.jsonl`
One line per outcome, about 200 bytes; a new file every month.
```json
{ "t": "2026-10-20T14:12:04-06:00", "id": "20261020-141203-3fa9c1", "route": "lesson", "dir": "in",
  "from": "{{PC}}", "to": "~/.local/share/argus-ui/inbox/git-basics.json", "name": "git-basics.json",
  "bytes": 18234, "verdict": "pass", "outcome": "delivered", "reasons": [], "kind": "document", "notes": [] }
```
- `reasons`, `kind` and `notes` come from Janus's verdict: every reason, the kind it detected (or `null`) and its notes. A line Hermes writes without a verdict (`held`, `failed`, `discarded`) has `"kind": null` and `"notes": []`; `waiting`, `undelivered` and a `conflict: skip` keep the verdict's kind and notes next to Hermes's own reasons. Lines from before 0.4.1 have no `kind` and no `notes`; every reader takes that as none.
- `outcome`: `delivered`, `quarantined`, `skipped`, `held`, `failed`, `released` (with `released_by`), `discarded`; outbound: `sent`, `waiting` (once, when the item enters the outbox), `undelivered`.
- `from` is the sender's key device, fetch job or `via` (`local`, `taildrop`). `to` is the final path (`~` for the home folder), `taildrop:<device>` for outbound items (then `name` is the name the device sees, prefix included), or where a discard went.
- `hermes log [-n N] [--json]` prints the last N lines (default 50) as `time  route  from → to  name  size  outcome  (reasons)  ⚠ note: notes`, or as they are in the file. Several reasons stand in one pair of brackets; several notes are joined with `; `.
- Errors Hermes hit itself go to `receive-errors.log` and `door-errors.log` next to it, with tracebacks; a sender only ever sees one line.

## `hermes status --json`
```json
{ "hermes": "0.1.4", "at": "…", "today": { "delivered": 4, "quarantined": 1 },
  "quarantine": [ { "id": "…", "stage": "home", "folder": "quarantine", "route": "lesson", "name": "setup.exe", "bytes": 1234,
                    "from": "{{PC}}", "since": "2026-10-20T14:12:03-06:00", "reasons": [".exe files are never allowed on any route."], "notes": [], "kind": null, "path": "…" } ],
  "held": [], "undelivered": [], "outbox": [], "failed": [], "skipped": [],
  "alert": { "job": "hermes-door", "level": "alert", "since": "…", "message": "1 delivery quarantined: …", "link": "delivery" } }
```
Without `--json`, the status line the Delivery page and Elaia's Home page show ("4 delivered today · 1 quarantined today · 1 quarantined"), then one line per waiting item, ending like a log line: `(reasons)  ⚠ note: notes`.

## The alert file: `~/.local/state/argus-ui/alerts/hermes.json`
Written by the door and by `hermes collect` while `quarantine/`, `held/` or `undelivered/` hold items the owner hasn't seen; removed when there are none. Argus glares while it exists and shows `message` on the `hermes-door` card, linked to the Delivery page (design §5).
```json
{ "job": "hermes-door", "level": "alert", "since": "2026-10-20T14:12:03-06:00",
  "message": "1 delivery quarantined: .exe files are never allowed on any route.", "link": "delivery" }
```
`hermes ack` (the page's **Seen** button) marks everything waiting now as seen (`~/.local/state/hermes/seen.json`) and removes the file; the next new item brings it back.
