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
