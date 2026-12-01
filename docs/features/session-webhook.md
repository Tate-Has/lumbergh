# Session-stop webhook

Lumbergh can notify an outside bot when a Claude session stops, and say why. It is
off unless a URL is configured.

## Enable

1. Set the URL (http or https) in settings: `PATCH /api/settings {"webhookUrl": "https://bot.example.com/hook"}`.
   An empty string turns it off again.
2. Optionally set a bearer key. It is **not** a setting, so it never reaches
   `settings.json`, backups, or `GET /api/settings`:
   - env var `LUMBERGH_WEBHOOK_KEY` (wins), or
   - the file `~/.config/lumbergh/webhook_key` (`chmod 600` it).

   `GET /api/settings` only reports `webhookKeySet: true|false`. With a key, requests
   carry `Authorization: Bearer <key>`; without one the header is omitted.

   **The key is only sent to https URLs, or to `localhost` / loopback / private /
   link-local literal IPs.** The settings API is unauthenticated when no password is set,
   so otherwise anyone who could reach it could repoint the URL at their own host and
   read the key. For a plain-http public host the POST goes out without the header and a
   one-time warning (host only) says the key was withheld. Redirects are never followed.

The URL itself may embed a token, so neither `GET` nor `PATCH /api/settings` returns it:
you get `webhookUrlSet` (bool) and `webhookHost` instead. It is also excluded from backups.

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
