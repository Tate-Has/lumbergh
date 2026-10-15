"""`lb teardown` must never be a silent no-op, and must be able to take down a worker
that has no run — the one spawned without `--run` and merged outside lumbergh."""

import subprocess
from pathlib import Path

import pytest
from fastapi import HTTPException
from tinydb import TinyDB

from lumbergh import worktrees
from lumbergh.routers import bill


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout


@pytest.fixture
def registry(tmp_path, monkeypatch):
    db = TinyDB(tmp_path / "worktrees.json")
    monkeypatch.setattr(worktrees, "get_worktrees_db", lambda: db)
    yield db
    db.close()


@pytest.fixture
def killed(monkeypatch):
    sessions: list[str] = []
    monkeypatch.setattr(bill, "kill_tmux_session", lambda s: sessions.append(s) or True)
    monkeypatch.setattr(bill, "kill_tmux_window", lambda t: sessions.append(t) or True)
    return sessions


@pytest.fixture
def worker(tmp_path, registry):  # noqa: ARG001 - the registry must be faked first
    """A repo with an origin, and a solo worker `w` (no run) holding one commit."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "master")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    (repo / "base.txt").write_text("base")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    origin = tmp_path / "origin.git"
    _git(repo, "clone", "--bare", "-q", str(repo), str(origin))
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "fetch", "-q", "origin")

    wt = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", "-b", "w", str(wt), "master")
    for n in (1, 2):
        (wt / f"work{n}.txt").write_text(f"done {n}")
        _git(wt, "add", ".")
        _git(wt, "commit", "-qm", f"work {n}")
    worktrees.record_worktree(
        wt, repo, "w", "2026-01-01T00:00:00Z", session="w", base_branch="master"
    )
    return repo, wt


def _squash_merge_on_the_remote(repo: Path) -> None:
    """What a GitHub squash merge leaves behind: one new commit on origin's master
    whose patch matches none of the worker's own."""
    _git(repo, "merge", "--squash", "-q", "w")
    _git(repo, "commit", "-qm", "squashed (#6)")
    _git(repo, "push", "-q", "origin", "master")
    _git(repo, "reset", "-q", "--hard", "HEAD~1")  # local master stays stale, as it would
    _git(repo, "fetch", "-q", "origin")


def _branches(repo: Path) -> list[str]:
    return _git(repo, "branch", "--format=%(refname:short)").split()


# --- a --run that matches nothing -------------------------------------------------


def test_teardown_of_an_unknown_run_fails_and_says_what_run_means(monkeypatch):
    monkeypatch.setattr(bill, "run_members", lambda _run: [])
    monkeypatch.setattr(worktrees, "all_entries", list)

    with pytest.raises(HTTPException) as exc:
        bill.teardown(bill.TeardownBody(run="nope"))

    detail = exc.value.detail
    assert exc.value.status_code == 400
    assert detail["stage"] == "run"
    assert "nope" in detail["error"]
    assert "lb spawn --run" in detail["help"]
    assert "--session" in detail["help"]


def test_teardown_of_a_run_that_is_really_a_session_name_points_at_session(monkeypatch):
    monkeypatch.setattr(bill, "run_members", lambda _run: [])
    monkeypatch.setattr(worktrees, "all_entries", lambda: [{"target": "w", "run": None}])

    with pytest.raises(HTTPException) as exc:
        bill.teardown(bill.TeardownBody(run="w"))

    assert "lb teardown --session w" in exc.value.detail["help"]


def test_teardown_with_one_unknown_run_touches_none_of_them(monkeypatch, killed):
    member = {"target": "real:a", "branch": "a", "parent_repo": "/r", "path": "/r/wt"}
    monkeypatch.setattr(bill, "run_members", lambda run: [member] if run == "real" else [])
    monkeypatch.setattr(worktrees, "all_entries", lambda: [member])

    with pytest.raises(HTTPException):
        bill.teardown(bill.TeardownBody(run=["real", "typo"]))

    assert killed == []


def test_teardown_with_neither_run_nor_session_fails():
    with pytest.raises(HTTPException) as exc:
        bill.teardown(bill.TeardownBody())
    assert exc.value.status_code == 400


def test_teardown_of_an_unknown_session_fails(registry):  # noqa: ARG001
    with pytest.raises(HTTPException) as exc:
        bill.teardown(bill.TeardownBody(session="ghost"))
    assert exc.value.status_code == 400
    assert "ghost" in exc.value.detail["error"]


# --- --session: a worker that has no run ----------------------------------------


def test_session_teardown_removes_a_squash_merged_worker_entirely(worker, killed):
    repo, wt = worker
    _squash_merge_on_the_remote(repo)

    resp = bill.teardown(bill.TeardownBody(session="w"))

    assert killed == ["w"]
    assert not wt.exists()
    assert worktrees.get_entry(wt) is None
    assert "w" not in _branches(repo)
    assert resp["refused"] == []
    assert resp["results"][0]["branch"] == {"name": "w", "status": "deleted"}


def test_session_teardown_keeps_an_unmerged_branch_and_says_why(worker, killed):
    repo, wt = worker
    # Pushed, so reaping the worktree loses nothing — but nothing merged it.
    _git(wt, "push", "-q", "origin", "w")

    resp = bill.teardown(bill.TeardownBody(session="w"))

    assert killed == ["w"]
    assert not wt.exists()
    assert "w" in _branches(repo)
    branch = resp["results"][0]["branch"]
    assert branch["status"] == "kept"
    assert "not merged" in branch["reason"]
    assert "--force" in branch["reason"]


@pytest.mark.usefixtures("killed")
def test_session_teardown_with_force_deletes_an_unmerged_branch(worker):
    repo, wt = worker
    _git(wt, "push", "-q", "origin", "w")

    resp = bill.teardown(bill.TeardownBody(session="w", force=True))

    assert not wt.exists()
    assert "w" not in _branches(repo)
    assert resp["results"][0]["branch"]["status"] == "deleted"


def test_session_teardown_still_refuses_unlanded_work(worker, killed):
    repo, wt = worker  # two commits, never pushed or merged anywhere

    resp = bill.teardown(bill.TeardownBody(session="w"))

    assert killed == []  # a refused worker is left running
    assert wt.exists()
    assert "w" in _branches(repo)
    assert resp["refused"] == [{"target": "w", "reason": "unlanded"}]


def test_session_dry_run_touches_nothing(worker, killed):
    repo, wt = worker
    _squash_merge_on_the_remote(repo)

    resp = bill.teardown(bill.TeardownBody(session="w", dry_run=True))

    assert killed == []
    assert wt.exists()
    assert "w" in _branches(repo)
    assert resp["results"][0]["reaped"] == "dry-run"
    assert resp["results"][0]["branch"] == {"name": "w", "status": "would delete"}
