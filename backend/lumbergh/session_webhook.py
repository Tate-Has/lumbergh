"""Optional outbound webhook: tell an outside bot when a session stops, and why.

Off unless ``webhookUrl`` is set in settings. The bearer key is deliberately not a
setting: it comes from ``LUMBERGH_WEBHOOK_KEY`` or ``~/.config/lumbergh/webhook_key``
(keep that file chmod 600), so it never lands in settings.json, backups, or the GET
/api/settings response. The key is never logged.

The idle monitor decides *when* (see ``IdleMonitor._maybe_webhook``); this module
decides *what* to say and delivers it.
"""

import asyncio
import logging
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from lumbergh.constants import CONFIG_DIR

logger = logging.getLogger(__name__)

# httpx logs every request URL (query string included) at INFO. The URL may carry a
# token, so keep its loggers quiet no matter how the root logger is configured.
for _noisy in ("httpx", "httpcore"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)

KEY_ENV = "LUMBERGH_WEBHOOK_KEY"
KEY_FILE = CONFIG_DIR / "webhook_key"
TIMEOUT_SECONDS = 5.0
RETRY_DELAY_SECONDS = 1.0
MAX_ATTEMPTS = 2  # one try + one retry

_ANSI = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]|\x1b\][^\x07]*\x07|\x1b[PX^_][^\x1b]*\x1b\\")
# TUI chrome that can precede a line: bullets (● ⏺ • ◦), list dashes, quote bars, tool-result elbow.
_CHROME = re.compile(r"^[\s●⏺•◦▪*\-\u2013>│⎿]+")
_MARKER = re.compile(r"^(DELIVERED|FAILED):\s*(.*)$")
# Only the tail of the transcript matters; a long session's full history is wasted work.
_TAIL_EVENTS = 40


@dataclass(frozen=True)
class Config:
    url: str
    key: str | None


@dataclass(frozen=True)
class Prepared:
    text: str
    context: dict


def valid_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.hostname)


def _configured_url() -> str:
    from lumbergh.routers.settings import get_settings

    return str(get_settings().get("webhookUrl") or "").strip()


def webhook_key() -> str | None:
    """Env var wins over the key file; ``None`` when neither is set."""
    env = os.environ.get(KEY_ENV, "").strip()
    if env:
        return env
    try:
        file_key = Path(KEY_FILE).read_text().strip()
    except OSError:
        return None
    return file_key or None


def load_config() -> Config | None:
    """The webhook settings, or ``None`` when the feature is off (blocking: reads settings)."""
    url = _configured_url()
    if not url or not valid_url(url):
        return None
    return Config(url, webhook_key())


def _clean(line: str) -> str:
    return _CHROME.sub("", _ANSI.sub("", line)).strip()


def classify(text: str, waiting: bool) -> tuple[str, str | None]:
    """``(reason, result_line)``. Most recent DELIVERED:/FAILED: line wins, then waiting, then idle."""
    for line in reversed((text or "").splitlines()):
        cleaned = _clean(line)
        match = _MARKER.match(cleaned)
        if match:
            reason = "delivered" if match.group(1) == "DELIVERED" else "failed"
            return reason, cleaned
    if waiting:
        return "waiting", None
    return "idle", None


def build_payload(session: str, reason: str, result_line: str | None, context: dict) -> dict:
    payload: dict = {
        "event": "session.stopped",
        "session": session,
        "repo_path": context.get("repo_path"),
        "branch": context.get("branch"),
    }
    if context.get("worktree"):
        payload["worktree"] = context["worktree"]
    payload["timestamp"] = datetime.now(tz=UTC).isoformat()
    payload["reason"] = reason
    if result_line:
        payload["result_line"] = result_line
    return payload


def _client() -> httpx.AsyncClient:
    # No redirects: a redirect must not carry the bearer key to another host.
    return httpx.AsyncClient(timeout=TIMEOUT_SECONDS, follow_redirects=False)


def _safe_target(url: str) -> str:
    """Host[:port] only: never the path, query string, or userinfo, which may hold secrets."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or "?"
        return f"{host}:{parts.port}" if parts.port else host
    except ValueError:
        return "?"


async def send(config: Config, payload: dict) -> bool:
    """POST ``payload``; one retry; failure only logs a warning. Never raises."""
    headers = {"Content-Type": "application/json"}
    if config.key:
        headers["Authorization"] = f"Bearer {config.key}"
    failure = "unknown"
    for attempt in range(MAX_ATTEMPTS):
        if attempt:
            await asyncio.sleep(RETRY_DELAY_SECONDS)
        try:
            async with _client() as client:
                response = await client.post(config.url, json=payload, headers=headers)
            if 200 <= response.status_code < 300:
                return True
            failure = f"HTTP {response.status_code}"
        except Exception as e:
            # type(e).__name__ only: str(e) from httpx can embed the full URL.
            failure = type(e).__name__
    logger.warning(
        "Session webhook to %s failed after %d attempts (%s)",
        _safe_target(config.url),
        MAX_ATTEMPTS,
        failure,
    )
    return False


def _last_turn_text(session: str, meta: dict) -> str:
    """The assistant's output since the user's last message, from the transcript.

    Falls back to the visible pane when no transcript can be resolved. Scoping to the
    current turn keeps a stale DELIVERED: from earlier in the conversation from being
    reported against a later stop.
    """
    from lumbergh.activity.resolve import resolve_adapter

    try:
        cwd = Path(meta["workdir"]) if meta.get("workdir") else None
        adapter = resolve_adapter(session, cwd, meta.get("agent_provider"))
        if adapter is not None:
            events = adapter.read_new()[-_TAIL_EVENTS:]
            turn: list[str] = []
            for event in events:
                if event.type == "user_message":
                    turn = []
                elif event.type == "agent_message" and event.text:
                    turn.append(event.text)
            if turn:
                return "\n".join(turn)
    except Exception:
        logger.debug("webhook transcript read failed for %s", session, exc_info=True)
    from lumbergh.idle_monitor import tmux_ref
    from lumbergh.tmux_pty import capture_pane_text

    return capture_pane_text(tmux_ref(session))


def _git_context(meta: dict) -> dict:
    from lumbergh import worktrees
    from lumbergh.git_utils import get_current_branch

    workdir = meta.get("workdir")
    ctx: dict = {"repo_path": workdir, "branch": None}
    parent = meta.get("worktree_parent_repo")
    branch = meta.get("worktree_branch")
    if workdir and not parent:
        try:
            entry = worktrees.get_entry(Path(workdir)) or {}
            parent = entry.get("parent_repo")
            branch = branch or entry.get("branch")
        except Exception:
            logger.debug("webhook worktree lookup failed for %s", workdir, exc_info=True)
    if parent:
        ctx["repo_path"] = parent
        ctx["worktree"] = workdir
    if not branch and workdir:
        try:
            branch = get_current_branch(Path(workdir))
        except Exception:
            branch = None
    ctx["branch"] = branch
    return ctx


def _prepare_blocking(session: str) -> Prepared:
    from lumbergh.activity.resolve import session_meta

    meta = session_meta(session)
    return Prepared(_last_turn_text(session, meta), _git_context(meta))


async def prepare(session: str) -> Prepared:
    """Read the transcript and git context off the event loop."""
    return await asyncio.get_event_loop().run_in_executor(None, _prepare_blocking, session)
