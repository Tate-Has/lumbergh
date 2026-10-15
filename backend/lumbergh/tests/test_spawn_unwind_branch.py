"""A failed spawn's unwind, against real git: the branch a `--new` spawn created goes
with it, and a branch that was there before the spawn survives."""

import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest
from tinydb import TinyDB

from lumbergh import worktrees
from lumbergh.routers import bill


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout


@pytest.fixture
def repo(tmp_path, monkeypatch):
    db = TinyDB(tmp_path / "worktrees.json")
    monkeypatch.setattr(worktrees, "get_worktrees_db", lambda: db)
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "master")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    (repo / "base.txt").write_text("base")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    yield repo
    db.close()


def _branches(repo: Path) -> list[str]:
    return _git(repo, "branch", "--format=%(refname:short)").split()


@pytest.mark.parametrize("create_branch", [True, False])
def test_unwind_removes_only_a_branch_the_spawn_created(repo, create_branch):
    if not create_branch:
        _git(repo, "branch", "existing")
    branch = "fresh" if create_branch else "existing"
    created = worktrees.create(
        repo,
        branch,
        created_at=datetime.now(UTC).isoformat(),
        create_branch=create_branch,
        session=branch,
    )
    assert not created.get("error"), created

    bill._unwind(Path(created["path"]), rm_branch=create_branch)

    assert not Path(created["path"]).exists()
    assert (branch in _branches(repo)) is not create_branch
