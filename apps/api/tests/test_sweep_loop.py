"""Behavioral tests for the shared sweep loop (src.services.sweep_loop); per-loop tests only check wiring."""

import asyncio
from unittest.mock import patch

import pytest

from src.core.db import BackgroundLoopStatus
from src.services import sweep_loop


def test_read_poll_seconds_default():
    with patch("src.services.sweep_loop.get_config", return_value="900"):
        assert (
            sweep_loop._read_poll_seconds(config_key="k", default_seconds=900, min_seconds=60, max_seconds=3600) == 900
        )


def test_read_poll_seconds_clamps_high_values():
    with patch("src.services.sweep_loop.get_config", return_value="999999"):
        assert (
            sweep_loop._read_poll_seconds(config_key="k", default_seconds=900, min_seconds=60, max_seconds=3600) == 3600
        )


def test_read_poll_seconds_clamps_low_values():
    with patch("src.services.sweep_loop.get_config", return_value="1"):
        assert sweep_loop._read_poll_seconds(config_key="k", default_seconds=900, min_seconds=60, max_seconds=3600) == 60


def test_read_poll_seconds_falls_back_on_non_integer():
    with patch("src.services.sweep_loop.get_config", return_value="nope"):
        assert (
            sweep_loop._read_poll_seconds(config_key="k", default_seconds=900, min_seconds=60, max_seconds=3600) == 900
        )


class _FakeSession:
    def __init__(self):
        self.executed = []
        self.rolled_back = False
        self.committed = False

    def execute(self, stmt, params=None):
        self.executed.append(str(stmt))

    def rollback(self):
        self.rolled_back = True

    def commit(self):
        self.committed = True

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def test_run_sweep_resets_the_tenant_session_context_even_when_the_sweep_raises():
    # _run_sweep bypasses get_db()'s reset, so it must clear app.tenant_id or it leaks via the pool.
    fake_db = _FakeSession()
    failing_sweep = lambda db: (_ for _ in ()).throw(RuntimeError("boom"))  # noqa: E731

    with patch("src.services.sweep_loop.SessionLocal", return_value=fake_db), pytest.raises(RuntimeError):
        sweep_loop._run_sweep(failing_sweep)

    assert any("RESET app.tenant_id" in s for s in fake_db.executed)
    assert any("RESET app.user_id" in s for s in fake_db.executed)
    assert fake_db.committed is True


@pytest.mark.asyncio
async def test_loop_runs_the_sweep_then_sleeps_each_iteration():
    calls = {"sweep": 0, "sleep": 0}

    async def fake_to_thread(fn, *args, **kwargs):
        if fn is sweep_loop._run_sweep:
            calls["sweep"] += 1
            return None
        return fn(*args, **kwargs)  # the poll-interval read also goes through to_thread

    async def fake_sleep(_seconds):
        calls["sleep"] += 1
        raise asyncio.CancelledError()

    with (
        patch("src.services.sweep_loop.asyncio.to_thread", side_effect=fake_to_thread),
        patch("src.services.sweep_loop.asyncio.sleep", side_effect=fake_sleep),
        patch("src.services.sweep_loop.get_config", return_value="900"),
        patch("src.services.sweep_loop._record_tick"),
        pytest.raises(asyncio.CancelledError),
    ):
        await sweep_loop.run_sweep_loop(
            label="test", sweep_fn=lambda db: None, config_key="k", default_seconds=900, min_seconds=60, max_seconds=3600
        )

    assert calls == {"sweep": 1, "sleep": 1}


@pytest.mark.asyncio
async def test_loop_survives_an_exception_from_the_sweep_and_still_sleeps():
    calls = {"sweep": 0, "sleep": 0}

    async def fake_to_thread(fn, *args, **kwargs):
        if fn is sweep_loop._run_sweep:
            calls["sweep"] += 1
            raise RuntimeError("simulated sweep failure")
        return fn(*args, **kwargs)

    async def fake_sleep(_seconds):
        calls["sleep"] += 1
        raise asyncio.CancelledError()

    with (
        patch("src.services.sweep_loop.asyncio.to_thread", side_effect=fake_to_thread),
        patch("src.services.sweep_loop.asyncio.sleep", side_effect=fake_sleep),
        patch("src.services.sweep_loop.get_config", return_value="900"),
        patch("src.services.sweep_loop._record_tick"),
        pytest.raises(asyncio.CancelledError),
    ):
        await sweep_loop.run_sweep_loop(
            label="test", sweep_fn=lambda db: None, config_key="k", default_seconds=900, min_seconds=60, max_seconds=3600
        )

    # The loop must still sleep and retry after the sweep raised, not die.
    assert calls == {"sweep": 1, "sleep": 1}


@pytest.mark.asyncio
async def test_the_poll_interval_read_runs_off_the_event_loop():
    # get_config is a sync DB read on a cache miss; on the loop it would stall every request.
    import threading

    loop_thread = threading.get_ident()
    seen: dict[str, int] = {}

    def fake_read(**_kwargs):
        seen["thread"] = threading.get_ident()
        return 77

    slept: list[float] = []

    async def fake_sleep(seconds):
        slept.append(seconds)
        raise asyncio.CancelledError()

    with (
        patch("src.services.sweep_loop._read_poll_seconds", side_effect=fake_read),
        patch("src.services.sweep_loop._run_sweep"),
        patch("src.services.sweep_loop._record_tick"),
        patch("src.services.sweep_loop.asyncio.sleep", side_effect=fake_sleep),
        pytest.raises(asyncio.CancelledError),
    ):
        await sweep_loop.run_sweep_loop(
            label="test", sweep_fn=lambda db: None, config_key="k", default_seconds=900, min_seconds=60, max_seconds=3600
        )

    assert seen["thread"] != loop_thread
    assert slept == [77]


def _status(db, label):
    db.expire_all()
    return db.get(BackgroundLoopStatus, label)


def _record(db, label, interval, error):
    # _record_tick opens its own session; point it at the test's transaction so the row rolls back with it.
    with patch("src.services.sweep_loop.SessionLocal", return_value=_NoCloseSession(db)):
        sweep_loop._record_tick(label, interval, error)


class _NoCloseSession:
    def __init__(self, db):
        self._db = db

    def __enter__(self):
        return self._db

    def __exit__(self, *_args):
        return False


def test_record_tick_stores_a_good_tick(db):
    _record(db, "unit-loop", 900, None)

    row = _status(db, "unit-loop")
    assert row.last_ok_at == row.last_tick_at
    assert row.last_error is None
    assert row.interval_seconds == 900


def test_a_failed_tick_keeps_the_last_ok_time_and_records_the_error(db):
    _record(db, "unit-loop", 900, None)
    first_ok = _status(db, "unit-loop").last_ok_at

    _record(db, "unit-loop", 600, RuntimeError("boom Bearer abc123"))

    row = _status(db, "unit-loop")
    assert row.last_ok_at == first_ok
    assert row.last_tick_at > first_ok
    assert row.last_error.startswith("RuntimeError: boom")
    assert "abc123" not in row.last_error
    assert row.interval_seconds == 600


def test_the_next_good_tick_clears_the_error(db):
    _record(db, "unit-loop", 900, RuntimeError("boom"))
    assert _status(db, "unit-loop").last_ok_at is None

    _record(db, "unit-loop", 900, None)

    row = _status(db, "unit-loop")
    assert row.last_error is None
    assert row.last_ok_at is not None


def test_a_delayed_write_does_not_replace_a_newer_tick(db):
    from datetime import datetime, timedelta, timezone

    newer = datetime.now(timezone.utc) + timedelta(minutes=5)
    db.add(BackgroundLoopStatus(label="unit-loop", last_tick_at=newer, last_ok_at=None, last_error="newer failure", interval_seconds=900))
    db.commit()

    _record(db, "unit-loop", 900, None)  # stamped "now", i.e. older than the row above

    row = _status(db, "unit-loop")
    assert row.last_error == "newer failure"
    assert row.last_tick_at == newer


def test_record_tick_never_raises():
    with patch("src.services.sweep_loop.SessionLocal", side_effect=RuntimeError("db down")):
        sweep_loop._record_tick("unit-loop", 900, None)


@pytest.mark.asyncio
async def test_loop_records_the_sweep_error_with_the_interval_it_sleeps():
    recorded = []

    async def fake_to_thread(fn, *args, **kwargs):
        if fn is sweep_loop._run_sweep:
            raise RuntimeError("simulated sweep failure")
        return fn(*args, **kwargs)

    async def fake_sleep(_seconds):
        raise asyncio.CancelledError()

    with (
        patch("src.services.sweep_loop.asyncio.to_thread", side_effect=fake_to_thread),
        patch("src.services.sweep_loop.asyncio.sleep", side_effect=fake_sleep),
        patch("src.services.sweep_loop.get_config", return_value="900"),
        patch("src.services.sweep_loop._record_tick", side_effect=lambda *a: recorded.append(a)),
        pytest.raises(asyncio.CancelledError),
    ):
        await sweep_loop.run_sweep_loop(
            label="lbl", sweep_fn=lambda db: None, config_key="k", default_seconds=900, min_seconds=60, max_seconds=3600
        )

    label, interval, error = recorded[0]
    assert (label, interval) == ("lbl", 900)
    assert isinstance(error, RuntimeError)


def test_run_sweep_reports_a_failure_the_sweep_logged_and_swallowed():
    def swallowing_sweep(db):
        try:
            raise ValueError("purge refused")
        except ValueError:
            sweep_loop.log.exception("retention purge failed for %s", "jobs")

    with patch("src.services.sweep_loop.SessionLocal", return_value=_FakeSession()):
        reported = sweep_loop._run_sweep(swallowing_sweep)
        clean = sweep_loop._run_sweep(lambda db: None)

    assert reported == "retention purge failed for jobs (ValueError: purge refused)"
    assert clean is None
