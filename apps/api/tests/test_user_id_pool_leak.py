"""#1743: app.user_id must not outlive a request on a pooled connection.

A plain SET survives COMMIT, and the cleanup RESET runs after rollback() has released the connection,
so with several idle pooled connections it can land on a different one than the request used."""

import pytest
from sqlalchemy import text

from src.core.db import SessionLocal, engine, get_db, session_user_id, set_session_user
from src.core.rbac import set_tenant_session_context



@pytest.fixture(autouse=True)
def _fresh_pool():
    # These tests deliberately warm several idle connections; other tests (test_db_get_db) assume a
    # reused connection, so give them back a cold pool.
    engine.dispose()
    yield
    engine.dispose()


_SHOW = "SELECT current_setting('app.user_id', true)"


def _user_ids_on_every_idle_connection(n: int = 3) -> set[str | None]:
    conns = [engine.connect() for _ in range(n)]
    try:
        return {(c.execute(text(_SHOW)).scalar() or None) for c in conns}
    finally:
        for c in conns:
            c.close()


def _prewarm(n: int = 3) -> None:
    conns = [engine.connect() for _ in range(n)]
    for c in conns:
        c.close()


def test_a_committed_request_does_not_leave_its_user_on_any_pooled_connection():
    _prewarm()
    gen = get_db()
    db = next(gen)
    set_session_user(db, 4242)
    db.execute(text("SELECT 1"))
    db.commit()  # a request that commits
    assert db.execute(text(_SHOW)).scalar() == "4242"  # still applied after the commit
    gen.close()
    assert _user_ids_on_every_idle_connection() == {None}


def test_user_is_reapplied_after_a_commit_and_forgotten_by_the_tenant_context_helper_too():
    _prewarm()
    db = SessionLocal()
    try:
        set_tenant_session_context(db, 1, 99)
        db.commit()
        assert session_user_id(db) == 99
        assert db.execute(text(_SHOW)).scalar() == "99"
    finally:
        db.rollback()
        db.close()
    assert _user_ids_on_every_idle_connection() == {None}
