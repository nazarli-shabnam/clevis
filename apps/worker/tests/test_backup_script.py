"""Where scripts/backup.sh writes its archive, with a stub ``docker`` in place of a running stack."""

import os
import subprocess
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "backup.sh"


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
        return Path(done.stdout.split("saved ", 1)[1].split(" (", 1)[0])

    return run


@pytest.fixture()
def backup_raw(tmp_path):
    """Run backup.sh returning CompletedProcess without assuming success."""
    script = tmp_path / "repo" / "scripts" / "backup.sh"
    if not script.exists():
        script.parent.mkdir(parents=True)
        script.write_bytes(_SCRIPT.read_bytes())
    docker = tmp_path / "bin" / "docker"
    if not docker.exists():
        docker.parent.mkdir(parents=True, exist_ok=True)
        docker.write_text("#!/bin/sh\necho 'name: stub'\n")
        docker.chmod(0o755)
    cwd = tmp_path / "elsewhere"
    cwd.mkdir(exist_ok=True)

    def run(*args: str, fail_docker: bool = False) -> subprocess.CompletedProcess[str]:
        if fail_docker:
            docker.write_text("#!/bin/sh\nexit 1\n")
        env = {**os.environ, "PATH": f"{docker.parent}:{os.environ['PATH']}"}
        return subprocess.run(["sh", str(script), *args], cwd=cwd, env=env, capture_output=True, text=True, check=False)

    return run


def test_a_relative_directory_is_the_callers(backup, tmp_path):
    archive = backup("out")
    assert archive.is_absolute() and archive.is_file()
    assert archive.parent == tmp_path / "elsewhere" / "out"


def test_an_absolute_directory_is_used_as_given(backup, tmp_path):
    assert backup(str(tmp_path / "abs")).parent == tmp_path / "abs"


def test_the_default_is_the_repo(backup, tmp_path):
    archive = backup()
    assert archive.is_file() and archive.parent == tmp_path / "repo" / "backups"


def test_keep_prunes_only_older_clevis_archives_after_success(backup_raw, tmp_path):
    out_dir = tmp_path / "elsewhere" / "cron"
    out_dir.mkdir(parents=True)
    older1 = out_dir / "clevis-backup-20250101T000000Z.tgz"
    older2 = out_dir / "clevis-backup-20250102T000000Z.tgz"
    keep_old = out_dir / "clevis-backup-20250103T000000Z.tgz"
    unrelated = out_dir / "manual-notes.tgz"
    for p in (older1, older2, keep_old, unrelated):
        p.write_text("stub")

    res = backup_raw("--keep", "2", "cron")
    assert res.returncode == 0, res.stderr
    assert not older1.exists()
    assert not older2.exists()
    assert keep_old.is_file()
    assert unrelated.is_file()
    remaining = sorted(p.name for p in out_dir.glob("clevis-backup-*.tgz"))
    assert len(remaining) == 2
    assert "pruned:     2 older archive(s) (kept latest 2)" in res.stdout


def test_keep_equals_syntax_works_with_default_dir(backup_raw, tmp_path):
    default_dir = tmp_path / "repo" / "backups"
    default_dir.mkdir(parents=True)
    oldest = default_dir / "clevis-backup-20250101T000000Z.tgz"
    oldest.write_text("stub")

    res = backup_raw("--keep=1")
    assert res.returncode == 0, res.stderr
    assert not oldest.exists()
    assert len(list(default_dir.glob("clevis-backup-*.tgz"))) == 1


def test_without_keep_older_archives_are_preserved(backup_raw, tmp_path):
    out_dir = tmp_path / "elsewhere" / "all"
    out_dir.mkdir(parents=True)
    older = out_dir / "clevis-backup-20250101T000000Z.tgz"
    older.write_text("stub")

    res = backup_raw("all")
    assert res.returncode == 0, res.stderr
    assert older.is_file()
    assert len(list(out_dir.glob("clevis-backup-*.tgz"))) == 2


def test_keep_does_not_prune_when_backup_fails(backup_raw, tmp_path):
    out_dir = tmp_path / "elsewhere" / "fail"
    out_dir.mkdir(parents=True)
    older = out_dir / "clevis-backup-20250101T000000Z.tgz"
    older.write_text("stub")

    res = backup_raw("--keep", "1", "fail", fail_docker=True)
    assert res.returncode != 0
    assert older.is_file()


@pytest.mark.parametrize("bad_args", [["--keep"], ["--keep", "0"], ["--keep", "-2"], ["--keep", "abc"], ["--keep=0"], ["--bogus"]])
def test_invalid_keep_or_flag_exits_nonzero(backup_raw, bad_args):
    res = backup_raw(*bad_args)
    assert res.returncode == 1
