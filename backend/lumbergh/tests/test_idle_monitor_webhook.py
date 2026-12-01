# ruff: noqa: PT018
"""Debounce and gating of the stop webhook inside the idle monitor."""

import asyncio

import pytest

import lumbergh.idle_monitor as im
from lumbergh import session_webhook as wh
from lumbergh.idle_detector import SessionState

_REAL_FIRST_SIGHTING = im.IdleMonitor.WEBHOOK_FIRST_SIGHTING_SECONDS


class Rig:
    def __init__(self, monkeypatch, *, text="", configured=True, question_enabled=False):
        self.monitor = im.IdleMonitor()
        self.sent = []
        self.text = text
        m = monkeypatch
        cfg = wh.Config("https://x.example/h", None, "default")
        m.setattr(wh, "load_routes", lambda: [{"name": "default"}] if configured else [])
        m.setattr(wh, "select_config", lambda _routes, _path: cfg)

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
            await asyncio.wait(list(self.monitor._webhook_tasks), timeout=0.2)


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    # Default: treat every WORKING period as long enough to be real work.
    monkeypatch.setattr(im.IdleMonitor, "WEBHOOK_FIRST_SIGHTING_SECONDS", 0)
    monkeypatch.setattr(im.IdleMonitor, "WEBHOOK_QUESTION_POLL_SECONDS", 0.01)
    monkeypatch.setattr(im.IdleMonitor, "WEBHOOK_RECHECK_POLL_SECONDS", 0.01)
    monkeypatch.setattr(im.IdleMonitor, "WEBHOOK_REARM_WORKING_SECONDS", 0)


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


async def test_settling_defers_then_sends_once_if_still_idle(monkeypatch):
    r = Rig(monkeypatch)
    settling = {"on": True}
    monkeypatch.setattr(r.monitor, "_settling_after_reshape", lambda _n: settling["on"])
    await r.step(SessionState.WORKING)
    await r.step(SessionState.IDLE)
    await asyncio.sleep(0.05)
    assert r.sent == []  # still settling: nothing sent
    settling["on"] = False
    await asyncio.sleep(0.05)
    await asyncio.gather(*list(r.monitor._webhook_tasks))
    assert len(r.sent) == 1
    await r.step(SessionState.IDLE)
    assert len(r.sent) == 1


async def test_settling_then_working_sends_nothing(monkeypatch):
    r = Rig(monkeypatch)
    settling = {"on": True}
    monkeypatch.setattr(r.monitor, "_settling_after_reshape", lambda _n: settling["on"])
    await r.step(SessionState.WORKING)
    await r.step(SessionState.IDLE)
    await r.step(SessionState.WORKING)
    settling["on"] = False
    await asyncio.sleep(0.05)
    if r.monitor._webhook_tasks:
        await asyncio.gather(*list(r.monitor._webhook_tasks))
    assert r.sent == []


async def test_off_when_unset_no_send(monkeypatch):
    r = Rig(monkeypatch, configured=False)
    await r.step(SessionState.WORKING)
    await r.step(SessionState.IDLE)
    assert r.sent == []


async def test_first_sighting_then_idle_is_not_a_stop(monkeypatch):
    # Undo the autouse override: exercise the real default guard.
    monkeypatch.setattr(im.IdleMonitor, "WEBHOOK_FIRST_SIGHTING_SECONDS", _REAL_FIRST_SIGHTING)
    assert _REAL_FIRST_SIGHTING > 0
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


async def test_working_blip_does_not_rearm(monkeypatch):
    monkeypatch.setattr(im.IdleMonitor, "WEBHOOK_REARM_WORKING_SECONDS", 15)
    r = Rig(monkeypatch)
    await r.step(SessionState.WORKING)
    r.monitor._state_since["s"] -= 100
    await r.step(SessionState.IDLE)
    await r.step(SessionState.WORKING)  # blip: less than 15s of work
    await r.step(SessionState.IDLE)
    assert len(r.sent) == 1


async def test_sustained_work_rearms(monkeypatch):
    monkeypatch.setattr(im.IdleMonitor, "WEBHOOK_REARM_WORKING_SECONDS", 15)
    r = Rig(monkeypatch)
    await r.step(SessionState.WORKING)
    r.monitor._state_since["s"] -= 100
    await r.step(SessionState.IDLE)
    await r.step(SessionState.WORKING)
    r.monitor._state_since["s"] -= 100
    await r.step(SessionState.IDLE)
    assert len(r.sent) == 2


async def test_stale_task_cannot_send_after_session_recreated(monkeypatch):
    r = Rig(monkeypatch, question_enabled=True)
    await r.step(SessionState.WORKING)
    r.state = SessionState.IDLE
    await r.monitor._check_session("s")
    r.monitor._forget_target("s")  # session deleted and re-created
    r.monitor._states["s"] = SessionState.IDLE
    r.monitor._question_checked.add("s")
    await asyncio.gather(*list(r.monitor._webhook_tasks))
    assert r.sent == []


async def test_stop_cancels_webhook_tasks(monkeypatch):
    r = Rig(monkeypatch, question_enabled=True)
    await r.step(SessionState.WORKING)
    r.state = SessionState.IDLE
    await r.monitor._check_session("s")
    tasks = list(r.monitor._webhook_tasks)
    assert tasks
    r.monitor.stop()
    await asyncio.sleep(0.01)
    assert all(t.done() for t in tasks)
