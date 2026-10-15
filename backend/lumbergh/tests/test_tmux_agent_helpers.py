import subprocess
from unittest.mock import patch

from lumbergh.tmux_pty import capture_pane_text, send_text


def _ok(stdout=""):
    return subprocess.CompletedProcess([], 0, stdout=stdout)


def test_capture_pane_text_returns_plain():
    with patch("lumbergh.tmux_pty.subprocess.run", return_value=_ok("line1\nline2\n")):
        assert capture_pane_text("s") == "line1\nline2"


def test_capture_pane_text_failure_returns_empty():
    with patch("lumbergh.tmux_pty.subprocess.run", side_effect=OSError):
        assert capture_pane_text("s") == ""


def test_send_text_sends_literal_then_enter():
    calls = []
    with patch(
        "lumbergh.tmux_pty.subprocess.run",
        side_effect=lambda cmd, **_k: calls.append(cmd) or _ok(),
    ):
        assert send_text("s", "hello world") is True
    assert any("-l" in c and "hello world" in c for c in calls)
    assert any(c[-1] == "Enter" for c in calls)


def test_send_text_pastes_long_text_bracketed_and_waits_before_enter():
    """A long burst typed with `send-keys -l` reads as a paste to Claude Code, and an
    Enter a few ms behind it lands inside the paste as a newline. Paste it bracketed
    so the end is explicit, and give the TUI a beat before the Enter."""
    events = []
    pasted = []
    with patch(
        "lumbergh.tmux_pty.subprocess.run",
        side_effect=lambda cmd, **k: events.append(cmd) or pasted.append(k.get("input")) or _ok(),
    ):
        assert send_text("s", "x" * 400 + "\n", sleep=lambda d: events.append(("sleep", d)))
    verbs = [e[0] if e[0] == "sleep" else e[1] for e in events]
    assert verbs == ["load-buffer", "paste-buffer", "sleep", "send-keys"]
    paste = events[1]
    assert "-p" in paste
    assert "-d" in paste
    # Trailing newline stays out of the paste, where it would be a literal newline.
    assert pasted[0] == "x" * 400
    assert events[3][-1] == "Enter"


def test_send_text_waits_before_enter_on_short_text_too():
    events = []
    with patch(
        "lumbergh.tmux_pty.subprocess.run",
        side_effect=lambda cmd, **_k: events.append(cmd) or _ok(),
    ):
        assert send_text("s", "go", sleep=lambda d: events.append(("sleep", d)))
    assert [e[0] if e[0] == "sleep" else e[-1] for e in events] == ["go", "sleep", "Enter"]


def test_send_text_with_no_text_presses_enter_alone():
    calls = []
    with patch(
        "lumbergh.tmux_pty.subprocess.run",
        side_effect=lambda cmd, **_k: calls.append(cmd) or _ok(),
    ):
        assert send_text("s", "", sleep=lambda _d: None)
    assert [c[1:] for c in calls] == [["send-keys", "-t", "s", "Enter"]]
