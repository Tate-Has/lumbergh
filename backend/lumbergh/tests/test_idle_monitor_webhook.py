# ruff: noqa: PT018
"""Debounce and gating of the stop webhook inside the idle monitor."""

import asyncio

import pytest

import lumbergh.idle_monitor as im
from lumbergh import session_webhook as wh
from lumbergh.idle_detector import SessionState


class Rig:
    def __init__(self, monkeypatch, *, text="", configured=True, question_enabled=False):
        self.monitor = im.IdleMonitor()
        self.sent = []
        self.text = text
        m = monkeypatch
        cfg = wh.Config("https://x.example/h", None)
        m.setattr(wh, "load_config", lambda: cfg if configured else None)

        async def prepare(_name):
            return wh.Prepared(self.text, {"repo_path": "/r", "branch": "b"})

        async def send(_cfg, payload):
            self.sent.append(payload)
            return True

        m.setattr(wh, "prepare", prepare)
        m.setattr(wh, "send", send)
        m.setattr(self.monitor, "_question_detection_enabled", lambda: question_enabled)
        m.setattr(self.monitor, "_persist_state", self._noop2)
        m.setattr(self.monitor, "_burst_capture", self._frames)
        m.setattr(im, "capture_pane_title", lambda _r: "")
        m.setattr(im, "capture_pane_geometry", lambda _r: "10x10")
        m.setattr(im.session_attention, "persist", self._noop0)
        m.setattr(im.session_attention, "mark_attention", lambda *_a: None)
        m.setattr(im.session_attention, "clear_unseen", lambda *_a: None)
        self.state = SessionState.WORKING
        m.setattr(self.monitor, "_classify_burst", lambda *_a, **_k: self.state)

    async def _noop2(self, *_a):
        return None

    async def _noop0(self):
        return None

    async def _frames(self, _n):
        return ["frame"]

    async def step(self, state, name="s"):
        self.state = state
        await self.monitor._check_session(name)
        if self.monitor._webhook_tasks:
            await asyncio.gather(*list(self.monitor._webhook_tasks))


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    # Default: treat every WORKING period as long enough to be real work.
    monkeypatch.setattr(im.IdleMonitor, "WEBHOOK_FIRST_SIGHTING_SECONDS", 0)
    monkeypatch.setattr(im.IdleMonitor, "WEBHOOK_QUESTION_POLL_SECONDS", 0.01)


async def test_idle_sends_once(monkeypatch):
    r = Rig(monkeypatch)
    await r.step(SessionState.WORKING)
    await r.step(SessionState.IDLE)
    await r.step(SessionState.IDLE)
    assert len(r.sent) == 1
    assert r.sent[0]["reason"] == "idle" and r.sent[0]["session"] == "s"


async def test_rearm_after_working(monkeypatch):
    r = Rig(monkeypatch)
    await r.step(SessionState.WORKING)
    await r.step(SessionState.IDLE)
    await r.step(SessionState.WORKING)
    await r.step(SessionState.IDLE)
    assert len(r.sent) == 2


async def test_delivered_reason(monkeypatch):
    r = Rig(monkeypatch, text="x\n● DELIVERED: pr 1")
    await r.step(SessionState.WORKING)
    await r.step(SessionState.IDLE)
    assert r.sent[0]["reason"] == "delivered"
    assert r.sent[0]["result_line"] == "DELIVERED: pr 1"


async def test_blocked_is_waiting(monkeypatch):
    r = Rig(monkeypatch)
    await r.step(SessionState.WORKING)
    await r.step(SessionState.BLOCKED)
    assert [p["reason"] for p in r.sent] == ["waiting"]


async def test_idle_then_blocked_same_stop_sends_once(monkeypatch):
    r = Rig(monkeypatch)
    await r.step(SessionState.WORKING)
    await r.step(SessionState.IDLE)
    await r.step(SessionState.BLOCKED)
    assert len(r.sent) == 1


async def test_error_does_not_send(monkeypatch):
    r = Rig(monkeypatch)
    await r.step(SessionState.WORKING)
    await r.step(SessionState.ERROR)
    assert r.sent == []


async def test_error_then_idle_sends(monkeypatch):
    r = Rig(monkeypatch)
    await r.step(SessionState.WORKING)
    await r.step(SessionState.ERROR)
    await r.step(SessionState.IDLE)
    assert len(r.sent) == 1


async def test_settling_suppresses(monkeypatch):
    r = Rig(monkeypatch)
    monkeypatch.setattr(r.monitor, "_settling_after_reshape", lambda _n: True)
    await r.step(SessionState.WORKING)
    await r.step(SessionState.IDLE)
    assert r.sent == []


async def test_off_when_unset_no_send(monkeypatch):
    r = Rig(monkeypatch, configured=False)
    await r.step(SessionState.WORKING)
    await r.step(SessionState.IDLE)
    assert r.sent == []


async def test_first_sighting_then_idle_is_not_a_stop(monkeypatch):
    monkeypatch.setattr(im.IdleMonitor, "WEBHOOK_FIRST_SIGHTING_SECONDS", 15)
    r = Rig(monkeypatch)
    await r.step(SessionState.WORKING)  # UNKNOWN -> WORKING: first-sighting bias
    await r.step(SessionState.IDLE)
    assert r.sent == []


async def test_reason_flip_after_send_is_ignored(monkeypatch):
    r = Rig(monkeypatch)
    await r.step(SessionState.WORKING)
    await r.step(SessionState.IDLE)
    r.monitor._needs_answer["s"] = "asks"
    await r.step(SessionState.IDLE)
    assert len(r.sent) == 1 and r.sent[0]["reason"] == "idle"


async def test_waits_for_question_verdict_then_reports_waiting(monkeypatch):
    r = Rig(monkeypatch, question_enabled=True)
    await r.step(SessionState.WORKING)
    r.state = SessionState.IDLE
    await r.monitor._check_session("s")
    await asyncio.sleep(0.05)
    assert r.sent == []  # still waiting on the detector
    r.monitor._needs_answer["s"] = "asks something"
    r.monitor._question_checked.add("s")
    await asyncio.gather(*list(r.monitor._webhook_tasks))
    assert [p["reason"] for p in r.sent] == ["waiting"]


async def test_no_verdict_wait_when_detection_says_not_waiting(monkeypatch):
    r = Rig(monkeypatch, question_enabled=True)
    await r.step(SessionState.WORKING)
    r.state = SessionState.IDLE
    await r.monitor._check_session("s")
    r.monitor._question_checked.add("s")  # detector ran, found nothing
    await asyncio.gather(*list(r.monitor._webhook_tasks))
    assert [p["reason"] for p in r.sent] == ["idle"]


async def test_delivered_does_not_wait_for_verdict(monkeypatch):
    r = Rig(monkeypatch, text="DELIVERED: x", question_enabled=True)
    await r.step(SessionState.WORKING)
    await r.step(SessionState.IDLE)
    assert [p["reason"] for p in r.sent] == ["delivered"]


async def test_left_idle_before_verdict_drops_send(monkeypatch):
    r = Rig(monkeypatch, question_enabled=True)
    await r.step(SessionState.WORKING)
    r.state = SessionState.IDLE
    await r.monitor._check_session("s")
    await r.step(SessionState.WORKING)
    assert r.sent == []
