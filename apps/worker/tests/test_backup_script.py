"""Where scripts/backup.sh writes its archive, with a stub ``docker`` in place of a running stack."""

import os
import subprocess
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "backup.sh"


def _cygpath(flag: str, path: str) -> str:
    """Translate between Windows paths and the ones Git's sh uses; a no-op elsewhere."""
    if os.name != "nt":
        return path
    return subprocess.run(["cygpath", flag, path], capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture()
def backup(tmp_path):
    """Run a copy of the script from tmp_path/elsewhere, so the default directory is not in the real checkout."""
    script = tmp_path / "repo" / "scripts" / "backup.sh"
    script.parent.mkdir(parents=True)
    script.write_bytes(_SCRIPT.read_bytes())
    docker = tmp_path / "bin" / "docker"
    docker.parent.mkdir()
    docker.write_text("#!/bin/sh\necho 'name: stub'\n")
    docker.chmod(0o755)
    cwd = tmp_path / "elsewhere"
    cwd.mkdir()

    def run(*args: str) -> Path:
        env = {**os.environ, "PATH": f"{docker.parent}:{os.environ['PATH']}"}
        done = subprocess.run(["sh", str(script), *args], cwd=cwd, env=env, capture_output=True, text=True, check=True)
        saved = done.stdout.split("saved ", 1)[1].split(" (", 1)[0]
        return Path(_cygpath("-m", saved))

    return run


def test_a_relative_directory_is_the_callers(backup, tmp_path):
    archive = backup("out")
    assert archive.is_absolute() and archive.is_file()
    assert archive.parent == tmp_path / "elsewhere" / "out"


def test_an_absolute_directory_is_used_as_given(backup, tmp_path):
    assert backup(_cygpath("-u", str(tmp_path / "abs"))).parent == tmp_path / "abs"


def test_the_default_is_the_repo(backup, tmp_path):
    archive = backup()
    assert archive.is_file() and archive.parent == tmp_path / "repo" / "backups"
