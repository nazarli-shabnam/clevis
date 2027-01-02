"""Tests for the webhook_events Redis Streams consumer."""

import json
import threading
import time
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import os

import psycopg
import pytest
import redis

import event_consumer
import org_membership_store
import repo_events_store
import worker
from _crypto import encrypt_job_token
from config import settings

_DB_URL = settings.database_url.get_secret_value().replace("postgresql+psycopg://", "postgresql://")


def _purge_audit_logs(where, params):
    """Audit rows are append-only for the runtime roles (0122), so cleanup connects as the owner."""
    url = os.environ.get("TEST_OWNER_DATABASE_URL", _DB_URL).replace("+psycopg", "")
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(f"DELETE FROM audit_logs WHERE {where}", params)


@pytest.fixture()
def pg_conn():
    conn = psycopg.connect(_DB_URL, autocommit=False)
    # Only webhook_deliveries rows are cleaned up: the DB roles lack DELETE on repo_events,
    # so the shared test tenant is reused rather than deleted. Tests use unique delivery_ids.
    state = {"delivery_ids": []}
    try:
        yield conn, state
    finally:
        # A failed assertion can leave the transaction aborted; roll back before cleanup.
        conn.rollback()
        with conn.cursor() as cur:
            if state["delivery_ids"]:
                cur.execute("DELETE FROM webhook_deliveries WHERE id = ANY(%s)", (state["delivery_ids"],))
            # org_members/repo_collaborators do grant DELETE, so clean up the shared tenant's rows.
            # The tenant may not exist yet on a fresh DB.
            cur.execute(
                "SELECT tenants.id FROM tenants JOIN users ON users.id = tenants.personal_user_id "
                "WHERE lower(users.email) = lower(%s)",
                ("s4-consumer-tests@example.com",),
            )
            row = cur.fetchone()
            if row is not None:
                cur.execute(f"SET app.tenant_id = {int(row[0])}")
                cur.execute("DELETE FROM org_members WHERE tenant_id = %s", (row[0],))
                cur.execute("DELETE FROM repo_collaborators WHERE tenant_id = %s", (row[0],))
        conn.commit()
        conn.close()


@pytest.fixture()
def tenant_id(pg_conn):
    """A single shared tenant reused by every test in this file (find-or-create,
    never deleted -- see pg_conn's docstring for why)."""
    conn, _state = pg_conn
    email = "s4-consumer-tests@example.com"
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM users WHERE lower(email) = lower(%s)", (email,))
        row = cur.fetchone()
        if row:
            user_id = row[0]
        else:
            cur.execute("INSERT INTO users (email) VALUES (%s) RETURNING id", (email,))
            user_id = cur.fetchone()[0]
        cur.execute("SELECT id FROM tenants WHERE personal_user_id = %s", (user_id,))
        row = cur.fetchone()
        if row:
            result = row[0]
        else:
            cur.execute("INSERT INTO tenants (kind, personal_user_id) VALUES ('personal', %s) RETURNING id", (user_id,))
            result = cur.fetchone()[0]
    conn.commit()
    return result


@pytest.fixture()
def redis_client():
    client = event_consumer._redis_client()
    client.flushdb()
    yield client
    client.flushdb()


def _make_delivery(conn, state, *, tenant_id, delivery_id, event_type, payload: dict, received_at=None) -> int:
    with conn.cursor() as cur:
        if received_at is None:
            cur.execute(
                """
                INSERT INTO webhook_deliveries (tenant_id, delivery_id, event_type, payload, status)
                VALUES (%s, %s, %s, %s, 'queued')
                RETURNING id
                """,
                (tenant_id, delivery_id, event_type, json.dumps(payload).encode()),
            )
        else:
            cur.execute(
                """
                INSERT INTO webhook_deliveries (tenant_id, delivery_id, event_type, payload, status, received_at)
                VALUES (%s, %s, %s, %s, 'queued', %s)
                RETURNING id
                """,
                (tenant_id, delivery_id, event_type, json.dumps(payload).encode(), received_at),
            )
        row_id = cur.fetchone()[0]
    conn.commit()
    state["delivery_ids"].append(row_id)
    return row_id


def _drop_info(conn, row_id):
    with conn.cursor() as cur:
        cur.execute("SELECT status, drop_reason, drop_error FROM webhook_deliveries WHERE id = %s", (row_id,))
        return cur.fetchone()


def _entry_fields(row_id: int, event_type: str, tenant_id: int) -> dict:
    return {"delivery_row_id": str(row_id), "event_type": event_type, "tenant_id": str(tenant_id)}


class _FakeRedis:
    def __init__(self):
        self.acked = []

    def xack(self, *args, **kwargs):
        self.acked.append(args)

    def set(self, *args, **kwargs):  # the heartbeat published while waiting on a tenant lock
        self.published = args


def test_normalizes_a_push_event(pg_conn, tenant_id):
    conn, state = pg_conn
    row_id = _make_delivery(
        conn,
        state,
        tenant_id=tenant_id,
        delivery_id="d-push-1",
        event_type="push",
        payload={
            "ref": "refs/heads/main",
            "commits": [{"id": "abc"}, {"id": "def"}],
            "repository": {"full_name": "acme/widgets"},
            "sender": {"login": "octocat", "avatar_url": "https://example.com/a.png"},
        },
    )

    event_consumer._process_entry(conn, _FakeRedis(), "1-0", _entry_fields(row_id, "push", tenant_id))

    with conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute(
            "SELECT tenant_id, event_type, actor, actor_avatar, repo, summary FROM repo_events WHERE delivery_id = %s",
            ("d-push-1",),
        )
        row = cur.fetchone()
    assert row == (tenant_id, "push", "octocat", "https://example.com/a.png", "acme/widgets", "pushed 2 commits to main")

    with conn.cursor() as cur:
        cur.execute("SELECT status FROM webhook_deliveries WHERE id = %s", (row_id,))
        assert cur.fetchone()[0] == "processed"


@pytest.mark.parametrize(
    "event_type,payload,expected_summary",
    [
        (
            "pull_request",
            {"action": "opened", "number": 7, "pull_request": {"title": "Add widgets", "merged": False}},
            "opened PR #7: Add widgets",
        ),
        (
            "pull_request",
            {"action": "closed", "number": 7, "pull_request": {"title": "Add widgets", "merged": True}},
            "merged PR #7: Add widgets",
        ),
        (
            "issues",
            {"action": "opened", "issue": {"number": 3, "title": "Bug"}},
            "opened issue #3: Bug",
        ),
        (
            "release",
            {"action": "published", "release": {"tag_name": "v1.2.3"}},
            "created release v1.2.3",
        ),
        (
            "create",
            {"ref_type": "branch", "ref": "feature-x"},
            "created branch feature-x",
        ),
    ],
)
def test_normalizes_each_ingested_event_type(pg_conn, tenant_id, event_type, payload, expected_summary):
    conn, state = pg_conn
    # A payload-derived suffix keeps delivery_ids unique across cases sharing an event_type.
    delivery_id = f"d-{event_type}-{abs(hash(expected_summary))}"
    payload = {**payload, "repository": {"full_name": "acme/widgets"}, "sender": {"login": "octocat", "avatar_url": ""}}
    row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id=delivery_id, event_type=event_type, payload=payload)

    event_consumer._process_entry(conn, _FakeRedis(), "1-0", _entry_fields(row_id, event_type, tenant_id))

    with conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute("SELECT summary FROM repo_events WHERE delivery_id = %s", (delivery_id,))
        assert cur.fetchone()[0] == expected_summary


@pytest.mark.parametrize("action", ["created", "released", "edited", "deleted", None])
def test_release_actions_other_than_published_are_acked_without_an_event(pg_conn, tenant_id, action):
    conn, state = pg_conn
    delivery_id = f"d-release-skip-{action}"
    payload = {"release": {"tag_name": "v1"}, "repository": {"full_name": "acme/widgets"}, "sender": {"login": "octocat", "avatar_url": ""}}
    if action:
        payload["action"] = action
    row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id=delivery_id, event_type="release", payload=payload)

    event_consumer._process_entry(conn, _FakeRedis(), "1-0", _entry_fields(row_id, "release", tenant_id))

    with conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute("SELECT count(*) FROM repo_events WHERE delivery_id = %s", (delivery_id,))
        assert cur.fetchone()[0] == 0
        cur.execute("SELECT status FROM webhook_deliveries WHERE id = %s", (row_id,))
        assert cur.fetchone()[0] == "processed"


@pytest.mark.parametrize(
    "push, expected_rows",
    [
        ({"ref": "refs/heads/feature", "deleted": True, "commits": []}, 0),
        ({"ref": "refs/tags/v1.2.0", "created": True, "commits": []}, 0),
        ({"ref": "refs/tags/v1.2.0", "forced": True, "commits": [{}]}, 0),  # a moved tag
        ({"ref": "refs/heads/feature", "created": True, "commits": []}, 0),
        ({"ref": "refs/heads/feature", "created": True, "commits": [{}]}, 1),
        ({"ref": "refs/heads/feature", "forced": True, "commits": []}, 1),
        ({"ref": "refs/heads/feature", "deleted": False, "commits": []}, 1),
    ],
)
def test_a_push_that_only_creates_or_deletes_a_ref_is_acked_without_an_event(pg_conn, tenant_id, push, expected_rows):
    conn, state = pg_conn
    repo = f"acme/ref-{uuid.uuid4().hex[:8]}"  # unique per run: rows persist
    delivery_id = f"d-push-ref-{repo}"
    payload = {
        **push,
        "repository": {"full_name": repo}, "sender": {"login": "octocat", "avatar_url": ""},
    }
    row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id=delivery_id, event_type="push", payload=payload)

    event_consumer._process_entry(conn, _FakeRedis(), "1-0", _entry_fields(row_id, "push", tenant_id))

    with conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute("SELECT count(*) FROM repo_events WHERE delivery_id = %s", (delivery_id,))
        assert cur.fetchone()[0] == expected_rows
        cur.execute("SELECT coalesce(sum(count), 0) FROM repo_event_daily_counts WHERE repo = %s AND event_type = 'push'", (repo,))
        assert cur.fetchone()[0] == expected_rows
        cur.execute("SELECT status FROM webhook_deliveries WHERE id = %s", (row_id,))
        assert cur.fetchone()[0] == "processed"


@pytest.mark.parametrize(
    "login, bots",
    [("octocat", 0), ("dependabot[bot]", 1), ("Renovate[BOT]", 1), ("bot-lover", 0)],
)
def test_the_daily_rollup_counts_bot_pushes_separately(pg_conn, tenant_id, login, bots):
    conn, state = pg_conn
    repo = f"acme/bots-{uuid.uuid4().hex[:8]}"  # unique per run: rows persist
    payload = {
        "ref": "refs/heads/main", "commits": [{}], "repository": {"full_name": repo},
        "sender": {"login": login, "avatar_url": ""},
    }
    row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id=f"d-bot-{repo}", event_type="push", payload=payload)

    event_consumer._process_entry(conn, _FakeRedis(), "1-0", _entry_fields(row_id, "push", tenant_id))

    with conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute("SELECT count, bot_count FROM repo_event_daily_counts WHERE repo = %s AND event_type = 'push'", (repo,))
        assert cur.fetchone() == (1, bots)


def test_a_second_push_on_the_same_day_adds_to_both_counters(pg_conn, tenant_id):
    conn, _state = pg_conn
    repo = f"acme/mixed-{uuid.uuid4().hex[:8]}"
    at = datetime(2026, 8, 21, 9, 0, tzinfo=timezone.utc)
    with conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        for i, actor in enumerate(["octocat", "dependabot[bot]", "github-actions[bot]"]):
            repo_events_store.insert_event_and_upsert_daily_count(
                cur, tenant_id=tenant_id, delivery_id=f"d-mixed-{repo}-{i}", event_type="push", actor=actor,
                actor_avatar="", repo=repo, summary="pushed", occurred_at=at,
            )
        cur.execute("SELECT count, bot_count FROM repo_event_daily_counts WHERE repo = %s AND event_type = 'push'", (repo,))
        assert cur.fetchone() == (3, 2)
    conn.commit()


def _consume_push_after_backfill(pg_conn, tenant_id, *, backfilled: int, webhooks: int):
    """Store `backfilled` backfill rows for one push at the delivery's receive time, then consume `webhooks`
    webhook deliveries of it. Returns (repo_events rows, daily count) for the repo."""
    conn, state = pg_conn
    repo = f"acme/twin-{uuid.uuid4().hex[:8]}"  # unique per run: rows persist
    received = datetime(2026, 8, 21, 0, 30, tzinfo=timezone.utc)
    payload = {"ref": "refs/heads/main", "commits": [{}], "repository": {"full_name": repo}, "sender": {"login": "octocat", "avatar_url": ""}}
    with conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        for i in range(backfilled):
            repo_events_store.insert_event_and_upsert_daily_count(
                cur, tenant_id=tenant_id, delivery_id=f"backfill:{repo}:{i}", event_type="push", actor="octocat",
                actor_avatar="", repo=repo, summary="pushed 1 commit to main", occurred_at=received,
            )
    conn.commit()
    for i in range(webhooks):
        row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id=f"d-twin-{repo}-{i}", event_type="push", payload=payload, received_at=received)
        event_consumer._process_entry(conn, _FakeRedis(), f"{i + 1}-0", _entry_fields(row_id, "push", tenant_id))
    with conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute("SELECT count(*) FROM repo_events WHERE repo = %s", (repo,))
        rows = cur.fetchone()[0]
        cur.execute("SELECT coalesce(sum(count), 0) FROM repo_event_daily_counts WHERE repo = %s AND event_type = 'push'", (repo,))
        return rows, cur.fetchone()[0]


def test_a_webhook_consumed_after_its_backfilled_twin_is_not_counted_again(pg_conn, tenant_id):
    # Deliveries adopted at install time are consumed after the install backfill already stored the event (#1388).
    assert _consume_push_after_backfill(pg_conn, tenant_id, backfilled=1, webhooks=1) == (1, 1)


def test_a_lone_backfilled_row_hides_only_one_of_two_webhook_events(pg_conn, tenant_id):
    assert _consume_push_after_backfill(pg_conn, tenant_id, backfilled=1, webhooks=2) == (2, 2)


def test_a_webhook_with_no_backfilled_twin_is_still_counted(pg_conn, tenant_id):
    assert _consume_push_after_backfill(pg_conn, tenant_id, backfilled=0, webhooks=1) == (1, 1)


def test_a_dropped_delivery_is_acked_without_writing_an_event(pg_conn, tenant_id):
    conn, state = pg_conn
    payload = {"repository": {"full_name": "acme/widgets"}, "sender": {"login": "octocat", "avatar_url": ""}, "ref_type": "tag", "ref": "v1"}
    row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-dropped-1", event_type="create", payload=payload)
    with conn.cursor() as cur:
        cur.execute("UPDATE webhook_deliveries SET status = 'dropped' WHERE id = %s", (row_id,))
    conn.commit()

    event_consumer._process_entry(conn, _FakeRedis(), "1-0", _entry_fields(row_id, "create", tenant_id))

    with conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute("SELECT count(*) FROM repo_events WHERE delivery_id = 'd-dropped-1'")
        assert cur.fetchone()[0] == 0
        cur.execute("SELECT status FROM webhook_deliveries WHERE id = %s", (row_id,))
        assert cur.fetchone()[0] == "dropped"


def test_a_redelivery_of_a_processed_entry_after_an_uninstall_purge_does_not_put_the_rows_back(pg_conn, tenant_id):
    """The XACK after the commit can fail, so an entry may come back after the API purged the tenant's rows."""
    conn, state = pg_conn
    payload = {"repository": {"full_name": "acme/widgets"}, "sender": {"login": "octocat", "avatar_url": ""}, "ref_type": "tag", "ref": "v1"}
    row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-redelivered-1", event_type="create", payload=payload)
    redis_client = _FakeRedis()
    event_consumer._process_entry(conn, redis_client, "1-0", _entry_fields(row_id, "create", tenant_id))
    with conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute("SELECT status FROM webhook_deliveries WHERE id = %s", (row_id,))
        assert cur.fetchone()[0] == "processed"
        cur.execute("DELETE FROM repo_events WHERE delivery_id = 'd-redelivered-1'")  # what the purge does
    conn.commit()

    event_consumer._process_entry(conn, redis_client, "1-0", _entry_fields(row_id, "create", tenant_id))

    with conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute("SELECT count(*) FROM repo_events WHERE delivery_id = 'd-redelivered-1'")
        assert cur.fetchone()[0] == 0


@pytest.mark.parametrize(
    "event_type,payload,table",
    [
        ("create", {"ref_type": "tag", "ref": "v1"}, "repo_events"),
        ("dependabot_alert", {"action": "created", "alert": {"number": 1, "state": "open"}}, "security_alerts"),
        ("organization", {"action": "member_added", "membership": {"user": {"login": "octocat", "id": 5}}}, "org_members"),
    ],
)
@pytest.mark.parametrize("change", ["status = 'dropped'", "tenant_id = NULL"])
def test_a_delivery_taken_from_the_tenant_between_the_read_and_the_write_writes_nothing(
    pg_conn, tenant_id, monkeypatch, event_type, payload, table, change
):
    # After the consumer read a delivery as queued, the uninstall purge can drop it (#1324), or the API can hand
    # it back because Redis failed (#2289); the write step re-checks under a row lock.
    conn, state = pg_conn
    is_live = event_consumer._delivery_is_live

    def change_then_check(cur, row_id, tenant):
        cur.execute(f"UPDATE webhook_deliveries SET {change} WHERE id = %s", (row_id,))
        conn.commit()
        return is_live(cur, row_id, tenant)

    monkeypatch.setattr(event_consumer, "_delivery_is_live", change_then_check)
    payload = {**payload, "repository": {"full_name": "acme/widgets"}, "sender": {"login": "octocat", "avatar_url": ""}}
    row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id=f"d-race-{event_type}", event_type=event_type, payload=payload)
    def count():
        with conn.cursor() as cur:
            cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
            cur.execute(f"SELECT count(*) FROM {table} WHERE tenant_id = %s", (tenant_id,))
            return cur.fetchone()[0]

    before = count()

    event_consumer._process_entry(conn, _FakeRedis(), "1-0", _entry_fields(row_id, event_type, tenant_id))

    assert count() == before
    with conn.cursor() as cur:
        cur.execute("SELECT status FROM webhook_deliveries WHERE id = %s", (row_id,))
        assert cur.fetchone()[0] == ("dropped" if "dropped" in change else "queued")


def test_processing_the_same_delivery_twice_is_idempotent(pg_conn, tenant_id):
    conn, state = pg_conn
    payload = {"repository": {"full_name": "acme/widgets"}, "sender": {"login": "octocat", "avatar_url": ""}, "ref_type": "tag", "ref": "v1"}
    row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-dedupe-1", event_type="create", payload=payload)

    fields = _entry_fields(row_id, "create", tenant_id)
    event_consumer._process_entry(conn, _FakeRedis(), "1-0", fields)
    event_consumer._process_entry(conn, _FakeRedis(), "2-0", fields)  # simulates a redelivery/reprocess

    with conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute("SELECT count(*) FROM repo_events WHERE delivery_id = %s", ("d-dedupe-1",))
        assert cur.fetchone()[0] == 1


def _daily_count(conn, tenant_id, repo, event_type, day):
    with conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute(
            "SELECT count FROM repo_event_daily_counts WHERE tenant_id = %s AND repo = %s AND event_type = %s AND day = %s",
            (tenant_id, repo, event_type, day),
        )
        row = cur.fetchone()
    return row[0] if row else None


def test_aggregates_a_daily_count_on_insert(pg_conn, tenant_id):
    conn, state = pg_conn
    received_at = datetime(2026, 8, 21, 10, 0, tzinfo=timezone.utc)
    payload = {"repository": {"full_name": "acme/agg-fresh"}, "sender": {"login": "octocat", "avatar_url": ""}, "ref_type": "tag", "ref": "v1"}
    row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-agg-fresh-1", event_type="create", payload=payload, received_at=received_at)

    event_consumer._process_entry(conn, _FakeRedis(), "1-0", _entry_fields(row_id, "create", tenant_id))

    assert _daily_count(conn, tenant_id, "acme/agg-fresh", "create", received_at.date()) == 1


def test_aggregates_increment_on_a_second_distinct_event_same_day(pg_conn, tenant_id):
    conn, state = pg_conn
    received_at = datetime(2026, 8, 21, 11, 0, tzinfo=timezone.utc)
    payload_a = {"repository": {"full_name": "acme/agg-increment"}, "sender": {"login": "octocat", "avatar_url": ""}, "ref_type": "tag", "ref": "v1"}
    payload_b = {"repository": {"full_name": "acme/agg-increment"}, "sender": {"login": "octocat", "avatar_url": ""}, "ref_type": "tag", "ref": "v2"}
    row_a = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-agg-increment-1", event_type="create", payload=payload_a, received_at=received_at)
    row_b = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-agg-increment-2", event_type="create", payload=payload_b, received_at=received_at)

    event_consumer._process_entry(conn, _FakeRedis(), "1-0", _entry_fields(row_a, "create", tenant_id))
    event_consumer._process_entry(conn, _FakeRedis(), "2-0", _entry_fields(row_b, "create", tenant_id))

    assert _daily_count(conn, tenant_id, "acme/agg-increment", "create", received_at.date()) == 2


def test_aggregates_unchanged_when_the_same_delivery_is_reprocessed(pg_conn, tenant_id):
    conn, state = pg_conn
    received_at = datetime(2026, 8, 21, 12, 0, tzinfo=timezone.utc)
    payload = {"repository": {"full_name": "acme/agg-dedupe"}, "sender": {"login": "octocat", "avatar_url": ""}, "ref_type": "tag", "ref": "v1"}
    row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-agg-dedupe-1", event_type="create", payload=payload, received_at=received_at)

    fields = _entry_fields(row_id, "create", tenant_id)
    event_consumer._process_entry(conn, _FakeRedis(), "1-0", fields)
    event_consumer._process_entry(conn, _FakeRedis(), "2-0", fields)  # simulates a redelivery/reprocess

    assert _daily_count(conn, tenant_id, "acme/agg-dedupe", "create", received_at.date()) == 1


def test_aggregates_separate_days_produce_separate_rows(pg_conn, tenant_id):
    conn, state = pg_conn
    day_one = datetime(2026, 8, 20, 23, 0, tzinfo=timezone.utc)
    day_two = datetime(2026, 8, 21, 1, 0, tzinfo=timezone.utc)
    payload_a = {"repository": {"full_name": "acme/agg-days"}, "sender": {"login": "octocat", "avatar_url": ""}, "ref_type": "tag", "ref": "v1"}
    payload_b = {"repository": {"full_name": "acme/agg-days"}, "sender": {"login": "octocat", "avatar_url": ""}, "ref_type": "tag", "ref": "v2"}
    row_a = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-agg-days-1", event_type="create", payload=payload_a, received_at=day_one)
    row_b = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-agg-days-2", event_type="create", payload=payload_b, received_at=day_two)

    event_consumer._process_entry(conn, _FakeRedis(), "1-0", _entry_fields(row_a, "create", tenant_id))
    event_consumer._process_entry(conn, _FakeRedis(), "2-0", _entry_fields(row_b, "create", tenant_id))

    assert _daily_count(conn, tenant_id, "acme/agg-days", "create", day_one.date()) == 1
    assert _daily_count(conn, tenant_id, "acme/agg-days", "create", day_two.date()) == 1


def test_aggregates_use_the_utc_day_regardless_of_session_timezone(pg_conn, tenant_id):
    conn, state = pg_conn
    # 00:30 UTC Aug 21 is Aug 20 in America/Los_Angeles; the day must bucket by UTC, not
    # the session TimeZone psycopg returns timestamptz in.
    received_at = datetime(2026, 8, 21, 0, 30, tzinfo=timezone.utc)
    payload = {"repository": {"full_name": "acme/agg-tz"}, "sender": {"login": "octocat", "avatar_url": ""}, "ref_type": "tag", "ref": "v1"}
    row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-agg-tz-1", event_type="create", payload=payload, received_at=received_at)

    with conn.cursor() as cur:
        cur.execute("SET TIME ZONE 'America/Los_Angeles'")
    event_consumer._process_entry(conn, _FakeRedis(), "1-0", _entry_fields(row_id, "create", tenant_id))

    assert _daily_count(conn, tenant_id, "acme/agg-tz", "create", received_at.date()) == 1  # UTC day, not LA day (Aug 20)


def test_null_tenant_delivery_is_skipped_not_normalized(pg_conn):
    conn, state = pg_conn
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO webhook_deliveries (tenant_id, delivery_id, event_type, payload, status)
            VALUES (NULL, %s, 'issues', %s, 'queued')
            RETURNING id
            """,
            ("d-no-tenant-1", json.dumps({"repository": {"full_name": "acme/widgets"}}).encode()),
        )
        row_id = cur.fetchone()[0]
    conn.commit()
    state["delivery_ids"].append(row_id)

    redis_client = _FakeRedis()
    event_consumer._process_entry(conn, redis_client, "1-0", {"delivery_row_id": str(row_id), "event_type": "issues", "tenant_id": ""})

    assert len(redis_client.acked) == 1  # acked so it doesn't sit pending forever
    with conn.cursor() as cur:
        # Absence check, so the unset app.tenant_id under RLS doesn't matter.
        cur.execute("SELECT count(*) FROM repo_events WHERE delivery_id = %s", ("d-no-tenant-1",))
        assert cur.fetchone()[0] == 0
        cur.execute("SELECT status FROM webhook_deliveries WHERE id = %s", (row_id,))
        assert cur.fetchone()[0] == "queued"  # left as-is, not marked processed


def _security_alert(conn, tenant_id, repo, kind, number):
    with conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute(
            "SELECT state, severity, details, created_at, updated_at FROM security_alerts "
            "WHERE tenant_id = %s AND repo = %s AND kind = %s AND number = %s",
            (tenant_id, repo, kind, number),
        )
        return cur.fetchone()


_ALERT_PAYLOADS = [
    (
        "dependabot_alert",
        "dependabot",
        {
            "action": "created",
            "repository": {"full_name": "acme/widgets"},
            "sender": {"login": "octocat"},
            "alert": {
                "number": 7,
                "state": "open",
                "security_advisory": {"severity": "high"},
                "dependency": {"package": {"name": "lodash"}},
                "created_at": "2026-08-20T10:00:00Z",
                "updated_at": "2026-08-20T10:00:00Z",
            },
        },
    ),
    (
        "code_scanning_alert",
        "code_scanning",
        {
            "action": "created",
            "repository": {"full_name": "acme/widgets"},
            "sender": {"login": "octocat"},
            "alert": {
                "number": 3,
                "state": "open",
                "rule": {"id": "js/sql-injection", "severity": "error", "security_severity_level": "high"},
                "tool": {"name": "CodeQL"},
                "created_at": "2026-08-20T11:00:00Z",
                "updated_at": "2026-08-20T11:00:00Z",
            },
        },
    ),
    (
        "secret_scanning_alert",
        "secret_scanning",
        {
            "action": "created",
            "repository": {"full_name": "acme/widgets"},
            "sender": {"login": "octocat"},
            "alert": {
                "number": 1,
                "secret_type": "github_personal_access_token",
                "secret_type_display_name": "GitHub Personal Access Token",
                "created_at": "2026-08-20T12:00:00Z",
                "updated_at": "2026-08-20T12:00:00Z",
            },
        },
    ),
]


@pytest.mark.parametrize("event_type,kind,payload", _ALERT_PAYLOADS)
def test_normalizes_each_security_alert_kind_into_security_alerts(event_type, kind, payload, pg_conn, tenant_id):
    conn, state = pg_conn
    number = payload["alert"]["number"]
    row_id = _make_delivery(
        conn, state, tenant_id=tenant_id, delivery_id=f"d-{event_type}-1", event_type=event_type, payload=payload
    )

    redis_client = _FakeRedis()
    event_consumer._process_entry(conn, redis_client, "1-0", _entry_fields(row_id, event_type, tenant_id))

    assert redis_client.acked == [(event_consumer._STREAM_KEY, event_consumer._GROUP_NAME, "1-0")]
    row = _security_alert(conn, tenant_id, "acme/widgets", kind, number)
    assert row is not None
    state_col, severity, details, created_at, updated_at = row
    assert state_col == "open"
    assert created_at == event_consumer._parse_alert_timestamp(payload["alert"]["created_at"], None)
    with conn.cursor() as cur:
        cur.execute("SELECT status FROM webhook_deliveries WHERE id = %s", (row_id,))
        assert cur.fetchone()[0] == "processed"


def test_code_scanning_severity_prefers_the_security_severity_tier(pg_conn, tenant_id):
    conn, state = pg_conn
    base = _ALERT_PAYLOADS[1][2]

    def with_rule(rule, number):
        return {**base, "alert": {**base["alert"], "number": number, "rule": rule}}

    cases = [
        (30, {"id": "js/sql-injection", "severity": "error", "security_severity_level": "critical"}, "critical"),
        (31, {"id": "js/unused-var", "severity": "warning", "security_severity_level": None}, "warning"),
        (32, {"id": "js/style", "severity": "note"}, "note"),
    ]
    for n, (number, rule, _) in enumerate(cases):
        row_id = _make_delivery(
            conn, state, tenant_id=tenant_id, delivery_id=f"d-cs-severity-{number}",
            event_type="code_scanning_alert", payload=with_rule(rule, number),
        )
        event_consumer._process_entry(
            conn, _FakeRedis(), f"{n + 1}-0", _entry_fields(row_id, "code_scanning_alert", tenant_id)
        )
    for number, _, expected in cases:
        assert _security_alert(conn, tenant_id, "acme/widgets", "code_scanning", number)[1] == expected


def test_security_alert_severity_and_details_are_kind_specific(pg_conn, tenant_id):
    conn, state = pg_conn
    dependabot_payload = _ALERT_PAYLOADS[0][2]
    row_id = _make_delivery(
        conn, state, tenant_id=tenant_id, delivery_id="d-dependabot-severity-1", event_type="dependabot_alert", payload=dependabot_payload
    )
    event_consumer._process_entry(conn, _FakeRedis(), "1-0", _entry_fields(row_id, "dependabot_alert", tenant_id))
    _, severity, details, _, _ = _security_alert(conn, tenant_id, "acme/widgets", "dependabot", 7)
    assert severity == "high"
    assert details["dependency"]["package"]["name"] == "lodash"

    secret_payload = _ALERT_PAYLOADS[2][2]
    row_id_2 = _make_delivery(
        conn, state, tenant_id=tenant_id, delivery_id="d-secret-severity-1", event_type="secret_scanning_alert", payload=secret_payload
    )
    event_consumer._process_entry(conn, _FakeRedis(), "2-0", _entry_fields(row_id_2, "secret_scanning_alert", tenant_id))
    _, severity_2, details_2, _, _ = _security_alert(conn, tenant_id, "acme/widgets", "secret_scanning", 1)
    assert severity_2 is None  # secret-scanning alerts carry no severity in GitHub's payload
    assert details_2["secret_type"] == "github_personal_access_token"
    assert details_2["resolution"] is None  # not yet resolved on the initial "created" webhook


def test_redelivered_security_alert_updates_state_instead_of_duplicating(pg_conn, tenant_id):
    conn, state = pg_conn
    payload = {
        "action": "created",
        "repository": {"full_name": "acme/widgets"},
        "sender": {"login": "octocat"},
        "alert": {
            "number": 42,
            "state": "open",
            "security_advisory": {"severity": "critical"},
            "dependency": {},
            "created_at": "2026-08-20T09:00:00Z",
            "updated_at": "2026-08-20T09:00:00Z",
        },
    }
    row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-alert-dismiss-1", event_type="dependabot_alert", payload=payload)
    event_consumer._process_entry(conn, _FakeRedis(), "1-0", _entry_fields(row_id, "dependabot_alert", tenant_id))

    dismissed_payload = {**payload, "action": "dismissed", "alert": {**payload["alert"], "state": "dismissed", "updated_at": "2026-08-21T09:00:00Z"}}
    row_id_2 = _make_delivery(
        conn, state, tenant_id=tenant_id, delivery_id="d-alert-dismiss-2", event_type="dependabot_alert", payload=dismissed_payload
    )
    event_consumer._process_entry(conn, _FakeRedis(), "2-0", _entry_fields(row_id_2, "dependabot_alert", tenant_id))

    with conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute(
            "SELECT count(*) FROM security_alerts WHERE tenant_id = %s AND repo = %s AND kind = %s AND number = %s",
            (tenant_id, "acme/widgets", "dependabot", 42),
        )
        assert cur.fetchone()[0] == 1  # one row, upserted, not duplicated
    row = _security_alert(conn, tenant_id, "acme/widgets", "dependabot", 42)
    assert row[0] == "dismissed"


def test_out_of_order_security_alert_delivery_does_not_overwrite_newer_state(pg_conn, tenant_id):
    conn, state = pg_conn
    fresh_payload = {
        "action": "dismissed",
        "repository": {"full_name": "acme/widgets"},
        "sender": {"login": "octocat"},
        "alert": {
            "number": 42,
            "state": "dismissed",
            "security_advisory": {"severity": "critical"},
            "dependency": {},
            "created_at": "2026-08-20T09:00:00Z",
            "updated_at": "2026-08-21T09:00:00Z",
        },
    }
    row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-alert-fresh", event_type="dependabot_alert", payload=fresh_payload)
    event_consumer._process_entry(conn, _FakeRedis(), "1-0", _entry_fields(row_id, "dependabot_alert", tenant_id))

    # Simulates a late, stale "open" arriving after a newer "dismissed".
    stale_payload = {**fresh_payload, "action": "created", "alert": {**fresh_payload["alert"], "state": "open", "updated_at": "2026-08-20T09:00:00Z"}}
    row_id_2 = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-alert-stale", event_type="dependabot_alert", payload=stale_payload)
    event_consumer._process_entry(conn, _FakeRedis(), "2-0", _entry_fields(row_id_2, "dependabot_alert", tenant_id))

    row = _security_alert(conn, tenant_id, "acme/widgets", "dependabot", 42)
    assert row[0] == "dismissed"  # the stale "open" delivery must not have overwritten this


def test_code_scanning_alert_with_null_state_is_processed_without_touching_alerts(pg_conn, tenant_id):
    conn, state = pg_conn
    base = _ALERT_PAYLOADS[1][2]
    # Unique per run: security_alerts rows outlive the test.
    repo = f"acme/null-state-{uuid.uuid4().hex[:8]}"
    payload = {**base, "repository": {**base["repository"], "full_name": repo}, "alert": {**base["alert"], "number": 2142}}
    outside = {**payload, "alert": {**payload["alert"], "state": None, "updated_at": "2026-08-25T11:00:00Z"}}

    def deliver(delivery_id, body, entry_id):
        row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id=delivery_id, event_type="code_scanning_alert", payload=body)
        redis_client = _FakeRedis()
        event_consumer._process_entry(conn, redis_client, entry_id, _entry_fields(row_id, "code_scanning_alert", tenant_id))
        assert len(redis_client.acked) == 1
        with conn.cursor() as cur:
            cur.execute("SELECT status FROM webhook_deliveries WHERE id = %s", (row_id,))
            assert cur.fetchone()[0] == "processed"

    deliver("d-null-state-1", outside, "1-0")
    assert _security_alert(conn, tenant_id, repo, "code_scanning", 2142) is None

    deliver("d-null-state-2", payload, "2-0")
    before = _security_alert(conn, tenant_id, repo, "code_scanning", 2142)
    deliver("d-null-state-3", outside, "3-0")
    assert _security_alert(conn, tenant_id, repo, "code_scanning", 2142) == before


def test_security_alert_with_missing_alert_number_is_dropped_not_crashed(pg_conn, tenant_id):
    conn, state = pg_conn
    payload = {"repository": {"full_name": "acme/widgets"}, "sender": {"login": "octocat"}, "alert": {"state": "open"}}
    row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-alert-no-number-1", event_type="dependabot_alert", payload=payload)

    redis_client = _FakeRedis()
    event_consumer._process_entry(conn, redis_client, "1-0", _entry_fields(row_id, "dependabot_alert", tenant_id))

    assert len(redis_client.acked) == 1
    with conn.cursor() as cur:
        cur.execute("SELECT status FROM webhook_deliveries WHERE id = %s", (row_id,))
        assert cur.fetchone()[0] == "dropped"
        assert _drop_info(conn, row_id) == ("dropped", "missing_fields", "No repository.full_name or alert.number")


def test_unknown_stream_entry_missing_delivery_row_id_is_dropped_not_crashed(pg_conn):
    conn, _state = pg_conn
    redis_client = _FakeRedis()

    event_consumer._process_entry(conn, redis_client, "1-0", {"event_type": "push"})

    assert len(redis_client.acked) == 1


def test_stream_entry_referencing_a_missing_webhook_delivery_row_is_dropped(pg_conn):
    conn, _state = pg_conn
    redis_client = _FakeRedis()

    event_consumer._process_entry(conn, redis_client, "1-0", {"delivery_row_id": "999999999", "event_type": "push", "tenant_id": ""})

    assert len(redis_client.acked) == 1


def test_full_loop_reads_from_redis_and_reclaims_a_crashed_consumers_entry(pg_conn, tenant_id, redis_client):
    conn, state = pg_conn
    payload = {"repository": {"full_name": "acme/widgets"}, "sender": {"login": "octocat", "avatar_url": ""}, "ref_type": "tag", "ref": "v2"}
    row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-e2e-1", event_type="create", payload=payload)

    event_consumer._ensure_group(redis_client)
    redis_client.xadd(event_consumer._STREAM_KEY, _entry_fields(row_id, "create", tenant_id))

    # Simulate a crashed consumer: read (claims it) but never ack.
    resp = redis_client.xreadgroup(event_consumer._GROUP_NAME, "dead-consumer", {event_consumer._STREAM_KEY: ">"}, count=10)
    assert len(resp) == 1

    # idle=0 reclaims it immediately instead of waiting _RECLAIM_IDLE_MS.
    original_idle = event_consumer._RECLAIM_IDLE_MS
    event_consumer._RECLAIM_IDLE_MS = 0
    try:
        event_consumer._sweep_pending(conn, redis_client)
    finally:
        event_consumer._RECLAIM_IDLE_MS = original_idle

    with conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute("SELECT count(*) FROM repo_events WHERE delivery_id = %s", ("d-e2e-1",))
        assert cur.fetchone()[0] == 1


def test_summarize_unknown_event_type_returns_the_event_type_itself():
    assert event_consumer._summarize("deployment", {}) == "deployment"


def test_normalize_returns_none_when_repository_full_name_is_missing():
    assert event_consumer._normalize("push", {"sender": {"login": "octocat"}}, None) is None


def test_parse_alert_timestamp_falls_back_on_missing_or_malformed_value():
    fallback = datetime(2026, 1, 1, tzinfo=timezone.utc)
    assert event_consumer._parse_alert_timestamp(None, fallback) == fallback
    assert event_consumer._parse_alert_timestamp("not-a-real-timestamp", fallback) == fallback


def test_rollback_quietly_clears_the_transaction():
    conn = MagicMock()
    event_consumer._rollback_quietly(conn)
    conn.rollback.assert_called_once_with()


def test_rollback_quietly_swallows_a_failing_rollback():
    conn = MagicMock()
    conn.rollback.side_effect = psycopg.OperationalError("connection already gone")
    # Must not raise -- the outer loop reconnects on a dead connection.
    event_consumer._rollback_quietly(conn)
    conn.rollback.assert_called_once_with()


def _org_member(conn, tenant_id, login):
    with conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute("SELECT avatar_url, role FROM org_members WHERE tenant_id = %s AND login = %s", (tenant_id, login))
        return cur.fetchone()


def _repo_collaborator(conn, tenant_id, repo, login):
    with conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute(
            "SELECT permission, source, is_outside_collaborator FROM repo_collaborators "
            "WHERE tenant_id = %s AND repo = %s AND login = %s",
            (tenant_id, repo, login),
        )
        return cur.fetchone()


def test_organization_member_added_upserts_org_member(pg_conn, tenant_id):
    conn, state = pg_conn
    payload = {
        "action": "member_added",
        "membership": {"role": "admin", "user": {"login": "octocat", "avatar_url": "https://example.com/o.png"}},
    }
    row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-org-member-added-1", event_type="organization", payload=payload)

    redis_client = _FakeRedis()
    event_consumer._process_entry(conn, redis_client, "1-0", _entry_fields(row_id, "organization", tenant_id))

    assert redis_client.acked == [(event_consumer._STREAM_KEY, event_consumer._GROUP_NAME, "1-0")]
    row = _org_member(conn, tenant_id, "octocat")
    assert row == ("https://example.com/o.png", "admin")
    with conn.cursor() as cur:
        cur.execute("SELECT status FROM webhook_deliveries WHERE id = %s", (row_id,))
        assert cur.fetchone()[0] == "processed"


def test_organization_member_added_with_explicit_null_role_and_avatar_falls_back(pg_conn, tenant_id):
    conn, state = pg_conn
    payload = {
        "action": "member_added",
        "membership": {"role": None, "user": {"login": "null-fields", "avatar_url": None}},
    }
    row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-org-null-role-1", event_type="organization", payload=payload)

    redis_client = _FakeRedis()
    event_consumer._process_entry(conn, redis_client, "1-0", _entry_fields(row_id, "organization", tenant_id))

    assert redis_client.acked == [(event_consumer._STREAM_KEY, event_consumer._GROUP_NAME, "1-0")]
    row = _org_member(conn, tenant_id, "null-fields")
    assert row == ("", "member")
    with conn.cursor() as cur:
        cur.execute("SELECT status FROM webhook_deliveries WHERE id = %s", (row_id,))
        assert cur.fetchone()[0] == "processed"


def test_organization_member_removed_deletes_org_member(pg_conn, tenant_id):
    conn, state = pg_conn
    added_payload = {
        "action": "member_added",
        "membership": {"role": "member", "user": {"login": "removeme", "avatar_url": ""}},
    }
    row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-org-member-remove-1", event_type="organization", payload=added_payload)
    event_consumer._process_entry(conn, _FakeRedis(), "1-0", _entry_fields(row_id, "organization", tenant_id))
    assert _org_member(conn, tenant_id, "removeme") is not None

    removed_payload = {"action": "member_removed", "membership": {"user": {"login": "removeme"}}}
    row_id_2 = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-org-member-remove-2", event_type="organization", payload=removed_payload)
    event_consumer._process_entry(conn, _FakeRedis(), "2-0", _entry_fields(row_id_2, "organization", tenant_id))

    assert _org_member(conn, tenant_id, "removeme") is None


def test_organization_member_removed_revokes_github_sourced_membership_only(pg_conn, tenant_id):
    conn, state = pg_conn
    with conn.cursor() as cur:
        user_ids = []
        for email, gh_id in (("s4-revoke-gh@example.com", 947_001), ("s4-revoke-inv@example.com", 947_002)):
            cur.execute("INSERT INTO users (email, github_user_id) VALUES (%s, %s) RETURNING id", (email, gh_id))
            user_ids.append(cur.fetchone()[0])
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute(
            "INSERT INTO memberships (tenant_id, user_id, role, source) VALUES (%s, %s, 'admin', 'github'), (%s, %s, 'admin', 'invite')",  # a second admin: the last one is never revoked
            (tenant_id, user_ids[0], tenant_id, user_ids[1]),
        )
    conn.commit()
    try:
        for i, (login, gh_id) in enumerate((("revoke-gh", 947_001), ("revoke-inv", 947_002))):
            payload = {"action": "member_removed", "membership": {"user": {"login": login, "id": gh_id}}}
            row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id=f"d-org-revoke-{i}", event_type="organization", payload=payload)
            event_consumer._process_entry(conn, _FakeRedis(), f"{i + 1}-0", _entry_fields(row_id, "organization", tenant_id))

        with conn.cursor() as cur:
            cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
            cur.execute("SELECT user_id FROM memberships WHERE user_id = ANY(%s)", (user_ids,))
            assert [r[0] for r in cur.fetchall()] == [user_ids[1]]
            cur.execute(
                "SELECT target FROM audit_logs WHERE action = 'membership.github_revoked' AND tenant_id = %s "
                "AND target IN ('revoke-gh', 'revoke-inv')",
                (tenant_id,),
            )
            assert [r[0] for r in cur.fetchall()] == ["revoke-gh"]
    finally:
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
            cur.execute("DELETE FROM memberships WHERE user_id = ANY(%s)", (user_ids,))
            cur.execute("DELETE FROM users WHERE id = ANY(%s)", (user_ids,))
        conn.commit()
        _purge_audit_logs("action = 'membership.github_revoked' AND target IN ('revoke-gh', 'revoke-inv')", ())


def test_organization_member_invited_is_a_noop_for_org_members(pg_conn, tenant_id):
    conn, state = pg_conn
    payload = {"action": "member_invited", "membership": {"user": {"login": "pending-invite"}}}
    row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-org-invited-1", event_type="organization", payload=payload)

    redis_client = _FakeRedis()
    event_consumer._process_entry(conn, redis_client, "1-0", _entry_fields(row_id, "organization", tenant_id))

    assert redis_client.acked == [(event_consumer._STREAM_KEY, event_consumer._GROUP_NAME, "1-0")]
    assert _org_member(conn, tenant_id, "pending-invite") is None
    with conn.cursor() as cur:
        cur.execute("SELECT status FROM webhook_deliveries WHERE id = %s", (row_id,))
        assert cur.fetchone()[0] == "processed"


def test_redelivered_member_added_does_not_overwrite_role(pg_conn, tenant_id):
    conn, state = pg_conn
    payload = {"action": "member_added", "membership": {"role": "admin", "user": {"login": "stable-role", "avatar_url": "https://example.com/a.png"}}}
    row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-org-role-1", event_type="organization", payload=payload)
    event_consumer._process_entry(conn, _FakeRedis(), "1-0", _entry_fields(row_id, "organization", tenant_id))

    # A redelivery must not clobber a role the reconciliation poll may have corrected.
    redelivered_payload = {"action": "member_added", "membership": {"role": "member", "user": {"login": "stable-role", "avatar_url": "https://example.com/b.png"}}}
    row_id_2 = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-org-role-2", event_type="organization", payload=redelivered_payload)
    event_consumer._process_entry(conn, _FakeRedis(), "2-0", _entry_fields(row_id_2, "organization", tenant_id))

    row = _org_member(conn, tenant_id, "stable-role")
    assert row == ("https://example.com/b.png", "admin")  # avatar refreshed, role untouched


def test_out_of_order_member_removed_does_not_delete_a_newer_repo_collaborator(pg_conn, tenant_id):
    # Simulates a stale (earlier received_at) "removed" processed after a newer "added";
    # it must not delete the newer grant.
    conn, state = pg_conn
    earlier = datetime(2026, 8, 20, 10, 0, tzinfo=timezone.utc)
    later = datetime(2026, 8, 20, 11, 0, tzinfo=timezone.utc)

    added_payload = {"action": "added", "repository": {"full_name": "acme/widgets"}, "member": {"login": "out-of-order-1"}, "changes": {"permission": {"to": "push"}}}
    row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-ooo-member-added", event_type="member", payload=added_payload, received_at=later)
    event_consumer._process_entry(conn, _FakeRedis(), "1-0", _entry_fields(row_id, "member", tenant_id))

    stale_removed_payload = {"action": "removed", "repository": {"full_name": "acme/widgets"}, "member": {"login": "out-of-order-1"}}
    row_id_2 = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-ooo-member-removed", event_type="member", payload=stale_removed_payload, received_at=earlier)
    event_consumer._process_entry(conn, _FakeRedis(), "2-0", _entry_fields(row_id_2, "member", tenant_id))

    assert _repo_collaborator(conn, tenant_id, "acme/widgets", "out-of-order-1") is not None


def test_out_of_order_member_added_does_not_overwrite_a_newer_edit(pg_conn, tenant_id):
    conn, state = pg_conn
    earlier = datetime(2026, 8, 20, 10, 0, tzinfo=timezone.utc)
    later = datetime(2026, 8, 20, 11, 0, tzinfo=timezone.utc)

    later_edit_payload = {"action": "edited", "repository": {"full_name": "acme/widgets"}, "member": {"login": "out-of-order-2"}, "changes": {"permission": {"to": "admin"}}}
    row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-ooo-member-edit", event_type="member", payload=later_edit_payload, received_at=later)
    event_consumer._process_entry(conn, _FakeRedis(), "1-0", _entry_fields(row_id, "member", tenant_id))

    stale_added_payload = {"action": "added", "repository": {"full_name": "acme/widgets"}, "member": {"login": "out-of-order-2"}, "changes": {"permission": {"to": "pull"}}}
    row_id_2 = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-ooo-member-stale-add", event_type="member", payload=stale_added_payload, received_at=earlier)
    event_consumer._process_entry(conn, _FakeRedis(), "2-0", _entry_fields(row_id_2, "member", tenant_id))

    row = _repo_collaborator(conn, tenant_id, "acme/widgets", "out-of-order-2")
    assert row[0] == "admin"  # the stale, earlier "added" (permission=pull) must not win


def test_out_of_order_organization_member_removed_does_not_delete_a_newer_member(pg_conn, tenant_id):
    conn, state = pg_conn
    earlier = datetime(2026, 8, 20, 10, 0, tzinfo=timezone.utc)
    later = datetime(2026, 8, 20, 11, 0, tzinfo=timezone.utc)

    added_payload = {"action": "member_added", "membership": {"role": "member", "user": {"login": "ooo-org-1", "avatar_url": ""}}}
    row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-ooo-org-added", event_type="organization", payload=added_payload, received_at=later)
    event_consumer._process_entry(conn, _FakeRedis(), "1-0", _entry_fields(row_id, "organization", tenant_id))

    stale_removed_payload = {"action": "member_removed", "membership": {"user": {"login": "ooo-org-1"}}}
    row_id_2 = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-ooo-org-removed", event_type="organization", payload=stale_removed_payload, received_at=earlier)
    event_consumer._process_entry(conn, _FakeRedis(), "2-0", _entry_fields(row_id_2, "organization", tenant_id))

    assert _org_member(conn, tenant_id, "ooo-org-1") is not None


def test_a_redelivered_old_member_removed_does_not_delete_a_re_added_member(pg_conn, tenant_id):
    conn, state = pg_conn
    t1, t2, t3 = (datetime(2026, 8, 20, h, 0, tzinfo=timezone.utc) for h in (10, 11, 12))
    login = {"user": {"login": "readded-user"}}
    removed = {"action": "member_removed", "membership": login}
    added = {"action": "member_added", "membership": {"role": "member", "user": {"login": "readded-user", "avatar_url": ""}}}

    for n, (delivery_id, payload, at) in enumerate([("d-readd-removed", removed, t1), ("d-readd-added", added, t2)]):
        row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id=delivery_id, event_type="organization", payload=payload, received_at=at)
        event_consumer._process_entry(conn, _FakeRedis(), f"{n}-0", _entry_fields(row_id, "organization", tenant_id))
    assert _org_member(conn, tenant_id, "readded-user") is not None

    # GitHub redelivers D1 (same delivery id) later than the re-add.
    row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-readd-removed", event_type="organization", payload=removed, received_at=t3)
    redis_client = _FakeRedis()
    event_consumer._process_entry(conn, redis_client, "9-0", _entry_fields(row_id, "organization", tenant_id))

    assert _org_member(conn, tenant_id, "readded-user") is not None
    assert redis_client.acked == [(event_consumer._STREAM_KEY, event_consumer._GROUP_NAME, "9-0")]


def test_member_added_upserts_repo_collaborator(pg_conn, tenant_id):
    conn, state = pg_conn
    payload = {
        "action": "added",
        "repository": {"full_name": "acme/widgets"},
        "member": {"login": "collab1"},
        "changes": {"permission": {"to": "push"}},
    }
    row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-member-added-1", event_type="member", payload=payload)

    redis_client = _FakeRedis()
    event_consumer._process_entry(conn, redis_client, "1-0", _entry_fields(row_id, "member", tenant_id))

    assert redis_client.acked == [(event_consumer._STREAM_KEY, event_consumer._GROUP_NAME, "1-0")]
    row = _repo_collaborator(conn, tenant_id, "acme/widgets", "collab1")
    assert row == ("push", "direct", None)


def test_member_edited_updates_permission(pg_conn, tenant_id):
    conn, state = pg_conn
    added_payload = {
        "action": "added", "repository": {"full_name": "acme/widgets"}, "member": {"login": "collab2"},
        "changes": {"permission": {"to": "pull"}},
    }
    row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-member-edit-1", event_type="member", payload=added_payload)
    event_consumer._process_entry(conn, _FakeRedis(), "1-0", _entry_fields(row_id, "member", tenant_id))

    edited_payload = {
        "action": "edited", "repository": {"full_name": "acme/widgets"}, "member": {"login": "collab2"},
        "changes": {"permission": {"from": "pull", "to": "admin"}},
    }
    row_id_2 = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-member-edit-2", event_type="member", payload=edited_payload)
    event_consumer._process_entry(conn, _FakeRedis(), "2-0", _entry_fields(row_id_2, "member", tenant_id))

    row = _repo_collaborator(conn, tenant_id, "acme/widgets", "collab2")
    assert row == ("admin", "direct", None)


def test_a_member_event_without_a_permission_keeps_the_known_one(pg_conn, tenant_id):
    conn, state = pg_conn
    base = {"repository": {"full_name": "acme/widgets"}, "member": {"login": "collab-keep"}}
    events = [
        ("d-keep-1", {**base, "action": "added", "changes": {"permission": {"to": "admin"}}}),
        ("d-keep-2", {**base, "action": "edited"}),  # names no permission
    ]
    for n, (delivery_id, payload) in enumerate(events):
        row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id=delivery_id, event_type="member", payload=payload)
        event_consumer._process_entry(conn, _FakeRedis(), f"{n}-0", _entry_fields(row_id, "member", tenant_id))

    assert _repo_collaborator(conn, tenant_id, "acme/widgets", "collab-keep")[0] == "admin"


def test_member_removed_deletes_repo_collaborator(pg_conn, tenant_id):
    conn, state = pg_conn
    added_payload = {
        "action": "added", "repository": {"full_name": "acme/widgets"}, "member": {"login": "collab3"},
        "changes": {"permission": {"to": "push"}},
    }
    row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-member-remove-1", event_type="member", payload=added_payload)
    event_consumer._process_entry(conn, _FakeRedis(), "1-0", _entry_fields(row_id, "member", tenant_id))
    assert _repo_collaborator(conn, tenant_id, "acme/widgets", "collab3") is not None

    removed_payload = {"action": "removed", "repository": {"full_name": "acme/widgets"}, "member": {"login": "collab3"}}
    row_id_2 = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-member-remove-2", event_type="member", payload=removed_payload)
    event_consumer._process_entry(conn, _FakeRedis(), "2-0", _entry_fields(row_id_2, "member", tenant_id))

    assert _repo_collaborator(conn, tenant_id, "acme/widgets", "collab3") is None


@pytest.mark.parametrize("event_type", ["membership", "team"])
def test_membership_and_team_events_are_acked_but_not_normalized(event_type, pg_conn, tenant_id):
    # These event types have no normalizer: acked but left 'queued'.
    conn, state = pg_conn
    row_id = _make_delivery(
        conn, state, tenant_id=tenant_id, delivery_id=f"d-{event_type}-1", event_type=event_type,
        payload={"action": "added"},
    )

    redis_client = _FakeRedis()
    event_consumer._process_entry(conn, redis_client, "1-0", _entry_fields(row_id, event_type, tenant_id))

    assert redis_client.acked == [(event_consumer._STREAM_KEY, event_consumer._GROUP_NAME, "1-0")]
    with conn.cursor() as cur:
        cur.execute("SELECT status FROM webhook_deliveries WHERE id = %s", (row_id,))
        assert cur.fetchone()[0] == "queued"  # left as-is, not marked processed


def test_member_event_with_missing_login_is_dropped_not_crashed(pg_conn, tenant_id):
    conn, state = pg_conn
    payload = {"action": "added", "repository": {"full_name": "acme/widgets"}, "member": {}}
    row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-member-no-login-1", event_type="member", payload=payload)

    redis_client = _FakeRedis()
    event_consumer._process_entry(conn, redis_client, "1-0", _entry_fields(row_id, "member", tenant_id))

    assert len(redis_client.acked) == 1
    with conn.cursor() as cur:
        cur.execute("SELECT status FROM webhook_deliveries WHERE id = %s", (row_id,))
        assert cur.fetchone()[0] == "dropped"
    assert _drop_info(conn, row_id) == ("dropped", "missing_fields", "No repository.full_name or member.login")


def test_organization_member_added_with_missing_login_is_dropped_not_crashed(pg_conn, tenant_id):
    conn, state = pg_conn
    payload = {"action": "member_added", "membership": {"role": "member", "user": {}}}
    row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-org-no-login-1", event_type="organization", payload=payload)

    redis_client = _FakeRedis()
    event_consumer._process_entry(conn, redis_client, "1-0", _entry_fields(row_id, "organization", tenant_id))

    assert len(redis_client.acked) == 1
    with conn.cursor() as cur:
        cur.execute("SELECT status FROM webhook_deliveries WHERE id = %s", (row_id,))
        assert cur.fetchone()[0] == "dropped"


def test_organization_event_db_error_still_releases_the_tenant_lock(pg_conn, tenant_id, monkeypatch):
    # A psycopg.Error mid-write must be rolled back before pg_advisory_unlock, or the
    # unlock fails with InFailedSqlTransaction and leaks the lock.
    conn, state = pg_conn

    def _raise(*args, **kwargs):
        raise psycopg.errors.UniqueViolation("simulated write failure")

    monkeypatch.setattr(event_consumer.org_membership_store, "upsert_org_member", _raise)

    payload = {
        "action": "member_added",
        "membership": {"role": "member", "user": {"login": "octocat", "avatar_url": ""}},
    }
    row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-org-db-error-1", event_type="organization", payload=payload)

    with pytest.raises(psycopg.errors.UniqueViolation):
        event_consumer._process_entry(conn, _FakeRedis(), "1-0", _entry_fields(row_id, "organization", tenant_id))

    # A second connection can acquire the lock only if it wasn't leaked.
    other_conn = psycopg.connect(_DB_URL, autocommit=True)
    try:
        with other_conn.cursor() as cur:
            cur.execute(
                "SELECT pg_try_advisory_lock(hashtext(%s), %s)",
                ("org_membership_reconcile", tenant_id),
            )
            assert cur.fetchone()[0] is True
            cur.execute("SELECT pg_advisory_unlock(hashtext(%s), %s)", ("org_membership_reconcile", tenant_id))
    finally:
        other_conn.close()


def _visible_to_another_connection(sql: str, params: tuple, tenant_id: int):
    """Run a read on a fresh connection, so it only sees what was actually committed."""
    other_conn = psycopg.connect(_DB_URL, autocommit=True)
    try:
        with other_conn.cursor() as cur:
            cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
            cur.execute(sql, params)
            return cur.fetchone()
    finally:
        other_conn.close()


def _tenant_lock_is_free(tenant_id: int) -> bool:
    other_conn = psycopg.connect(_DB_URL, autocommit=True)
    try:
        with other_conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(hashtext(%s), %s)", ("org_membership_reconcile", tenant_id))
            acquired = cur.fetchone()[0]
            if acquired:
                cur.execute("SELECT pg_advisory_unlock(hashtext(%s), %s)", ("org_membership_reconcile", tenant_id))
            return acquired
    finally:
        other_conn.close()


def test_member_event_non_db_error_after_a_write_rolls_back_instead_of_committing_it(pg_conn, tenant_id, monkeypatch):
    # release_tenant_lock commits. A non-psycopg error raised after the write must be rolled back
    # first, or the lock release commits a half-applied event that is then reprocessed on top.
    conn, state = pg_conn
    real_upsert = event_consumer.org_membership_store.upsert_repo_collaborator

    def _write_then_fail(*args, **kwargs):
        real_upsert(*args, **kwargs)
        raise KeyError("simulated bug after the write")

    monkeypatch.setattr(event_consumer.org_membership_store, "upsert_repo_collaborator", _write_then_fail)
    payload = {"action": "added", "repository": {"full_name": "acme/rollback-widgets"}, "member": {"login": "rollback-octocat"}}
    row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-member-nondb-1", event_type="member", payload=payload)

    redis_client = _FakeRedis()
    with pytest.raises(KeyError):
        event_consumer._process_entry(conn, redis_client, "1-0", _entry_fields(row_id, "member", tenant_id))

    assert redis_client.acked == []  # left pending, so it is retried
    assert _visible_to_another_connection(
        "SELECT 1 FROM repo_collaborators WHERE tenant_id = %s AND repo = %s AND login = %s",
        (tenant_id, "acme/rollback-widgets", "rollback-octocat"),
        tenant_id,
    ) is None
    status = _visible_to_another_connection("SELECT status FROM webhook_deliveries WHERE id = %s", (row_id,), tenant_id)
    assert status[0] == "queued"
    assert _tenant_lock_is_free(tenant_id)


def test_organization_event_non_db_error_after_a_write_rolls_back_instead_of_committing_it(pg_conn, tenant_id, monkeypatch):
    conn, state = pg_conn
    real_upsert = event_consumer.org_membership_store.upsert_org_member

    def _write_then_fail(*args, **kwargs):
        real_upsert(*args, **kwargs)
        raise TypeError("simulated bug after the write")

    monkeypatch.setattr(event_consumer.org_membership_store, "upsert_org_member", _write_then_fail)
    payload = {"action": "member_added", "membership": {"role": "member", "user": {"login": "rollback-hubot", "avatar_url": ""}}}
    row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-org-nondb-1", event_type="organization", payload=payload)

    redis_client = _FakeRedis()
    with pytest.raises(TypeError):
        event_consumer._process_entry(conn, redis_client, "1-0", _entry_fields(row_id, "organization", tenant_id))

    assert redis_client.acked == []
    assert _visible_to_another_connection(
        "SELECT 1 FROM org_members WHERE tenant_id = %s AND login = %s", (tenant_id, "rollback-hubot"), tenant_id
    ) is None
    assert _tenant_lock_is_free(tenant_id)


@pytest.mark.parametrize("initial_status", ["queued", "queue_failed"])
def test_process_entry_drops_malformed_json_payload(pg_conn, tenant_id, initial_status):
    conn, state = pg_conn
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO webhook_deliveries (tenant_id, delivery_id, event_type, payload, status)
            VALUES (%s, 'd-malformed-1', 'push', %s, %s)
            RETURNING id
            """,
            (tenant_id, b"not json", initial_status),
        )
        row_id = cur.fetchone()[0]
    conn.commit()
    state["delivery_ids"].append(row_id)

    redis_client = _FakeRedis()
    event_consumer._process_entry(conn, redis_client, "1-0", _entry_fields(row_id, "push", tenant_id))

    assert len(redis_client.acked) == 1
    with conn.cursor() as cur:
        cur.execute("SELECT status FROM webhook_deliveries WHERE id = %s", (row_id,))
        assert cur.fetchone()[0] == "dropped"
    assert _drop_info(conn, row_id) == ("dropped", "malformed_payload", "The stored body is not valid JSON")


def test_process_entry_drops_payload_missing_repository(pg_conn, tenant_id):
    conn, state = pg_conn
    row_id = _make_delivery(
        conn, state, tenant_id=tenant_id, delivery_id="d-no-repo-1", event_type="push",
        payload={"sender": {"login": "octocat"}},
    )

    redis_client = _FakeRedis()
    event_consumer._process_entry(conn, redis_client, "1-0", _entry_fields(row_id, "push", tenant_id))

    assert len(redis_client.acked) == 1
    with conn.cursor() as cur:
        cur.execute("SELECT status FROM webhook_deliveries WHERE id = %s", (row_id,))
        assert cur.fetchone()[0] == "dropped"


def test_ensure_group_is_idempotent_when_group_already_exists(redis_client):
    event_consumer._ensure_group(redis_client)
    event_consumer._ensure_group(redis_client)  # BUSYGROUP the second time -- must not raise


def test_ensure_group_reraises_non_busygroup_errors(monkeypatch):
    fake = MagicMock()
    fake.xgroup_create.side_effect = redis.ResponseError("some other error")
    with pytest.raises(redis.ResponseError):
        event_consumer._ensure_group(fake)


def test_progress_heartbeat_publishes_to_redis_at_most_every_interval(monkeypatch):
    monkeypatch.setattr(event_consumer, "_touch_heartbeat", MagicMock())
    publish = MagicMock()
    monkeypatch.setattr(event_consumer, "_publish_heartbeat", publish)
    clock = iter([100.0, 101.0, 111.0])
    monkeypatch.setattr(event_consumer.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(event_consumer, "_last_progress_publish", 0.0)
    client = MagicMock()
    for _ in range(3):
        event_consumer._progress_heartbeat(client)
    assert event_consumer._touch_heartbeat.call_count == 3  # the file is refreshed every time
    assert publish.call_count == 2  # Redis at 100 and 111, not at 101


def test_touch_heartbeat_writes_the_file():
    event_consumer._touch_heartbeat()
    assert event_consumer._HEARTBEAT_FILE.exists()


def test_touch_heartbeat_swallows_oserror(monkeypatch):
    monkeypatch.setattr(
        event_consumer._HEARTBEAT_FILE.__class__, "write_text", MagicMock(side_effect=OSError("disk full"))
    )
    event_consumer._touch_heartbeat()  # must not raise


def test_remember_error_caps_and_redacts(monkeypatch):
    monkeypatch.setattr(event_consumer, "_LAST_ERRORS_MAX", 2)
    event_consumer._last_errors.clear()
    token = "ghp_" + "a" * 36
    try:
        event_consumer._remember_error("1-0", RuntimeError("first failure"))
        event_consumer._remember_error("2-0", RuntimeError("second failure"))
        event_consumer._remember_error("3-0", RuntimeError(f"third failure with {token}"))

        assert list(event_consumer._last_errors) == ["2-0", "3-0"]
        assert token not in event_consumer._last_errors["3-0"]
        assert "[redacted]" in event_consumer._last_errors["3-0"]
    finally:
        event_consumer._last_errors.clear()


def test_sweep_pending_with_nothing_pending_is_a_noop(pg_conn, redis_client):
    conn, _state = pg_conn
    event_consumer._ensure_group(redis_client)
    event_consumer._sweep_pending(conn, redis_client)  # no pending entries -- returns early


def test_sweep_pending_drops_entries_past_max_delivery_attempts(pg_conn, tenant_id, redis_client):
    conn, state = pg_conn
    payload = {"repository": {"full_name": "acme/widgets"}, "sender": {"login": "octocat", "avatar_url": ""}, "ref_type": "tag", "ref": "v3"}
    row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-poison-1", event_type="create", payload=payload)

    event_consumer._ensure_group(redis_client)
    entry_id = redis_client.xadd(event_consumer._STREAM_KEY, _entry_fields(row_id, "create", tenant_id))
    redis_client.xreadgroup(event_consumer._GROUP_NAME, "c1", {event_consumer._STREAM_KEY: ">"}, count=10)
    # xclaim increments the delivery counter each call; push it past _MAX_DELIVERY_ATTEMPTS.
    for _ in range(event_consumer._MAX_DELIVERY_ATTEMPTS + 1):
        redis_client.xclaim(event_consumer._STREAM_KEY, event_consumer._GROUP_NAME, "c1", min_idle_time=0, message_ids=[entry_id])

    # Drop the idle threshold to 0 rather than sleep for real.
    original_idle = event_consumer._RECLAIM_IDLE_MS
    event_consumer._RECLAIM_IDLE_MS = 0
    try:
        event_consumer._sweep_pending(conn, redis_client)
    finally:
        event_consumer._RECLAIM_IDLE_MS = original_idle

    pending = redis_client.xpending_range(event_consumer._STREAM_KEY, event_consumer._GROUP_NAME, min="-", max="+", count=10)
    assert pending == []  # dropped (acked), not reclaimed/reprocessed
    with conn.cursor() as cur:
        cur.execute("SELECT status FROM webhook_deliveries WHERE id = %s", (row_id,))
        assert cur.fetchone()[0] == "dropped"
    assert _drop_info(conn, row_id)[1] == "delivery_attempts_exceeded"


def test_sweep_pending_logs_and_continues_when_claimed_entry_processing_raises(pg_conn, tenant_id, redis_client, monkeypatch):
    conn, state = pg_conn
    payload = {"repository": {"full_name": "acme/widgets"}, "sender": {"login": "octocat", "avatar_url": ""}, "ref_type": "tag", "ref": "v4"}
    row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-raises-1", event_type="create", payload=payload)

    event_consumer._ensure_group(redis_client)
    redis_client.xadd(event_consumer._STREAM_KEY, _entry_fields(row_id, "create", tenant_id))
    redis_client.xreadgroup(event_consumer._GROUP_NAME, "dead-consumer", {event_consumer._STREAM_KEY: ">"}, count=10)

    monkeypatch.setattr(event_consumer, "_process_entry", MagicMock(side_effect=RuntimeError("boom")))
    original_idle = event_consumer._RECLAIM_IDLE_MS
    event_consumer._RECLAIM_IDLE_MS = 0
    try:
        event_consumer._sweep_pending(conn, redis_client)  # must not raise
    finally:
        event_consumer._RECLAIM_IDLE_MS = original_idle


class _StopLoop(Exception):
    pass


def test_run_processes_a_stream_entry_then_stops(pg_conn, tenant_id, redis_client, monkeypatch):
    conn, state = pg_conn
    payload = {"repository": {"full_name": "acme/widgets"}, "sender": {"login": "octocat", "avatar_url": ""}, "ref_type": "tag", "ref": "v5"}
    row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-run-loop-1", event_type="create", payload=payload)

    event_consumer._ensure_group(redis_client)
    redis_client.xadd(event_consumer._STREAM_KEY, _entry_fields(row_id, "create", tenant_id))

    monkeypatch.setattr(event_consumer, "_redis_client", lambda: redis_client)
    monkeypatch.setattr(event_consumer, "_BLOCK_MS", 100)
    # No-op on the first call, raise on the second so run() stops after one batch.
    monkeypatch.setattr(event_consumer, "_touch_heartbeat", MagicMock(side_effect=[None, _StopLoop]))

    with pytest.raises(_StopLoop):
        event_consumer.run()

    with conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute("SELECT count(*) FROM repo_events WHERE delivery_id = %s", ("d-run-loop-1",))
        assert cur.fetchone()[0] == 1


def test_run_recovers_from_a_connection_error(monkeypatch, caplog):
    # run() swallows connect() errors by design and backs off with a sleep, so stop the loop from the
    # second back-off and assert connect() was retried.
    monkeypatch.setattr(event_consumer, "_redis_client", lambda: MagicMock())
    monkeypatch.setattr(event_consumer, "_ensure_group", MagicMock())
    monkeypatch.setattr(event_consumer.psycopg, "connect", MagicMock(side_effect=psycopg.OperationalError("refused")))
    monkeypatch.setattr(event_consumer.time, "sleep", MagicMock(side_effect=[None, _StopLoop]))
    monkeypatch.setattr(event_consumer, "_touch_heartbeat", MagicMock())

    with caplog.at_level("ERROR", logger="event_consumer"), pytest.raises(_StopLoop):
        event_consumer.run()

    assert event_consumer.psycopg.connect.call_count == 2  # retried instead of crashing after the first failure
    # log.exception must record the message and traceback, not just the class name.
    assert any("refused" in r.exc_text for r in caplog.records if r.exc_info)


def test_run_recovers_from_a_generic_loop_error(monkeypatch, caplog):
    # Same, but for the catch-all `except Exception` branch. ProgrammingError is a psycopg
    # error that isn't an OperationalError, proving the narrow/generic split.
    monkeypatch.setattr(event_consumer, "_redis_client", lambda: MagicMock())
    monkeypatch.setattr(event_consumer, "_ensure_group", MagicMock())
    monkeypatch.setattr(event_consumer.psycopg, "connect", MagicMock(side_effect=psycopg.ProgrammingError("boom")))
    monkeypatch.setattr(event_consumer.time, "sleep", MagicMock(side_effect=[None, _StopLoop]))
    monkeypatch.setattr(event_consumer, "_touch_heartbeat", MagicMock())

    with caplog.at_level("ERROR", logger="event_consumer"), pytest.raises(_StopLoop):
        event_consumer.run()

    assert event_consumer.psycopg.connect.call_count == 2  # retried instead of crashing after the first failure
    # log.exception must record the message and traceback, not just the class name.
    assert any("boom" in r.exc_text for r in caplog.records if r.exc_info)


def test_run_recreates_a_consumer_group_redis_lost_and_keeps_processing(
    pg_conn, tenant_id, redis_client, monkeypatch, caplog
):
    conn, state = pg_conn
    payload = {"repository": {"full_name": "acme/widgets"}, "sender": {"login": "octocat", "avatar_url": ""}, "ref_type": "tag", "ref": "v6"}
    row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-group-lost-1", event_type="create", payload=payload)
    event_consumer._ensure_group(redis_client)
    redis_client.xadd(event_consumer._STREAM_KEY, _entry_fields(row_id, "create", tenant_id))

    # Redis loses the group mid-run (here: destroyed during the first cycle), so the next XREADGROUP raises
    # the real NOGROUP error.
    calls = {"n": 0}

    def _lose_the_group(pg, client):
        calls["n"] += 1
        if calls["n"] == 1:
            client.xgroup_destroy(event_consumer._STREAM_KEY, event_consumer._GROUP_NAME)

    monkeypatch.setattr(event_consumer, "_sweep_pending", _lose_the_group)
    monkeypatch.setattr(event_consumer, "_redis_client", lambda: redis_client)
    monkeypatch.setattr(event_consumer, "_BLOCK_MS", 100)
    # Initial touch, then one after the first *successful* cycle -- the failed NOGROUP cycle must not touch.
    heartbeat = MagicMock(side_effect=[None, _StopLoop])
    monkeypatch.setattr(event_consumer, "_touch_heartbeat", heartbeat)

    with caplog.at_level("WARNING", logger="event_consumer"), pytest.raises(_StopLoop):
        event_consumer.run()

    assert any("recreating it" in r.message for r in caplog.records)
    assert calls["n"] == 2  # a failed cycle, then the recovered one
    assert heartbeat.call_count == 2
    assert len(redis_client.xinfo_groups(event_consumer._STREAM_KEY)) == 1
    with conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute("SELECT count(*) FROM repo_events WHERE delivery_id = %s", ("d-group-lost-1",))
        assert cur.fetchone()[0] == 1  # the entry was delivered again by the new group and processed


def test_run_does_not_refresh_the_heartbeat_while_every_cycle_fails(monkeypatch):
    """A consumer stuck in an error loop must go stale so the container healthcheck can fail."""
    monkeypatch.setattr(event_consumer, "_redis_client", lambda: MagicMock())
    monkeypatch.setattr(event_consumer, "_ensure_group", MagicMock())
    monkeypatch.setattr(event_consumer.psycopg, "connect", MagicMock(side_effect=psycopg.OperationalError("db down")))
    monkeypatch.setattr(event_consumer.time, "sleep", MagicMock(side_effect=[None, None, _StopLoop]))
    heartbeat = MagicMock()
    monkeypatch.setattr(event_consumer, "_touch_heartbeat", heartbeat)

    with pytest.raises(_StopLoop):
        event_consumer.run()

    assert event_consumer.psycopg.connect.call_count == 3  # three failed cycles...
    assert heartbeat.call_count == 1  # ...and only the start-up touch


def _stub_cycle_collaborators(monkeypatch, xreadgroup_effects):
    """A run() whose Redis client yields the given XREADGROUP results and whose Postgres connection is a stub."""
    client = MagicMock()
    client.xreadgroup.side_effect = xreadgroup_effects
    monkeypatch.setattr(event_consumer, "_redis_client", lambda: client)
    monkeypatch.setattr(event_consumer.psycopg, "connect", MagicMock())
    monkeypatch.setattr(event_consumer, "_retry_deferred", MagicMock())
    monkeypatch.setattr(event_consumer, "_sweep_pending", MagicMock())
    return client


def test_run_survives_redis_still_being_down_when_it_tries_to_recreate_the_group(monkeypatch, caplog):
    # Raising inside an `except` clause is not caught by its sibling clauses, so an unguarded recreate
    # would kill the consumer thread. It must be logged and retried instead.
    _stub_cycle_collaborators(
        monkeypatch,
        [redis.ResponseError("NOGROUP No such key"), redis.ResponseError("NOGROUP No such key"), None],
    )
    ensure = MagicMock(side_effect=[None, redis.ConnectionError("still down"), None])
    monkeypatch.setattr(event_consumer, "_ensure_group", ensure)
    sleep = MagicMock()
    monkeypatch.setattr(event_consumer.time, "sleep", sleep)
    monkeypatch.setattr(event_consumer, "_touch_heartbeat", MagicMock(side_effect=[None, _StopLoop]))

    with caplog.at_level("ERROR", logger="event_consumer"), pytest.raises(_StopLoop):
        event_consumer.run()

    assert ensure.call_count == 3  # start-up, the failed recreate, the successful one
    # One 5 s wait after the failed recreate, one after the second consecutive NOGROUP.
    assert [c.args for c in sleep.call_args_list] == [(5,), (5,)]
    assert any("still down" in r.exc_text for r in caplog.records if r.exc_info)


def test_run_backs_off_when_the_group_is_still_missing_right_after_recreating_it(monkeypatch):
    """Recreate succeeds but XREADGROUP keeps saying NOGROUP: don't spin on it."""
    nogroup = redis.ResponseError("NOGROUP No such key")
    _stub_cycle_collaborators(monkeypatch, [nogroup, nogroup, nogroup, None])
    ensure = MagicMock()
    monkeypatch.setattr(event_consumer, "_ensure_group", ensure)
    sleep = MagicMock()
    monkeypatch.setattr(event_consumer.time, "sleep", sleep)
    monkeypatch.setattr(event_consumer, "_touch_heartbeat", MagicMock(side_effect=[None, _StopLoop]))

    with pytest.raises(_StopLoop):
        event_consumer.run()

    assert ensure.call_count == 4  # start-up plus one recreate per NOGROUP
    # The first NOGROUP is retried at once; each consecutive one after it waits.
    assert [c.args for c in sleep.call_args_list] == [(5,), (5,)]


def test_run_does_not_recreate_the_group_for_an_unrelated_redis_response_error(monkeypatch):
    _stub_cycle_collaborators(monkeypatch, [redis.ResponseError("WRONGTYPE Operation against a key"), None])
    ensure = MagicMock()
    monkeypatch.setattr(event_consumer, "_ensure_group", ensure)
    monkeypatch.setattr(event_consumer.time, "sleep", MagicMock())
    monkeypatch.setattr(event_consumer, "_touch_heartbeat", MagicMock(side_effect=[None, _StopLoop]))

    with pytest.raises(_StopLoop):
        event_consumer.run()

    assert ensure.call_count == 1  # only the start-up call


def test_run_retries_initialization_instead_of_dying_on_a_startup_redis_error(monkeypatch, caplog):
    # A Redis error building the client or consumer group must be retried, not kill the
    # daemon thread.
    attempts = {"n": 0}

    def _flaky_redis_client():
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise redis.ConnectionError("not ready yet")
        return MagicMock()

    monkeypatch.setattr(event_consumer, "_redis_client", _flaky_redis_client)
    monkeypatch.setattr(event_consumer, "_ensure_group", MagicMock())
    monkeypatch.setattr(event_consumer.time, "sleep", MagicMock())
    monkeypatch.setattr(event_consumer, "_touch_heartbeat", MagicMock(side_effect=_StopLoop))

    with caplog.at_level("ERROR", logger="event_consumer"), pytest.raises(_StopLoop):
        event_consumer.run()

    assert attempts["n"] == 2  # retried after the first failure instead of raising out of run()
    # The Redis-init retry path must also log the full exception.
    assert any("not ready yet" in r.exc_text for r in caplog.records if r.exc_info)


def test_start_background_thread_runs_in_the_background(monkeypatch):
    ran = []
    monkeypatch.setattr(event_consumer, "run", lambda: ran.append(True))

    thread = event_consumer.start_background_thread()
    thread.join(timeout=2)

    assert ran == [True]
    assert not thread.is_alive()


def test_membership_event_is_deferred_not_blocked_while_the_tenant_lock_is_held(pg_conn, tenant_id, monkeypatch):
    conn, state = pg_conn
    monkeypatch.setattr(event_consumer, "_TENANT_LOCK_WAIT_SECONDS", 0.3)
    payload = {"action": "member_added", "membership": {"role": "member", "user": {"login": "lockwait-user"}}}
    row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-org-lock-busy-1", event_type="organization", payload=payload)
    redis_client = _FakeRedis()

    holder = psycopg.connect(_DB_URL, autocommit=False)  # stands in for a long-running reconcile job
    try:
        org_membership_store.acquire_tenant_lock(holder, tenant_id)
        with pytest.raises(event_consumer.TenantLockBusy):
            event_consumer._process_entry(conn, redis_client, "1-0", _entry_fields(row_id, "organization", tenant_id))
        # Left unacked and unprocessed so the pending sweep retries it.
        assert redis_client.acked == []
        assert _org_member(conn, tenant_id, "lockwait-user") is None
        org_membership_store.release_tenant_lock(holder, tenant_id)
    finally:
        holder.close()

    event_consumer._process_entry(conn, redis_client, "1-0", _entry_fields(row_id, "organization", tenant_id))
    assert redis_client.acked == [(event_consumer._STREAM_KEY, event_consumer._GROUP_NAME, "1-0")]
    assert _org_member(conn, tenant_id, "lockwait-user") is not None


def test_busy_tenant_events_wait_locally_in_order_without_spending_delivery_attempts(pg_conn, tenant_id, monkeypatch):
    conn, state = pg_conn
    monkeypatch.setattr(event_consumer, "_TENANT_LOCK_WAIT_SECONDS", 0.1)
    event_consumer._deferred.clear()
    added = {"action": "member_added", "membership": {"role": "member", "user": {"login": "ordered-user"}}}
    removed = {"action": "member_removed", "membership": {"user": {"login": "ordered-user"}}}
    row_add = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-order-add", event_type="organization", payload=added)
    row_rem = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-order-rem", event_type="organization", payload=removed)
    redis_client = _FakeRedis()

    holder = psycopg.connect(_DB_URL, autocommit=False)
    try:
        org_membership_store.acquire_tenant_lock(holder, tenant_id)
        event_consumer._dispatch(conn, redis_client, "1-0", _entry_fields(row_add, "organization", tenant_id))
        # The later removal must queue behind the busy add, not overtake it.
        event_consumer._dispatch(conn, redis_client, "2-0", _entry_fields(row_rem, "organization", tenant_id))
        event_consumer._retry_deferred(conn, redis_client)  # still locked: nothing happens
        assert redis_client.acked == []
        assert [e for e, _ in event_consumer._deferred[str(tenant_id)]] == ["1-0", "2-0"]

        org_membership_store.release_tenant_lock(holder, tenant_id)
        event_consumer._retry_deferred(conn, redis_client)
    finally:
        holder.close()
        event_consumer._deferred.clear()

    assert [a[2] for a in redis_client.acked] == ["1-0", "2-0"]
    assert _org_member(conn, tenant_id, "ordered-user") is None  # added, then removed: the removal won


def test_sweep_leaves_entries_waiting_on_a_busy_tenant_alone(pg_conn, redis_client, monkeypatch):
    conn, _ = pg_conn
    event_consumer._deferred.clear()
    event_consumer._deferred["7"] = event_consumer.deque([("5-0", {"tenant_id": "7", "event_type": "organization"})])
    seen = {}

    def fake_pending(*args, **kwargs):
        seen["called"] = True
        return [{"message_id": "5-0", "times_delivered": 99}]

    acked = []
    monkeypatch.setattr(redis_client, "xpending_range", fake_pending)
    monkeypatch.setattr(redis_client, "xack", lambda *a, **k: acked.append(a))
    try:
        event_consumer._sweep_pending(conn, redis_client)  # would otherwise drop it as a poison pill
    finally:
        event_consumer._deferred.clear()
    assert seen["called"] and acked == []


def test_a_failing_deferred_head_keeps_its_place_then_is_dropped_after_the_attempt_limit(pg_conn, tenant_id, monkeypatch):
    conn, state = pg_conn
    event_consumer._deferred.clear()
    event_consumer._deferred_failures.clear()
    event_consumer._deferred_retry_at.clear()
    monkeypatch.setattr(event_consumer, "_DEFERRED_FAILURE_BACKOFF_S", 0)
    payload = {"action": "member_added", "membership": {"role": "member", "user": {"login": "poison-head"}}}
    row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-poison-head", event_type="organization", payload=payload)
    fields = _entry_fields(row_id, "organization", tenant_id)
    event_consumer._deferred[str(tenant_id)] = event_consumer.deque([("1-0", fields), ("2-0", fields)])
    redis_client = _FakeRedis()

    def boom(*a, **k):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(event_consumer, "_process_entry", boom)
    try:
        for attempt in range(1, event_consumer._MAX_DELIVERY_ATTEMPTS):
            event_consumer._retry_deferred(conn, redis_client)
            # Still at the head, so the entry behind it has not overtaken it.
            assert [e for e, _ in event_consumer._deferred[str(tenant_id)]] == ["1-0", "2-0"]
            assert redis_client.acked == []
        event_consumer._retry_deferred(conn, redis_client)  # the attempt that reaches the limit
        assert [a[2] for a in redis_client.acked] == ["1-0"]
        assert [e for e, _ in event_consumer._deferred[str(tenant_id)]] == ["2-0"]
    finally:
        event_consumer._deferred.clear()
        event_consumer._deferred_failures.clear()


def test_a_failed_deferred_entry_backs_off_so_a_short_outage_cannot_exhaust_its_attempts(pg_conn, monkeypatch):
    conn, _ = pg_conn
    event_consumer._deferred.clear()
    event_consumer._deferred_failures.clear()
    event_consumer._deferred_retry_at.clear()
    calls = []

    def boom(*a, **k):
        calls.append(1)
        raise RuntimeError("db blip")

    monkeypatch.setattr(event_consumer, "_process_entry", boom)
    event_consumer._deferred["5"] = event_consumer.deque([("1-0", {"tenant_id": "5"}), ("2-0", {"tenant_id": "5"})])
    redis_client = _FakeRedis()
    try:
        for _ in range(20):  # a tight loop of retry passes, like the consumer's
            event_consumer._retry_deferred(conn, redis_client)
        assert len(calls) == 1  # one attempt, then it waits out the backoff
        assert redis_client.acked == []
        assert [e for e, _ in event_consumer._deferred["5"]] == ["1-0", "2-0"]  # order kept
    finally:
        event_consumer._deferred.clear()
        event_consumer._deferred_failures.clear()
        event_consumer._deferred_retry_at.clear()


def test_deferred_retries_are_bounded_per_call(pg_conn, monkeypatch):
    conn, _ = pg_conn
    event_consumer._deferred.clear()
    monkeypatch.setattr(event_consumer, "_DEFERRED_RETRY_BUDGET", 3)
    seen = []
    monkeypatch.setattr(event_consumer, "_process_entry", lambda c, r, entry_id, f, lock_wait_s=None: seen.append(entry_id))
    event_consumer._deferred["9"] = event_consumer.deque((f"{i}-0", {"tenant_id": "9"}) for i in range(10))
    try:
        event_consumer._retry_deferred(conn, _FakeRedis())
        assert len(seen) == 3 and len(event_consumer._deferred["9"]) == 7  # the rest wait for the next call
    finally:
        event_consumer._deferred.clear()


def test_sweep_pages_past_a_first_page_made_only_of_waiting_entries(pg_conn, redis_client, monkeypatch):
    conn, _ = pg_conn
    event_consumer._deferred.clear()
    waiting_ids = [f"{i}-0" for i in range(1, 101)]
    event_consumer._deferred["7"] = event_consumer.deque((i, {"tenant_id": "7", "event_type": "organization"}) for i in waiting_ids)
    first = [{"message_id": i, "times_delivered": 1} for i in waiting_ids]
    second = [{"message_id": "500-0", "times_delivered": 99}]  # a poison pill hiding behind them
    mins = []

    def fake_pending(stream, group, min, max, count, idle):
        mins.append(min)
        return first if min == "-" else second

    dropped = []
    monkeypatch.setattr(redis_client, "xpending_range", fake_pending)
    monkeypatch.setattr(redis_client, "xack", lambda *a, **k: dropped.append(a))
    monkeypatch.setattr(redis_client, "xrange", lambda *a, **k: [])
    try:
        event_consumer._sweep_pending(conn, redis_client)
    finally:
        event_consumer._deferred.clear()
    assert mins == ["-", "(100-0", "500-0"]  # the last one re-checks the entry about to be dropped
    assert [d[2] for d in dropped] == ["500-0"]


def test_a_redelivered_entry_already_deferred_is_not_queued_twice(pg_conn, tenant_id, monkeypatch):
    conn, state = pg_conn
    monkeypatch.setattr(event_consumer, "_TENANT_LOCK_WAIT_SECONDS", 0.1)
    event_consumer._deferred.clear()
    payload = {"action": "member_added", "membership": {"role": "member", "user": {"login": "dup-user"}}}
    row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-dup", event_type="organization", payload=payload)
    redis_client = _FakeRedis()

    holder = psycopg.connect(_DB_URL, autocommit=False)
    try:
        org_membership_store.acquire_tenant_lock(holder, tenant_id)
        fields = _entry_fields(row_id, "organization", tenant_id)
        event_consumer._dispatch(conn, redis_client, "1-0", fields)
        event_consumer._dispatch(conn, redis_client, "1-0", fields)  # replayed after the group was recreated
        assert [e for e, _ in event_consumer._deferred[str(tenant_id)]] == ["1-0"]
    finally:
        holder.close()
        event_consumer._deferred.clear()


def test_consumer_name_is_unique_per_process():
    """Every container runs the worker as PID 1, so the name cannot be derived from the PID."""
    import importlib

    import event_consumer

    first = event_consumer._CONSUMER_NAME
    try:
        second = importlib.reload(event_consumer)._CONSUMER_NAME
    finally:
        importlib.reload(event_consumer)
    assert first.startswith("worker-") and second.startswith("worker-")
    assert first != second


# --- ordering contract between the reconcile job and the consumer (#1553) ---


def _reconcile_payload(tenant_id: int) -> str:
    token = encrypt_job_token("secret", settings.job_secret_key.get_secret_value())
    return json.dumps({"tenant_id": tenant_id, "org_login": "ordering-org", "token": token})


def test_a_reconcile_that_raises_after_taking_the_lock_releases_it_and_the_deferred_entry_proceeds(pg_conn, tenant_id, monkeypatch):
    conn, state = pg_conn
    monkeypatch.setattr(event_consumer, "_TENANT_LOCK_WAIT_SECONDS", 0.1)
    event_consumer._deferred.clear()
    payload = {"action": "member_added", "membership": {"role": "member", "user": {"login": "after-crash-user"}}}
    row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-crash-after-lock", event_type="organization", payload=payload)
    fake_redis = _FakeRedis()

    def fetch_then_crash(*_args, **_kwargs):
        # The webhook arrives while the reconcile holds the lock: the consumer defers it ...
        event_consumer._dispatch(conn, fake_redis, "1-0", _entry_fields(row_id, "organization", tenant_id))
        assert [e for e, _ in event_consumer._deferred[str(tenant_id)]] == ["1-0"]
        assert not _tenant_lock_is_free(tenant_id)
        # ... and then the handler blows up with something that is not a handled GitHub/DB error.
        raise RuntimeError("boom")

    job_conn = psycopg.connect(_DB_URL, autocommit=False)
    try:
        with patch("worker.membership_reconcile.fetch_org_roster", side_effect=fetch_then_crash), patch("worker.httpx.Client"):
            with pytest.raises(RuntimeError, match="boom"):
                worker._handle_reconcile_org_membership(job_conn, 9001, _reconcile_payload(tenant_id), 0)
        assert _tenant_lock_is_free(tenant_id)  # the try/finally released it

        event_consumer._retry_deferred(conn, fake_redis)
    finally:
        job_conn.close()
        event_consumer._deferred.clear()

    assert [a[2] for a in fake_redis.acked] == ["1-0"]
    assert _org_member(conn, tenant_id, "after-crash-user") is not None


def test_a_reconcile_connection_that_dies_while_holding_the_lock_frees_it_for_the_consumer(pg_conn, tenant_id):
    job_conn = psycopg.connect(_DB_URL, autocommit=False)
    org_membership_store.acquire_tenant_lock(job_conn, tenant_id)
    assert not _tenant_lock_is_free(tenant_id)

    job_conn.close()  # session-level advisory locks go with the connection

    assert _tenant_lock_is_free(tenant_id)


def test_a_poison_deferred_head_is_dropped_after_the_attempt_limit_and_the_next_entry_runs(pg_conn, tenant_id, monkeypatch):
    conn, state = pg_conn
    payload = {"action": "member_added", "membership": {"role": "member", "user": {"login": "poison-head-user"}}}
    head_row = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-poison-head", event_type="organization", payload=payload)
    clock = [1000.0]
    monkeypatch.setattr(event_consumer, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    processed = []

    def fake_process(_conn, _redis, entry_id, _fields, lock_wait_s=None):
        processed.append(entry_id)
        if entry_id == "1-0":
            raise RuntimeError("poison")

    monkeypatch.setattr(event_consumer, "_process_entry", fake_process)
    event_consumer._deferred.clear()
    event_consumer._deferred_failures.clear()
    event_consumer._deferred_retry_at.clear()
    key = str(tenant_id)
    event_consumer._deferred[key] = event_consumer.deque(
        [("1-0", {"tenant_id": key, "delivery_row_id": str(head_row)}), ("2-0", {"tenant_id": key})]
    )
    fake_redis = _FakeRedis()
    backoff = event_consumer._DEFERRED_FAILURE_BACKOFF_S

    try:
        event_consumer._retry_deferred(conn, fake_redis)  # failure 1
        assert processed == ["1-0"]
        clock[0] += backoff / 2
        event_consumer._retry_deferred(conn, fake_redis)  # still backing off: not even tried
        assert processed == ["1-0"]
        for _ in range(event_consumer._MAX_DELIVERY_ATTEMPTS - 2):  # failures 2 .. limit-1
            clock[0] += backoff
            event_consumer._retry_deferred(conn, fake_redis)
        assert fake_redis.acked == []  # the head is still held back, and so is 2-0 behind it
        assert "2-0" not in processed

        clock[0] += backoff
        event_consumer._retry_deferred(conn, fake_redis)  # the limit: dropped, then 2-0 runs in the same call
    finally:
        leftover = dict(event_consumer._deferred)
        event_consumer._deferred.clear()
        event_consumer._deferred_failures.clear()
        event_consumer._deferred_retry_at.clear()

    assert processed.count("1-0") == event_consumer._MAX_DELIVERY_ATTEMPTS
    assert processed[-1] == "2-0"
    assert [a[2] for a in fake_redis.acked] == ["1-0"]  # 2-0 is acked by _process_entry itself, which is faked here
    assert leftover == {}
    with conn.cursor() as cur:
        cur.execute("SELECT status FROM webhook_deliveries WHERE id = %s", (head_row,))
        assert cur.fetchone() == ("dropped",)
    status, reason, error = _drop_info(conn, head_row)
    assert (status, reason) == ("dropped", "too_many_failures") and "poison" in error


def test_a_webhook_received_during_the_roster_fetch_is_stamped_after_the_snapshot_time(pg_conn, tenant_id):
    # The org_membership_store ordering contract: a removal webhook that arrives while the reconcile fetches
    # the roster has received_at > synced_at, so it is applied as newer than the members the reconcile inserts.
    conn, state = pg_conn
    seen = {}
    real_acquire = org_membership_store.acquire_tenant_lock

    def recording_acquire(c, t):
        seen["synced_at"] = real_acquire(c, t)
        return seen["synced_at"]

    def fetch(*_args, **_kwargs):
        seen["row_id"] = _make_delivery(
            conn, state, tenant_id=tenant_id, delivery_id="d-during-fetch", event_type="organization",
            payload={"action": "member_removed", "membership": {"user": {"login": "during-fetch-user"}}},
        )
        with conn.cursor() as cur:
            cur.execute("SELECT received_at FROM webhook_deliveries WHERE id = %s", (seen["row_id"],))
            seen["received_at"] = cur.fetchone()[0]
        conn.commit()
        return {"members": [], "two_factor_disabled_logins": set(), "outside_logins": set()}

    job_conn = psycopg.connect(_DB_URL, autocommit=False)
    try:
        with (
            patch("worker.org_membership_store.acquire_tenant_lock", side_effect=recording_acquire),
            patch("worker.membership_reconcile.fetch_org_roster", side_effect=fetch),
            patch("worker.httpx.Client"),
        ):
            worker._handle_reconcile_org_membership(job_conn, 9002, _reconcile_payload(tenant_id), 0)
    finally:
        job_conn.close()

    assert seen["received_at"] > seen["synced_at"]


def test_member_event_permission_falls_back_to_role_name_then_unknown():
    """#1688: an 'added' event may carry changes.role_name instead of changes.permission."""
    base = {"action": "added", "repository": {"full_name": "acme/widgets"}, "member": {"login": "c"}}
    assert event_consumer._normalize_member_event({**base, "changes": {"permission": {"to": "write"}}})["permission"] == "write"
    assert event_consumer._normalize_member_event({**base, "changes": {"role_name": {"to": "maintain"}}})["permission"] == "maintain"
    assert event_consumer._normalize_member_event(base)["permission"] == "unknown"


# --- deferred entries across replicas (#1684) ---------------------------------------------------


def _read_as(redis_client, consumer, *field_sets):
    event_consumer._ensure_group(redis_client)
    for fields in field_sets:
        redis_client.xadd(event_consumer._STREAM_KEY, fields)
    resp = redis_client.xreadgroup(event_consumer._GROUP_NAME, consumer, {event_consumer._STREAM_KEY: ">"}, count=10)
    return [(entry_id, fields) for _stream, entries in resp for entry_id, fields in entries]


def _pending(redis_client):
    rows = redis_client.xpending_range(event_consumer._STREAM_KEY, event_consumer._GROUP_NAME, min="-", max="+", count=10)
    return {p["message_id"]: p for p in rows}


@pytest.fixture()
def clean_deferred():
    event_consumer._deferred.clear()
    event_consumer._deferred_failures.clear()
    event_consumer._deferred_retry_at.clear()
    yield
    event_consumer._deferred.clear()
    event_consumer._deferred_failures.clear()
    event_consumer._deferred_retry_at.clear()


def test_refreshing_deferred_entries_keeps_a_peers_sweep_from_claiming_them(redis_client, clean_deferred):
    entries = _read_as(
        redis_client, event_consumer._CONSUMER_NAME,
        {"tenant_id": "7", "event_type": "organization"}, {"tenant_id": "7", "event_type": "organization"},
    )
    event_consumer._deferred["7"] = event_consumer.deque(entries)
    time.sleep(0.3)  # the deferred entries go idle while they wait out a reconcile

    event_consumer._refresh_deferred(redis_client, force=True)

    ids = [entry_id for entry_id, _ in entries]
    pending = _pending(redis_client)
    assert all(pending[i]["consumer"] == event_consumer._CONSUMER_NAME for i in ids)
    assert all(pending[i]["time_since_delivered"] < 200 for i in ids)  # idle time reset
    assert all(pending[i]["times_delivered"] == 1 for i in ids)  # no delivery attempt spent
    # A peer's sweep claims only entries idle past its min idle time: none now.
    claimed = redis_client.xclaim(
        event_consumer._STREAM_KEY, event_consumer._GROUP_NAME, "peer", min_idle_time=200, message_ids=ids
    )
    assert claimed == []
    assert [e for e, _ in event_consumer._deferred["7"]] == ids


def test_deferred_entries_a_peer_claimed_are_forgotten_not_run_twice(pg_conn, redis_client, clean_deferred, monkeypatch):
    """#1684: a peer claimed and processed the entries; replaying them here could resurrect a removed row."""
    conn, _ = pg_conn
    entries = _read_as(
        redis_client, event_consumer._CONSUMER_NAME,
        {"tenant_id": "7", "event_type": "organization"}, {"tenant_id": "7", "event_type": "organization"},
        {"tenant_id": "8", "event_type": "organization"},
    )
    (lost_id, _), (kept_id, _), (other_id, _) = entries
    event_consumer._deferred["7"] = event_consumer.deque(entries[:2])
    event_consumer._deferred["8"] = event_consumer.deque(entries[2:])
    event_consumer._deferred_failures[lost_id] = 2
    event_consumer._deferred_retry_at[lost_id] = 1.0
    # This process stalled; a peer claimed one tenant-7 entry and the tenant-8 one, and acked the latter.
    redis_client.xclaim(
        event_consumer._STREAM_KEY, event_consumer._GROUP_NAME, "peer", min_idle_time=0, message_ids=[lost_id, other_id]
    )
    redis_client.xack(event_consumer._STREAM_KEY, event_consumer._GROUP_NAME, other_id)
    processed = []
    monkeypatch.setattr(
        event_consumer, "_process_entry", lambda c, r, entry_id, f, lock_wait_s=None: processed.append(entry_id)
    )

    event_consumer._refresh_deferred(redis_client, force=True)
    event_consumer._retry_deferred(conn, redis_client)

    assert processed == [kept_id]
    assert "8" not in event_consumer._deferred
    assert lost_id not in event_consumer._deferred_failures and lost_id not in event_consumer._deferred_retry_at
    assert _pending(redis_client)[lost_id]["consumer"] == "peer"  # never taken back from the peer


def test_refresh_deferred_is_throttled_and_skips_redis_when_nothing_waits(clean_deferred, monkeypatch):
    client = MagicMock()
    client.eval.return_value = ["1-0"]
    monkeypatch.setattr(event_consumer, "_deferred_refreshed_at", 0.0)
    monkeypatch.setattr(event_consumer.time, "monotonic", lambda: 1000.0)

    event_consumer._refresh_deferred(client)  # nothing deferred
    client.eval.assert_not_called()

    event_consumer._deferred["7"] = event_consumer.deque([("1-0", {"tenant_id": "7"})])
    event_consumer._refresh_deferred(client)
    event_consumer._refresh_deferred(client)  # within _DEFERRED_REFRESH_S
    assert client.eval.call_count == 1
    event_consumer._refresh_deferred(client, force=True)
    assert client.eval.call_count == 2
    assert [e for e, _ in event_consumer._deferred["7"]] == ["1-0"]


def test_the_sweep_refreshes_deferred_entries_between_claimed_entries(pg_conn, tenant_id, redis_client, clean_deferred, monkeypatch):
    conn, state = pg_conn
    payload = {"repository": {"full_name": "acme/widgets"}, "sender": {"login": "octocat", "avatar_url": ""}, "ref_type": "tag", "ref": "v9"}
    row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id="d-refresh-1", event_type="create", payload=payload)
    _read_as(redis_client, "dead-consumer", _entry_fields(row_id, "create", tenant_id))
    refreshes = []
    monkeypatch.setattr(event_consumer, "_refresh_deferred", lambda client, force=False: refreshes.append(client))
    monkeypatch.setattr(event_consumer, "_RECLAIM_IDLE_MS", 0)

    event_consumer._sweep_pending(conn, redis_client)

    assert refreshes == [redis_client]


def test_publish_heartbeat_sets_an_expiring_key_the_api_can_read():
    client = MagicMock()
    event_consumer._publish_heartbeat(client)
    key, value = client.set.call_args.args
    assert key == "worker:event_consumer:heartbeat" == event_consumer._HEARTBEAT_REDIS_KEY
    assert abs(float(value) - time.time()) < 5
    assert client.set.call_args.kwargs == {"ex": event_consumer._HEARTBEAT_REDIS_TTL_SECONDS}


def test_publish_heartbeat_swallows_redis_errors():
    client = MagicMock()
    client.set.side_effect = redis.ConnectionError("down")
    event_consumer._publish_heartbeat(client)  # must not raise: a missing heartbeat is the signal



def test_normalize_security_alert_secret_scanning_keeps_details_and_no_severity():
    received_at = datetime(2026, 8, 20, 12, 0, tzinfo=timezone.utc)
    payload = {
        "action": "resolved",
        "alert": {
            "number": 7,
            "secret_type": "github_personal_access_token",
            "secret_type_display_name": "GitHub Personal Access Token",
            "resolution": "revoked",
            "created_at": "2026-08-19T10:00:00Z",
            "updated_at": "2026-08-20T11:00:00Z",
        },
        "repository": {"full_name": "acme/widgets"},
    }

    normalized = event_consumer._normalize_security_alert(
        "secret_scanning_alert", payload, received_at
    )

    assert normalized == {
        "repo": "acme/widgets",
        "kind": "secret_scanning",
        "number": 7,
        "state": "resolved",
        "severity": None,
        "details": {
            "action": "resolved",
            "secret_type": "github_personal_access_token",
            "secret_type_display_name": "GitHub Personal Access Token",
            "resolution": "revoked",
        },
        "created_at": datetime(2026, 8, 19, 10, 0, tzinfo=timezone.utc),
        "updated_at": datetime(2026, 8, 20, 11, 0, tzinfo=timezone.utc),
    }


@pytest.mark.parametrize(
    "action,resolution,state",
    [("created", None, "open"), ("resolved", "revoked", "resolved"), ("reopened", None, "open")],
)
def test_secret_scanning_state_is_derived_from_resolution(action, resolution, state):
    # GitHub's secret_scanning_alert payload has no `state` field (#2059).
    payload = {
        "action": action,
        "alert": {"number": 7, "resolution": resolution},
        "repository": {"full_name": "acme/widgets"},
    }

    normalized = event_consumer._normalize_security_alert("secret_scanning_alert", payload, datetime.now(timezone.utc))

    assert normalized["state"] == state


def test_normalize_security_alert_dependabot_null_advisory_has_no_severity():
    received_at = datetime(2026, 8, 20, 12, 0, tzinfo=timezone.utc)
    payload = {
        "action": "created",
        "alert": {
            "number": 9,
            "state": "open",
            "dependency": {"package": {"ecosystem": "npm", "name": "lodash"}},
            "security_advisory": None,
        },
        "repository": {"full_name": "acme/widgets"},
    }

    normalized = event_consumer._normalize_security_alert(
        "dependabot_alert", payload, received_at
    )

    assert normalized == {
        "repo": "acme/widgets",
        "kind": "dependabot",
        "number": 9,
        "state": "open",
        "severity": None,
        "details": {
            "action": "created",
            "dependency": {"package": {"ecosystem": "npm", "name": "lodash"}},
            "security_advisory": None,
        },
        "created_at": received_at,
        "updated_at": received_at,
    }


def test_normalize_security_alert_without_number_returns_none():
    received_at = datetime(2026, 8, 20, 12, 0, tzinfo=timezone.utc)
    payload = {
        "action": "created",
        "alert": {"state": "open", "security_advisory": None},
        "repository": {"full_name": "acme/widgets"},
    }

    normalized = event_consumer._normalize_security_alert(
        "dependabot_alert", payload, received_at
    )

    assert normalized is None


def test_an_entry_published_before_the_reprocess_commits_is_processed_not_skipped(pg_conn, tenant_id):
    # The API adds the stream entry while it still holds the row lock and the row still reads 'dropped'.
    conn, state = pg_conn
    payload = {"repository": {"full_name": "acme/widgets"}, "sender": {"login": "octocat", "avatar_url": ""}, "ref_type": "tag", "ref": "v1"}
    row_id = _make_delivery(conn, state, tenant_id=tenant_id, delivery_id=f"d-reprocess-{uuid.uuid4().hex}", event_type="create", payload=payload)
    with conn.cursor() as cur:
        cur.execute("UPDATE webhook_deliveries SET status = 'dropped' WHERE id = %s", (row_id,))
    conn.commit()

    with psycopg.connect(event_consumer._DB_URL) as api_conn:
        api_conn.execute("UPDATE webhook_deliveries SET status = 'queued' WHERE id = %s", (row_id,))
        commit = threading.Timer(1.0, api_conn.commit)
        commit.start()
        event_consumer._process_entry(conn, _FakeRedis(), "1-0", _entry_fields(row_id, "create", tenant_id))
        commit.join()

    assert _drop_info(conn, row_id)[0] == "processed"
