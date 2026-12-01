# Session-stop webhook

Lumbergh can notify outside bots when a Claude session stops, and say why. It is off
unless at least one route is configured, and a stop whose repo matches no route sends
nothing at all (no key lookup, no network).

## Routes

Settings holds `webhookRoutes: [{name, match, url}]`:

- `name`: 1-64 characters of `A-Za-z0-9_-`, unique (names that differ only by punctuation
  share an env var, so they count as duplicates).
- `match`: a repo-path prefix such as `/home/me/src/camp`, matched on path-segment
  boundaries (`/a/camp` matches `/a/camp/x`, never `/a/campaign`). Trailing slashes are
  ignored and the longest matching prefix wins. The repo is the session's repo path (the
  parent repo for worktree sessions).
- `url`: http or https.
- A route named `default` takes no `match` and catches every repo no other route claims.
  Without a `default`, unmatched repos are not reported.

Routes are managed with `PATCH /api/settings {"webhookRoutes": [...]}`. The submitted list
replaces the stored one. **A blank or omitted `url` on a route name that already exists
keeps the stored URL**, so a UI can change `match` without being given the URL back. A new
route must include a `url`.

### Migration

A previously stored single `webhookUrl` is folded into a route named `default` whenever
settings are read (never overwriting existing routes). It is idempotent and loses nothing.

## Keys

The bearer key is never a setting, so it never reaches `settings.json`, backups, logs or
any API response. Per route, in order:

1. env var `LUMBERGH_WEBHOOK_KEY_<NAME>` (name uppercased, anything non-alphanumeric
   becomes `_`; `my-repo` is `LUMBERGH_WEBHOOK_KEY_MY_REPO`)
2. file `~/.config/lumbergh/webhook_keys/<name>` (`chmod 600` it)
3. for the `default` route only: the legacy `LUMBERGH_WEBHOOK_KEY` env var, then
   `~/.config/lumbergh/webhook_key`, so existing single-URL setups keep working

Requests carry `Authorization: Bearer <key>`, or no header when there is no key.

**The key is only sent to https URLs, or to `localhost` / loopback / private /
link-local literal IPs.** The settings API is unauthenticated when no password is set, so
otherwise anyone who could reach it could repoint a route at their own host and read the
key. For a plain-http public host the POST goes out without the header and a warning
(route and host only) says the key was withheld, once per route and host. Redirects are
never followed.

## Settings responses

`GET` and `PATCH /api/settings` never return a secret value. Each route is reported as
`{name, match, urlSet, host, keySet}`; the URL (it may embed a token) is not included.
`passwordSet`, `cloudTokenSet`, `backupPassphraseSet` and, per AI provider, `apiKeySet`
say whether a secret exists. The removed `password`, `cloudToken` and `backupPassphrase`
fields are gone, AI `apiKey` is returned blank, and `webhookUrl`, `webhookUrlSet`,
`webhookHost` and `webhookKeySet` no longer exist. A blank AI `apiKey` in a `PATCH` keeps
the stored key. `webhookRoutes` and the legacy `webhookUrl` are excluded from backups.

## When it fires

Once per stop, on the transition into IDLE or BLOCKED. A stop re-arms only after the
session has been WORKING continuously for 15s, so a brief flicker between two idles does
not send twice. Not sent for ERROR or for sessions that were already idle when the backend
started. An idle that begins during the post-resize settling window is re-checked once
settling ends and sent then if the session is still stopped.

A plain idle stop waits (up to 60s) for the question detector's verdict when
`questionDetectionEnabled` is on, so "waiting" can be reported. The reason is fixed at
send time; later changes do not trigger a second POST.

## Payload

```json
{
  "event": "session.stopped",
  "route": "camp",
  "session": "port",
  "repo_path": "/home/me/src/port",
  "branch": "feat/thing",
  "worktree": "/home/me/src/port-worktrees/thing",
  "timestamp": "2026-12-01T18:04:11.532914+00:00",
  "reason": "delivered",
  "result_line": "DELIVERED: branch feat/thing"
}
```

`worktree` appears only for worktree sessions; `result_line` only for delivered/failed.

`reason`, by precedence (the last matching line of the assistant's current turn wins):

1. `delivered`: a line starting `DELIVERED:` (leading ANSI and bullets such as `●` ignored)
2. `failed`: a line starting `FAILED:`
3. `waiting`: BLOCKED (permission prompt) or the question detector says Claude asked something
4. `idle`: none of the above

Lines starting with `>` (the user's echoed prompt) never count. When no transcript is
found, only the last 15 non-empty pane lines are considered, and only the last ~2 MB of a
transcript is read.

Delivery has a 5s timeout and one retry, for network errors, timeouts and 5xx only (not
3xx/4xx). Failures log a warning naming only the host.
