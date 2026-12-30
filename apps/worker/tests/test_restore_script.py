"""When scripts/restore.sh accepts secret volumes that already hold files, with a stub ``docker`` over local folders."""

import io
import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

# The stub ``docker`` and the script under test need POSIX paths; CI runs these on Linux.
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="restore.sh tests need POSIX paths")

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "restore.sh"

# ``docker run`` runs its script here, with /v and /i pointing at the volume's folder and an empty one.
_DOCKER = """#!/bin/sh
case "$1 $2" in
  "compose config") echo "name: stub"; exit 0 ;;
  compose*) exit 0 ;;
esac
volume=none
for arg; do
  case $arg in stub_*:/v*) volume=${arg%%:*} ;; esac
  script=$arg
done
empty=$(mktemp -d "$STUB_ROOT/i.XXXXXX")
exec sh -c "$(printf '%s' "$script" | sed -e "s#/v#$STUB_ROOT/$volume#g" -e "s#/i#$empty#g")"
"""

_JOB = {"job_secret": b"one", "worker_db_password": b"two"}
_AUTH = {"api_db_password": b"four", "auth_secret": b"three"}


def _tar(path: Path, files: dict[str, bytes | str], mode: str = "w") -> None:
    """Write the given files, in that order; a ``str`` is the target of a symbolic link."""
    with tarfile.open(path, mode) as tar:
        for name, content in files.items():
            info = tarfile.TarInfo(f"./{name}")
            if isinstance(content, str):
                info.type, info.linkname = tarfile.SYMTYPE, content
                tar.addfile(info)
            else:
                info.size = len(content)
                tar.addfile(info, io.BytesIO(content))


@pytest.fixture()
def restore(tmp_path):
    """Restore an archive whose job-secret.tar holds the given files, in that order, over volumes with _JOB and _AUTH."""
    script = tmp_path / "repo" / "scripts" / "restore.sh"
    script.parent.mkdir(parents=True)
    script.write_bytes(_SCRIPT.read_bytes())
    docker = tmp_path / "bin" / "docker"
    docker.parent.mkdir()
    docker.write_text(_DOCKER)
    docker.chmod(0o755)
    root = tmp_path / "volumes"
    for volume, files in (("stub_job-secret", _JOB), ("stub_auth-secret", _AUTH)):
        (root / volume).mkdir(parents=True)
        for name, content in files.items():
            (root / volume / name).write_bytes(content)

    def run(job: dict[str, bytes | str], *args: str, typed: str | None = None, cwd: Path | None = None):
        _tar(tmp_path / "job.tar", job)
        _tar(tmp_path / "auth.tar", _AUTH)
        archive = tmp_path / "backup.tgz"
        members = {
            "MANIFEST.txt": b"clevis backup",
            "clevis.sql": b"SELECT 1;",
            "job-secret.tar": (tmp_path / "job.tar").read_bytes(),
            "auth-secret.tar": (tmp_path / "auth.tar").read_bytes(),
        }
        _tar(archive, members, "w:gz")
        env = {**os.environ, "PATH": f"{docker.parent}:{os.environ['PATH']}", "STUB_ROOT": str(root)}
        command = ["sh", str(script), typed or str(archive), *args]
        done = subprocess.run(command, env=env, cwd=cwd, capture_output=True, text=True)
        volume = {f.name: f.read_bytes() for f in (root / "stub_job-secret").iterdir()}
        return done, volume

    return run


@pytest.mark.parametrize("names", [["job_secret", "worker_db_password"], ["worker_db_password", "job_secret"]])
def test_the_same_secrets_are_accepted_in_any_order(restore, names):
    done, volume = restore({name: _JOB[name] for name in names})
    assert done.returncode == 0, done.stderr
    assert volume == _JOB


@pytest.mark.parametrize(
    "job",
    [
        {"job_secret": b"other", "worker_db_password": b"two"},
        {"worker_db_password": b"one", "job_secret": b"two"},  # swapped: the joined contents are equal
        {"job_secret": b"one"},
        {**_JOB, ".job_secret": b"three"},
        {**_JOB, "old/job_secret": b"three"},
        {**_JOB, "old_job_secret": "job_secret"},  # a link
    ],
)
def test_different_secrets_are_refused_and_kept(restore, job):
    done, volume = restore(job)
    assert done.returncode == 1
    assert "stub_job-secret already holds a different secret" in done.stderr
    assert volume == _JOB


def test_force_replaces_different_secrets(restore):
    job = {"job_secret": b"other", "worker_db_password": b"two"}
    done, volume = restore(job, "--force")
    assert done.returncode == 0, done.stderr
    assert volume == job


@pytest.mark.parametrize(("folder", "typed"), [(".", "backup.tgz"), ("volumes/stub_job-secret", "../../backup.tgz")])
def test_a_relative_archive_is_found_from_the_callers_directory(restore, tmp_path, folder, typed):
    # A file with the same name in the repo must not be restored instead.
    (tmp_path / "repo" / "backup.tgz").write_bytes(b"not an archive")
    done, _ = restore(_JOB, typed=typed, cwd=tmp_path / folder)
    assert done.returncode == 0, done.stderr
    assert "database loaded" in done.stdout


def test_a_missing_archive_prints_the_usage(restore, tmp_path):
    done, volume = restore(_JOB, typed="missing.tgz", cwd=tmp_path)
    assert done.returncode == 2
    assert "usage:" in done.stderr
    assert volume == _JOB
