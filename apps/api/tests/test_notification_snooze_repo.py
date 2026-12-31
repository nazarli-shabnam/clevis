"""Repository-level tests for notification snoozes: replacement, expiry and cancellation."""

from datetime import datetime, timedelta, timezone

import pytest

from src.core.db import NotificationSnooze, User, set_session_tenant
from src.repositories import notification_snooze_repo, org_repo

NOW = datetime(2030, 1, 1, 12, 0, tzinfo=timezone.utc)


@pytest.fixture()
def owner(db):
    """(user_id, tenant_id) with the session pinned to that tenant, as RLS requires."""
    user = User(
        email="snoozer@e.com", name=None, password_hash=None, is_workspace_admin=False
    )
    db.add(user)
    db.commit()
    tenant_id = org_repo.get_or_create(db, github_login="acme").tenant_id
    set_session_tenant(db, tenant_id)
    return user.id, tenant_id


@pytest.fixture()
def clock(monkeypatch):
    """Freeze the repository's clock; assign ``clock["now"]`` to move it."""
    state = {"now": NOW}
    monkeypatch.setattr(notification_snooze_repo, "_now", lambda: state["now"])
    return state


@pytest.mark.parametrize(
    "first_days, second_days", [(2, 10), (10, 2)], ids=["later", "earlier"]
)
def test_snoozing_the_same_target_again_replaces_until(
    db, owner, clock, first_days, second_days
):
    notification_snooze_repo.snooze(db, *owner, "kind", "score_drop", first_days)

    result = notification_snooze_repo.snooze(
        db, *owner, "kind", "score_drop", second_days
    )

    expected = NOW + timedelta(days=second_days)
    assert result.until == expected
    [row] = notification_snooze_repo.list_active(db, *owner)
    assert row.until == expected
    assert db.query(NotificationSnooze).count() == 1


def test_snoozing_an_expired_target_again_makes_it_active(db, owner, clock):
    notification_snooze_repo.snooze(db, *owner, "repo", "acme/api", 1)
    clock["now"] = NOW + timedelta(days=2)
    assert notification_snooze_repo.list_active(db, *owner) == []

    notification_snooze_repo.snooze(db, *owner, "repo", "acme/api", 1)

    [row] = notification_snooze_repo.list_active(db, *owner)
    assert row.until == NOW + timedelta(days=3)
    assert db.query(NotificationSnooze).count() == 1


@pytest.mark.parametrize(
    "offset, is_active",
    [
        (timedelta(microseconds=-1), True),
        (timedelta(0), False),
        (timedelta(microseconds=1), False),
    ],
    ids=["just_before", "at_until", "just_after"],
)
def test_list_active_omits_a_snooze_from_its_until_onwards(
    db, owner, clock, offset, is_active
):
    notification_snooze_repo.snooze(db, *owner, "kind", "score_drop", 1)

    clock["now"] = NOW + timedelta(days=1) + offset

    targets = [r.target for r in notification_snooze_repo.list_active(db, *owner)]
    assert targets == (["score_drop"] if is_active else [])


def test_list_active_and_active_keep_only_the_unexpired_rows(db, owner, clock):
    notification_snooze_repo.snooze(db, *owner, "kind", "score_drop", 1)
    notification_snooze_repo.snooze(db, *owner, "kind", "sla_breach", 5)
    notification_snooze_repo.snooze(db, *owner, "repo", "acme/old", 1)
    notification_snooze_repo.snooze(db, *owner, "repo", "acme/api", 5)

    clock["now"] = NOW + timedelta(days=2)

    assert [r.target for r in notification_snooze_repo.list_active(db, *owner)] == [
        "sla_breach",
        "acme/api",
    ]
    assert notification_snooze_repo.active(db, *owner) == ({"sla_breach"}, ["acme/api"])


def test_cancel_returns_false_for_a_missing_row(db, owner):
    assert notification_snooze_repo.cancel(db, *owner, "kind", "score_drop") is False


def test_cancel_removes_only_the_matching_row_and_only_once(db, owner):
    notification_snooze_repo.snooze(db, *owner, "kind", "score_drop", 1)
    notification_snooze_repo.snooze(db, *owner, "kind", "sla_breach", 1)

    assert notification_snooze_repo.cancel(db, *owner, "repo", "score_drop") is False
    assert notification_snooze_repo.cancel(db, *owner, "kind", "score_drop") is True
    assert notification_snooze_repo.cancel(db, *owner, "kind", "score_drop") is False
    assert [r.target for r in notification_snooze_repo.list_active(db, *owner)] == [
        "sla_breach"
    ]
