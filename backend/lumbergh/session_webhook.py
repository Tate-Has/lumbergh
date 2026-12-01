"""Optional outbound webhook: tell an outside bot when a session stops, and why.

Off unless ``webhookUrl`` is set in settings. The bearer key is deliberately not a
setting: it comes from ``LUMBERGH_WEBHOOK_KEY`` or ``~/.config/lumbergh/webhook_key``
(keep that file chmod 600), so it never lands in settings.json, backups, or the GET
/api/settings response. The key is never logged.

The idle monitor decides *when* (see ``IdleMonitor._maybe_webhook``); this module
decides *what* to say and delivers it.
"""

import asyncio
import ipaddress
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
KEY_FILE = CONFIG_DIR / "webhook_key"  # legacy single key, still serves "default"
KEY_DIR = CONFIG_DIR / "webhook_keys"  # one file per route name
DEFAULT_ROUTE = "default"
_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
TIMEOUT_SECONDS = 5.0
RETRY_DELAY_SECONDS = 1.0
MAX_ATTEMPTS = 2  # one try + one retry
# Transcripts can run to hundreds of MB; a stop only needs the end of one.
TAIL_BYTES = 2 * 1024 * 1024
# The pane fallback trusts only the last few lines, where the agent's final output sits.
PANE_TAIL_LINES = 15

_ANSI = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]|\x1b\][^\x07]*\x07|\x1b[PX^_][^\x1b]*\x1b\\")
# TUI chrome that can precede a line: bullets (● ⏺ • ◦), list dashes, bars, tool-result elbow.
# ">" is deliberately absent: it marks the user's own prompt line, which is never agent output.
_CHROME = re.compile(r"^[\s●⏺•◦▪*\-\u2013│⎿]+")
_MARKER = re.compile(r"^(DELIVERED|FAILED):\s*(.*)$")
# Only the tail of the transcript matters; a long session's full history is wasted work.
_TAIL_EVENTS = 40


@dataclass(frozen=True)
class Config:
    url: str
    key: str | None
    route: str | None = None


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


def env_var_for(name: str) -> str:
    return f"{KEY_ENV}_" + re.sub(r"[^A-Za-z0-9]", "_", name).upper()


def webhook_key() -> str | None:
    """The legacy single key: env var wins over the key file; ``None`` when neither is set."""
    env = os.environ.get(KEY_ENV, "").strip()
    if env:
        return env
    try:
        file_key = Path(KEY_FILE).read_text().strip()
    except OSError:
        return None
    return file_key or None


def route_key(name: str) -> str | None:
    """A route's bearer key: its env var, else its key file, else (``default`` only) the legacy key.

    The route name is validated before it is allowed near the filesystem, so the key-file
    lookup cannot be steered out of ``webhook_keys/``.
    """
    if not _NAME_RE.match(name or ""):
        return None
    env = os.environ.get(env_var_for(name), "").strip()
    if env:
        return env
    try:
        file_key = (Path(KEY_DIR) / name).read_text().strip()
    except OSError:
        file_key = ""
    if file_key:
        return file_key
    return webhook_key() if name == DEFAULT_ROUTE else None


def _norm_path(path: str) -> str:
    """Slash-normalised path with no duplicate or trailing slashes (``""`` for root/empty)."""
    return "/".join(p for p in str(path or "").strip().replace("\\", "/").split("/") if p)


def _segments(path: str) -> tuple[str, ...]:
    return tuple(p for p in _norm_path(path).split("/") if p)


def match_route(routes: list[dict], repo_path: str | None) -> dict | None:
    """The route whose ``match`` is the longest path-segment prefix of ``repo_path``.

    ``/a/camp`` matches ``/a/camp/x`` but not ``/a/campaign``. A route named ``default``
    with no ``match`` catches whatever nothing else does. ``None`` when nothing applies.
    """
    if not repo_path:
        return None
    target = _segments(repo_path)
    best: dict | None = None
    best_len = 0
    fallback: dict | None = None
    for route in routes:
        prefix = _segments(route.get("match") or "")
        if not prefix:
            if route.get("name") == DEFAULT_ROUTE:
                fallback = route
            continue
        if target[: len(prefix)] == prefix and len(prefix) > best_len:
            best, best_len = route, len(prefix)
    return best or fallback


def load_routes() -> list[dict]:
    """Configured routes that have a usable URL (blocking: reads settings)."""
    from lumbergh.routers.settings import get_settings

    routes = get_settings().get("webhookRoutes") or []
    return [
        r
        for r in routes
        if isinstance(r, dict) and valid_url(str(r.get("url") or "")) and r.get("name")
    ]


def select_config(routes: list[dict], repo_path: str | None) -> Config | None:
    """Pick the route for ``repo_path`` and look up its key; ``None`` (and no key read) if none."""
    route = match_route(routes, repo_path)
    if route is None:
        return None
    return Config(str(route["url"]), route_key(str(route["name"])), str(route["name"]))


def migrate_legacy(settings: dict) -> dict:
    """Fold a stored single ``webhookUrl`` into ``webhookRoutes`` as the ``default`` route.

    Pure and idempotent: it never overwrites existing routes, and a second pass finds
    nothing left to fold. The legacy key (env/file) keeps serving ``default``.
    """
    if "webhookUrl" not in settings:
        return settings
    out = dict(settings)
    legacy = str(out.pop("webhookUrl") or "").strip()
    routes = list(out.get("webhookRoutes") or [])
    if legacy and not routes:
        routes = [{"name": DEFAULT_ROUTE, "match": "", "url": legacy}]
    out["webhookRoutes"] = routes
    return out


def resolve_route_updates(incoming: list[dict], stored: list[dict]) -> list[dict]:
    """Validate a submitted route list into storable routes. Raises ``ValueError``.

    The submitted list replaces the stored one. A blank or omitted ``url`` on a route
    whose name already exists keeps the stored URL, so a client can edit ``match``
    without ever being handed the secret-bearing URL back.
    """
    kept = {r.get("name"): r.get("url") for r in stored}
    out: list[dict] = []
    seen: set[str] = set()
    for raw in incoming:
        name = str(raw.get("name") or "").strip()
        if not _NAME_RE.match(name):
            raise ValueError("route name must be 1-64 characters of letters, digits, _ or -")
        ident = env_var_for(name)
        if ident in seen:
            raise ValueError(f"duplicate route name: {name}")
        seen.add(ident)
        match = _norm_path(raw.get("match") or "")
        if match:
            match = "/" + match
        if name == DEFAULT_ROUTE and match:
            raise ValueError("the default route takes no match")
        if name != DEFAULT_ROUTE and not match:
            raise ValueError(f"route {name} needs a match path")
        url = str(raw.get("url") or "").strip() or str(kept.get(name) or "")
        if not url:
            raise ValueError(f"route {name} needs a url")
        if not valid_url(url):
            raise ValueError(f"route {name}: url must be http(s)")
        out.append({"name": name, "match": match, "url": url})
    return out


def public_routes(routes: list[dict]) -> list[dict]:
    """Routes as safe to show: never the URL (it may carry a token) or any key."""
    shown = []
    for r in routes:
        url = str(r.get("url") or "")
        try:
            host = urlsplit(url).hostname or "" if url else ""
        except ValueError:
            host = ""
        shown.append(
            {
                "name": r.get("name"),
                "match": r.get("match") or "",
                "urlSet": bool(url),
                "host": host,
                "keySet": route_key(str(r.get("name") or "")) is not None,
            }
        )
    return shown


def _clean(line: str) -> str | None:
    """The line minus ANSI and chrome, or ``None`` for a user-prompt (``>``) line."""
    plain = _ANSI.sub("", line).strip()
    if plain.startswith(">"):
        return None
    return _CHROME.sub("", plain).strip()


def classify(text: str, waiting: bool) -> tuple[str, str | None]:
    """``(reason, result_line)``. Most recent DELIVERED:/FAILED: line wins, then waiting, then idle."""
    for line in reversed((text or "").splitlines()):
        cleaned = _clean(line)
        match = _MARKER.match(cleaned) if cleaned is not None else None
        if match:
            reason = "delivered" if match.group(1) == "DELIVERED" else "failed"
            return reason, cleaned
    if waiting:
        return "waiting", None
    return "idle", None


def build_payload(
    session: str,
    reason: str,
    result_line: str | None,
    context: dict,
    route: str | None = None,
) -> dict:
    payload: dict = {
        "event": "session.stopped",
        "route": route,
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


def _client_kwargs() -> dict:
    # No redirects: a redirect must not carry the bearer key to another host.
    return {"timeout": TIMEOUT_SECONDS, "follow_redirects": False}


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(**_client_kwargs())


def key_allowed(url: str) -> bool:
    """Whether the bearer key may be sent to ``url``.

    The webhook URL is editable through the settings API, which has no auth when no
    password is set, so anyone who can reach it could point the URL at their own host
    and read the key off the request. The key therefore only travels over https, or to
    loopback / private / link-local literal IPs and ``localhost`` (nothing is resolved).
    """
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
    except ValueError:
        return False
    if parts.scheme == "https":
        return True
    if host == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private or ip.is_link_local


_withheld_warned: set[str] = set()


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
        if key_allowed(config.url):
            headers["Authorization"] = f"Bearer {config.key}"
        else:
            target = _safe_target(config.url)
            # Per (route, host): two routes aimed at one host are two misconfigurations.
            seen_key = f"{config.route}|{target}"
            if seen_key not in _withheld_warned:
                _withheld_warned.add(seen_key)
                logger.warning(
                    "Webhook key withheld for route %s: %s is neither https nor a local/private"
                    " address",
                    config.route or "?",
                    target,
                )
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
            if response.status_code < 500:
                break  # 3xx/4xx will not change on a second try
        except Exception as e:
            # type(e).__name__ only: str(e) from httpx can embed the full URL.
            failure = type(e).__name__
    logger.warning("Session webhook to %s failed (%s)", _safe_target(config.url), failure)
    return False


def _seek_tail(adapter, max_bytes: int = TAIL_BYTES) -> None:
    """Start the adapter's next read near the end of a big transcript, on a line boundary."""
    path = getattr(adapter, "path", None)
    if path is None or not hasattr(adapter, "_offset"):
        return
    try:
        size = Path(path).stat().st_size
        if size <= max_bytes:
            return
        with Path(path).open("rb") as f:
            f.seek(size - max_bytes)
            f.readline()  # drop the partial line we landed in
            adapter._offset = f.tell()
    except OSError:
        return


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
            _seek_tail(adapter)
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

    # No transcript: trust only the last few visible lines, never the whole pane, which
    # holds the user's echoed prompts and older output.
    lines = [ln for ln in capture_pane_text(tmux_ref(session)).splitlines() if ln.strip()]
    return "\n".join(lines[-PANE_TAIL_LINES:])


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
