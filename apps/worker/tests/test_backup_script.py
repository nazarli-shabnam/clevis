"""Where scripts/backup.sh writes its archive, with a stub ``docker`` in place of a running stack."""

import os
import subprocess
import time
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
        done = subprocess.run(
            ["sh", str(script), *args],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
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

    def run(
        *args: str, fail_docker: bool = False, fail_run: bool = False
    ) -> subprocess.CompletedProcess[str]:
        if fail_docker:
            docker.write_text("#!/bin/sh\nexit 1\n")
        elif fail_run:
            docker.write_text(
                "#!/bin/sh\n[ \"$1\" = run ] && exit 1\necho 'name: stub'\n"
            )
        env = {**os.environ, "PATH": f"{docker.parent}:{os.environ['PATH']}"}
        return subprocess.run(
            ["sh", str(script), *args],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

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


def test_keep_does_not_prune_when_archive_volume_read_fails(backup_raw, tmp_path):
    out_dir = tmp_path / "elsewhere" / "run-fail"
    out_dir.mkdir(parents=True)
    oldest = out_dir / "clevis-backup-20250101T000000Z.tgz"
    older = out_dir / "clevis-backup-20250102T000000Z.tgz"
    oldest.write_text("stub")
    older.write_text("stub")

    res = backup_raw("--keep", "1", "run-fail", fail_run=True)
    assert res.returncode != 0
    assert oldest.is_file()
    assert older.is_file()


@pytest.mark.parametrize(
    "bad_args",
    [
        ["--keep"],
        ["--keep", ""],
        ["--keep="],
        ["--keep", "0"],
        ["--keep", "00"],
        ["--keep", "-2"],
        ["--keep", "abc"],
        ["--keep=0"],
        ["--bogus"],
    ],
)
def test_invalid_keep_or_flag_exits_nonzero(backup_raw, tmp_path, bad_args):
    res = backup_raw(*bad_args)
    assert res.returncode == 1
    assert not (tmp_path / "repo" / "backups").exists()


def test_keep_normalizes_leading_zeros_without_octal_error(backup_raw, tmp_path):
    out_ten = tmp_path / "elsewhere" / "leading-zeros-10"
    out_ten.mkdir(parents=True)
    for i in range(1, 10):
        (out_ten / f"clevis-backup-2025010{i}T000000Z.tgz").write_text("stub")

    res = backup_raw("--keep", "010", "leading-zeros-10")
    assert res.returncode == 0, res.stderr
    # 9 existing + 1 newly created = 10; decimal 010 must keep all 10 (not octal 8).
    assert len(list(out_ten.glob("clevis-backup-*.tgz"))) == 10

    out_eight = tmp_path / "elsewhere" / "leading-zeros-08"
    out_eight.mkdir(parents=True)
    for i in range(1, 10):
        (out_eight / f"clevis-backup-2025010{i}T000000Z.tgz").write_text("stub")

    res2 = backup_raw("--keep", "08", "leading-zeros-08")
    assert res2.returncode == 0, res2.stderr
    # 9 existing + 1 newly created = 10 -> keep latest 8 after normalizing 08 -> 8.
    assert len(list(out_eight.glob("clevis-backup-*.tgz"))) == 8


def test_keep_oversized_integer_does_not_overflow_or_prune(backup_raw, tmp_path):
    out_dir = tmp_path / "elsewhere" / "huge-keep"
    out_dir.mkdir(parents=True)
    oldest = out_dir / "clevis-backup-20250101T000000Z.tgz"
    older = out_dir / "clevis-backup-20250102T000000Z.tgz"
    oldest.write_text("stub")
    older.write_text("stub")

    res = backup_raw("--keep", "18446744073709551617", "huge-keep")
    assert res.returncode == 0, res.stderr
    assert oldest.is_file()
    assert older.is_file()
    assert len(list(out_dir.glob("clevis-backup-*.tgz"))) == 3


def test_concurrent_backups_to_same_dir_are_serialized(backup_raw, tmp_path):
    out_dir = tmp_path / "elsewhere" / "concurrent"
    out_dir.mkdir(parents=True)
    older = out_dir / "clevis-backup-20250101T000000Z.tgz"
    older.write_text("stub")

    script = tmp_path / "repo" / "scripts" / "backup.sh"
    cwd = tmp_path / "elsewhere"
    bin_dir = tmp_path / "bin"
    events = tmp_path / "events.log"
    docker = bin_dir / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = compose ] && [ "$2" = exec ] && [ "$5" = sh ]; then\n'
        f"  echo dump-start >> '{events}'\n"
        "  sleep 0.25\n"
        f"  echo dump-end >> '{events}'\n"
        "fi\n"
        "echo 'name: stub'\n"
    )
    docker.chmod(0o755)
    date_stub = bin_dir / "date"
    date_stub.write_text(
        "#!/bin/sh\n"
        "i=1\n"
        f'while ! mkdir "{tmp_path}/stamp-$i" 2>/dev/null; do i=$((i + 1)); done\n'
        "printf '20260101T00000%dZ\\n' \"$i\"\n"
    )
    date_stub.chmod(0o755)

    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}
    p1 = subprocess.Popen(
        ["sh", str(script), "--keep", "1", "concurrent"],
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    # Wait briefly until run 1 holds the per-directory lock and enters pg_dump.
    deadline = time.monotonic() + 3.0
    while not events.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert events.exists(), "run 1 never reached pg_dump stub"
    p2 = subprocess.Popen(
        ["sh", str(script), "--keep", "1", "concurrent"],
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    out1, err1 = p1.communicate(timeout=10)
    out2, err2 = p2.communicate(timeout=10)
    assert p1.returncode == 0, err1
    assert p2.returncode == 0, err2

    # Serialization guarantees run 1 exits its critical section before run 2 enters pg_dump.
    assert events.read_text().splitlines() == [
        "dump-start",
        "dump-end",
        "dump-start",
        "dump-end",
    ]
    remaining = [p.name for p in out_dir.iterdir()]
    assert (
        len(remaining) == 1
    ), f"expected 1 remaining archive, got {remaining}\n1:{out1}\n2:{out2}"
    assert remaining[0] == "clevis-backup-20260101T000002Z.tgz"
    assert not older.exists()


def test_keep_ignores_hand_named_clevis_archives(backup_raw, tmp_path):
    out_dir = tmp_path / "elsewhere" / "manual"
    out_dir.mkdir(parents=True)
    oldest = out_dir / "clevis-backup-20250101T000000Z.tgz"
    hand_named = out_dir / "clevis-backup-before-upgrade.tgz"
    oldest.write_text("stub")
    hand_named.write_text("manual")

    res = backup_raw("--keep", "1", "manual")
    assert res.returncode == 0, res.stderr
    assert not oldest.exists()
    assert hand_named.is_file()
    assert len(list(out_dir.glob("clevis-backup-*.tgz"))) == 2


def test_unwritable_output_dir_fails_immediately_without_hanging(backup_raw, tmp_path):
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root ignores directory mode 0555")
    out_dir = tmp_path / "elsewhere" / "readonly"
    out_dir.mkdir(parents=True)
    out_dir.chmod(0o555)
    try:
        res = backup_raw("readonly")
    finally:
        out_dir.chmod(0o755)
    assert res.returncode != 0
    assert "cannot acquire lock" in res.stderr


def test_stale_lock_times_out_and_names_lock_path(tmp_path):
    script = tmp_path / "repo" / "scripts" / "backup.sh"
    script.parent.mkdir(parents=True)
    script.write_bytes(_SCRIPT.read_bytes())
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text("#!/bin/sh\necho 'name: stub'\n")
    docker.chmod(0o755)

    cwd = tmp_path / "elsewhere"
    out_dir = cwd / "locked"
    out_dir.mkdir(parents=True)
    lock_dir = out_dir / ".clevis-backup.lock"
    lock_dir.mkdir()

    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "BACKUP_LOCK_TIMEOUT": "1",
    }
    res = subprocess.run(
        ["sh", str(script), "locked"],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert res.returncode != 0
    assert str(lock_dir) in res.stderr
    assert lock_dir.is_dir()


def test_sighup_cleans_up_lock_and_temp_dir(tmp_path):
    import signal

    script = tmp_path / "repo" / "scripts" / "backup.sh"
    script.parent.mkdir(parents=True)
    script.write_bytes(_SCRIPT.read_bytes())
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    events = tmp_path / "events.log"
    docker = bin_dir / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = compose ] && [ "$2" = exec ] && [ "$5" = sh ]; then\n'
        f"  echo dump-started >> '{events}'\n"
        "  sleep 5\n"
        "fi\n"
        "echo 'name: stub'\n"
    )
    docker.chmod(0o755)

    cwd = tmp_path / "elsewhere"
    out_dir = cwd / "hup"
    out_dir.mkdir(parents=True)
    work_tmp = tmp_path / "worktmp"
    work_tmp.mkdir()

    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "TMPDIR": str(work_tmp),
    }
    proc = subprocess.Popen(
        ["sh", str(script), "hup"],
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
        preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_DFL),
    )
    deadline = time.monotonic() + 3.0
    while not events.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert events.exists(), "backup.sh never entered pg_dump"
    os.killpg(proc.pid, signal.SIGHUP)
    proc.communicate(timeout=5)
    assert proc.returncode == 129
    assert not (out_dir / ".clevis-backup.lock").exists()
    assert list(work_tmp.iterdir()) == []
