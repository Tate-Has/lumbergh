# ruff: noqa: PT018, S105, ARG001, ARG005
"""Outbound session-stop webhook: reason detection, config, delivery."""

import logging

import httpx
import pytest

from lumbergh import session_webhook as wh

SECRET = "s3cr3t-key-DO-NOT-LOG"
URL = "https://bot.example.com/hook?token=querysecret"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.delenv("LUMBERGH_WEBHOOK_KEY", raising=False)
    monkeypatch.setattr(wh, "KEY_FILE", tmp_path / "webhook_key")
    monkeypatch.setattr(wh, "RETRY_DELAY_SECONDS", 0)


# ---- reason detection -------------------------------------------------------


def test_delivered():
    assert wh.classify("did it\nDELIVERED: branch feat/x", waiting=False) == (
        "delivered",
        "DELIVERED: branch feat/x",
    )


def test_failed():
    assert wh.classify("FAILED: tests red", waiting=False) == ("failed", "FAILED: tests red")


def test_waiting_without_marker():
    assert wh.classify("Which one do you want?", waiting=True) == ("waiting", None)


def test_idle_default():
    assert wh.classify("all quiet", waiting=False) == ("idle", None)
    assert wh.classify("", waiting=False) == ("idle", None)


def test_marker_beats_waiting():
    assert wh.classify("DELIVERED: x", waiting=True)[0] == "delivered"


def test_last_marker_wins_across_kinds():
    text = "FAILED: first try\nretrying\nDELIVERED: second try"
    assert wh.classify(text, waiting=False) == ("delivered", "DELIVERED: second try")
    text = "DELIVERED: early\nFAILED: later"
    assert wh.classify(text, waiting=False)[0] == "failed"


def test_bullet_and_ansi_prefixed_lines():
    assert wh.classify("\x1b[1m● DELIVERED: pr 7\x1b[0m", waiting=False) == (
        "delivered",
        "DELIVERED: pr 7",
    )
    assert wh.classify("  ⏺ FAILED: boom", waiting=False) == ("failed", "FAILED: boom")


def test_marker_must_start_the_line():
    assert wh.classify("I will say DELIVERED: later", waiting=False)[0] == "idle"


# ---- config -----------------------------------------------------------------


def test_url_must_be_http():
    assert wh.valid_url("https://a.example/x")
    assert wh.valid_url("http://localhost:9/x")
    assert not wh.valid_url("ftp://a.example")
    assert not wh.valid_url("javascript:alert(1)")
    assert not wh.valid_url("not a url")


def test_key_env_beats_file(monkeypatch):
    wh.KEY_FILE.write_text("filekey\n")
    assert wh.webhook_key() == "filekey"
    monkeypatch.setenv("LUMBERGH_WEBHOOK_KEY", " envkey ")
    assert wh.webhook_key() == "envkey"


def test_key_unset():
    assert wh.webhook_key() is None


def test_load_config_off_when_url_unset(monkeypatch):
    monkeypatch.setattr(wh, "_configured_url", lambda: "")
    assert wh.load_config() is None


def test_load_config_rejects_bad_scheme(monkeypatch):
    monkeypatch.setattr(wh, "_configured_url", lambda: "ftp://x")
    assert wh.load_config() is None


# ---- payload ----------------------------------------------------------------


def test_payload_shape():
    p = wh.build_payload(
        "port",
        "delivered",
        "DELIVERED: x",
        {"repo_path": "/r", "branch": "b", "worktree": "/r/wt"},
    )
    assert p["event"] == "session.stopped"
    assert p["session"] == "port"
    assert p["repo_path"] == "/r" and p["branch"] == "b" and p["worktree"] == "/r/wt"
    assert p["reason"] == "delivered" and p["result_line"] == "DELIVERED: x"
    assert p["timestamp"].endswith("+00:00")


def test_payload_omits_absent_fields():
    p = wh.build_payload("port", "idle", None, {"repo_path": "/r", "branch": "b"})
    assert "result_line" not in p and "worktree" not in p


# ---- delivery ---------------------------------------------------------------


def _client(handler):
    return lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=5)


async def test_send_bearer_header(monkeypatch):
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(204)

    monkeypatch.setattr(wh, "_client", _client(handler))
    assert await wh.send(wh.Config(URL, SECRET), {"a": 1}) is True
    assert seen[0].headers["authorization"] == f"Bearer {SECRET}"
    assert seen[0].method == "POST"


async def test_send_no_header_without_key(monkeypatch):
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200)

    monkeypatch.setattr(wh, "_client", _client(handler))
    await wh.send(wh.Config(URL, None), {"a": 1})
    assert "authorization" not in seen[0].headers


async def test_retry_once_then_warn(monkeypatch, caplog):
    calls = []

    def handler(req):
        calls.append(1)
        return httpx.Response(500)

    monkeypatch.setattr(wh, "_client", _client(handler))
    with caplog.at_level(logging.DEBUG):
        assert await wh.send(wh.Config(URL, SECRET), {"a": 1}) is False
    assert len(calls) == 2
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert SECRET not in caplog.text and "querysecret" not in caplog.text


async def test_retry_succeeds_second_attempt(monkeypatch):
    calls = []

    def handler(req):
        calls.append(1)
        return httpx.Response(500 if len(calls) == 1 else 200)

    monkeypatch.setattr(wh, "_client", _client(handler))
    assert await wh.send(wh.Config(URL, None), {}) is True
    assert len(calls) == 2


async def test_network_error_does_not_raise_and_hides_secrets(monkeypatch, caplog):
    def handler(req):
        raise httpx.ConnectError(f"boom {req.url}")

    monkeypatch.setattr(wh, "_client", _client(handler))
    with caplog.at_level(logging.DEBUG):
        assert await wh.send(wh.Config(URL, SECRET), {}) is False
    assert SECRET not in caplog.text
    assert "querysecret" not in caplog.text
    assert "bot.example.com" in caplog.text


# ---- settings surface -------------------------------------------------------


def test_settings_update_validates_url():
    from fastapi import HTTPException

    from lumbergh.routers.settings import SettingsUpdate, _validate_updates

    assert _validate_updates(SettingsUpdate(webhookUrl="https://a.example/h"))["webhookUrl"]
    assert _validate_updates(SettingsUpdate(webhookUrl=""))["webhookUrl"] == ""
    with pytest.raises(HTTPException):
        _validate_updates(SettingsUpdate(webhookUrl="ftp://a"))


async def test_get_settings_reports_key_flag_never_key(monkeypatch):
    from lumbergh.routers import settings as s

    monkeypatch.setenv("LUMBERGH_WEBHOOK_KEY", SECRET)
    monkeypatch.setattr(s, "get_settings", lambda: {"webhookUrl": "https://a.example/h"})
    monkeypatch.setattr(s, "settings_table", type("T", (), {"all": lambda self: [1]})())
    body = await s.read_settings()
    assert body["webhookKeySet"] is True
    assert SECRET not in repr(body)


# ---- review fixes -----------------------------------------------------------


def test_prompt_echo_line_is_not_a_marker():
    assert wh.classify("> DELIVERED: fake", waiting=False)[0] == "idle"
    assert wh.classify("  > please say FAILED: x", waiting=False)[0] == "idle"


@pytest.mark.parametrize(
    ("url", "allowed"),
    [
        ("https://bot.example.com/h", True),
        ("http://bot.example.com/h", False),
        ("http://localhost:9/h", True),
        ("http://127.0.0.1:9/h", True),
        ("http://[::1]:9/h", True),
        ("http://192.168.1.5/h", True),
        ("http://10.0.0.2/h", True),
        ("http://169.254.1.1/h", True),
        ("http://8.8.8.8/h", False),
        ("http://evil.example/h", False),
    ],
)
def test_key_only_to_safe_destinations(url, allowed):
    assert wh.key_allowed(url) is allowed


async def test_key_withheld_on_plain_http_public_host(monkeypatch, caplog):
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200)

    monkeypatch.setattr(wh, "_client", _client(handler))
    monkeypatch.setattr(wh, "_withheld_warned", set())
    with caplog.at_level(logging.DEBUG):
        await wh.send(wh.Config("http://evil.example/h?t=querysecret", SECRET), {})
        await wh.send(wh.Config("http://evil.example/h?t=querysecret", SECRET), {})
    assert all("authorization" not in r.headers for r in seen)
    withheld = [r for r in caplog.records if "withheld" in r.getMessage()]
    assert len(withheld) == 1  # one-time
    assert SECRET not in caplog.text and "querysecret" not in caplog.text
    assert "evil.example" in caplog.text


async def test_key_sent_on_https(monkeypatch):
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200)

    monkeypatch.setattr(wh, "_client", _client(handler))
    await wh.send(wh.Config("https://ok.example/h", SECRET), {})
    assert seen[0].headers["authorization"] == f"Bearer {SECRET}"


async def test_no_retry_on_4xx_or_3xx(monkeypatch):
    for status in (400, 404, 302):
        calls = []

        def handler(req, calls=calls, status=status):
            calls.append(1)
            return httpx.Response(status, headers={"location": "https://other.example/"})

        monkeypatch.setattr(wh, "_client", _client(handler))
        assert await wh.send(wh.Config(URL, SECRET), {}) is False
        assert len(calls) == 1, status


async def test_redirect_not_followed_and_key_not_forwarded(monkeypatch):
    seen = []

    def handler(req):
        seen.append(req)
        if req.url.host == "ok.example":
            return httpx.Response(302, headers={"location": "https://other.example/x"})
        return httpx.Response(200)

    # The real factory with only the transport swapped in, so the real
    # follow_redirects setting is what is exercised.
    real_client = httpx.AsyncClient

    def factory():
        return real_client(transport=httpx.MockTransport(handler), **wh._client_kwargs())

    monkeypatch.setattr(wh, "_client", factory)
    await wh.send(wh.Config("https://ok.example/h", SECRET), {})
    assert [r.url.host for r in seen] == ["ok.example"]
    assert wh._client_kwargs()["follow_redirects"] is False


def test_backup_strips_webhook_url():
    from lumbergh import backup

    assert "webhookUrl" in backup._ALWAYS_STRIP


def _turn_events(*pairs):
    from lumbergh.activity.events import ConversationEvent

    return [ConversationEvent(type=t, id=f"e{i}", text=x) for i, (t, x) in enumerate(pairs)]


def test_last_turn_text_ignores_stale_marker(monkeypatch):
    events = _turn_events(
        ("agent_message", "DELIVERED: old work"),
        ("user_message", "now do something else"),
        ("agent_message", "Which approach?"),
    )

    class A:
        path = None

        def read_new(self):
            return events

    monkeypatch.setattr("lumbergh.activity.resolve.resolve_adapter", lambda *_a: A())
    text = wh._last_turn_text("s", {"workdir": "/x"})
    assert "DELIVERED" not in text and "Which approach" in text


def test_pane_fallback_uses_only_tail_lines(monkeypatch):
    pane = "DELIVERED: ancient\n" + "\n".join(f"line {i}" for i in range(30))
    monkeypatch.setattr("lumbergh.activity.resolve.resolve_adapter", lambda *_a: None)
    monkeypatch.setattr("lumbergh.tmux_pty.capture_pane_text", lambda _r: pane)
    monkeypatch.setattr("lumbergh.idle_monitor.tmux_ref", lambda n: n)
    text = wh._last_turn_text("s", {})
    assert "DELIVERED" not in text and "line 29" in text


def test_transcript_read_is_tail_only(tmp_path):
    from lumbergh.activity.claude_code import ClaudeCodeAdapter

    f = tmp_path / "t.jsonl"
    line = '{"type":"user","message":{"role":"user","content":"x"}}\n'
    f.write_text(line * 100)
    adapter = ClaudeCodeAdapter(f)
    wh._seek_tail(adapter, max_bytes=len(line) * 10 + 5)
    assert adapter._offset > 0
    events = adapter.read_new()
    assert 0 < len(events) <= 10


def test_settings_public_view_hides_webhook_url():
    from lumbergh.routers import settings as s

    out = s.public_settings({"webhookUrl": "https://bot.example.com/hook?token=querysecret"})
    assert "webhookUrl" not in out
    assert out["webhookUrlSet"] is True and out["webhookHost"] == "bot.example.com"
    assert "querysecret" not in repr(out)
    assert s.public_settings({})["webhookUrlSet"] is False


async def test_get_and_patch_responses_hide_webhook_url(monkeypatch):
    from lumbergh.routers import settings as s

    secret_url = "https://bot.example.com/hook?token=querysecret"
    store = {"webhookUrl": secret_url}
    table = type(
        "T",
        (),
        {
            "all": lambda self: [store],
            "truncate": lambda self: None,
            "insert": lambda self, doc: store.update(doc),
        },
    )()
    monkeypatch.setattr(s, "settings_table", table)
    monkeypatch.setattr(s, "get_settings", lambda: dict(store))
    got = await s.read_settings()
    assert "querysecret" not in repr(got) and got["webhookUrlSet"] is True
    patched = await s.update_settings(s.SettingsUpdate(webhookUrl=secret_url))
    assert "querysecret" not in repr(patched) and patched["webhookHost"] == "bot.example.com"
