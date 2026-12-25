""".github/scripts/check-frozen-migrations.sh: a change may add migrations, never touch one that is on the base branch."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / ".github" / "scripts" / "check-frozen-migrations.sh"
_VERSIONS = "apps/api/alembic/versions"
_EXISTING = f"{_VERSIONS}/0001_first.py"

pytestmark = pytest.mark.skipif(not (shutil.which("sh") and shutil.which("git")), reason="needs sh and git")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A git repository whose base commit holds one migration and one other file."""
    # A GIT_DIR from a git hook would point every command below at the real repository.
    for name in [n for n in os.environ if n.startswith("GIT_")]:
        monkeypatch.delenv(name)
    # The developer's own git config (commit signing, hooks, rename detection) must not change the result.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    _git(tmp_path, "init", "-q")
    (tmp_path / _VERSIONS).mkdir(parents=True)
    (tmp_path / _EXISTING).write_text("revision = '0001'\ndown_revision = None\n")
    (tmp_path / "README.md").write_text("one\n")
    _commit(tmp_path)
    return tmp_path


def _git(repo: Path, *args: str) -> str:
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.test")
    return subprocess.run(["git", *identity, *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo: Path) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "change")


def _check(repo: Path) -> subprocess.CompletedProcess[str]:
    """Commit the working tree and run the script against the commit before it, as CI does."""
    _commit(repo)
    return subprocess.run(["sh", str(_SCRIPT), "HEAD^1"], cwd=repo, capture_output=True, text=True)


def test_adding_a_migration_passes(repo):
    (repo / _VERSIONS / "0002_second.py").write_text("revision = '0002'\n")
    (repo / "README.md").write_text("two\n")  # files outside the migrations are free to change
    result = _check(repo)
    assert result.returncode == 0, result.stderr
    assert "existing migrations are unchanged" in result.stdout


def test_editing_a_migration_fails(repo):
    (repo / _EXISTING).write_text("revision = '0001'\ndown_revision = '0000'\n")
    result = _check(repo)
    assert result.returncode == 1
    assert f"M\t{_EXISTING}" in result.stderr


def test_deleting_a_migration_fails(repo):
    (repo / _EXISTING).unlink()
    result = _check(repo)
    assert result.returncode == 1
    assert f"D\t{_EXISTING}" in result.stderr


def test_renaming_a_migration_fails(repo):
    _git(repo, "mv", _EXISTING, f"{_VERSIONS}/0002_first.py")
    result = _check(repo)
    assert result.returncode == 1
    assert f"D\t{_EXISTING}" in result.stderr


def test_an_added_migration_does_not_hide_an_edited_one(repo):
    (repo / _VERSIONS / "0002_second.py").write_text("revision = '0002'\n")
    (repo / _EXISTING).write_text("revision = '0001'\ndown_revision = '0000'\n")
    result = _check(repo)
    assert result.returncode == 1
    assert f"M\t{_EXISTING}" in result.stderr
    assert "0002_second.py" not in result.stderr
