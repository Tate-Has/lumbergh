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

## When it fires

Once per stop, on the transition into IDLE or BLOCKED. It re-arms when the session goes
back to WORKING. Not sent for ERROR, for the post-resize repaint that looks like an idle,
or for sessions that were already idle when the backend started.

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

Delivery has a 5s timeout and one retry. Failures log a warning naming only the host.
