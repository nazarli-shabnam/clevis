"""Redis Streams consumer: normalizes queued webhook deliveries into repo_events and friends.

Uses a consumer group so restarts resume from Redis-held state; XPENDING + XCLAIM reclaim
entries from a crashed consumer, and poison pills past _MAX_DELIVERY_ATTEMPTS are XACKed
(webhook_deliveries keeps the raw payload).
"""

import json
import logging
import threading
import time
import uuid
from collections import deque
from datetime import datetime
from pathlib import Path

import psycopg
import redis

import org_membership_store
import repo_events_store
import security_alerts_store
from _sanitize import sanitize_error
from config import plain_db_url, settings

log = logging.getLogger(__name__)

_DB_URL = plain_db_url(settings.database_url.get_secret_value())

# Must match apps/api/src/routers/webhooks.py's _WEBHOOK_STREAM_KEY (no shared code).
_STREAM_KEY = "webhook_events"
_GROUP_NAME = "event_processors"
# Unique per process, not per PID: every container runs the worker as PID 1, so replicas would otherwise
# share one consumer name and _sweep_pending could not tell their own deferred entries from a peer's.
_CONSUMER_NAME = f"worker-{uuid.uuid4().hex[:12]}"

# Security alert events normalize into security_alerts (upsert-on-state-change), not repo_events.
_SECURITY_ALERT_EVENT_TYPES = {"dependabot_alert", "code_scanning_alert", "secret_scanning_alert"}

# member/organization normalize into org_members/repo_collaborators.
# membership/team: safety net for already-queued events until a normalizer exists.
_ORG_MEMBERSHIP_EVENT_TYPES = {"member", "organization"}
_NOT_YET_NORMALIZED_EVENT_TYPES = {"membership", "team"}

# Idle time before a claimed-but-unacked entry is reclaimed.
_RECLAIM_IDLE_MS = 60_000
# A repeatedly-failing entry is dropped so a poison pill can't block reclaim forever.
_MAX_DELIVERY_ATTEMPTS = 5
# How long one member/organization event waits for its tenant's membership lock (held by a reconcile
# job across its GitHub calls) before it is set aside for the pending sweep. Short, because the consumer
# is a single thread: every other tenant's webhooks queue up behind a wait.
_TENANT_LOCK_WAIT_SECONDS = 5.0
# At most this many deferred entries are retried per loop iteration, so a big backlog behind one stuck
# tenant can't delay the pending sweep and new events; the rest wait for the next iteration.
_DEFERRED_RETRY_BUDGET = 50
# Bounded block so the loop still wakes to touch the heartbeat and sweep pending.
_BLOCK_MS = 5_000
_BATCH_SIZE = 10

# Separate from worker.py's HEARTBEAT_FILE; the healthcheck checks both so a hung
# consumer thread fails the container on its own.
_HEARTBEAT_FILE = Path("/tmp/worker_event_consumer_heartbeat")

_client: redis.Redis | None = None


def _redis_client() -> redis.Redis:
    global _client
    if _client is None:
        _client = redis.Redis.from_url(
            settings.redis_url.get_secret_value(),
            decode_responses=True,
            socket_connect_timeout=2,
            # Must exceed _BLOCK_MS, or redis-py raises a false TimeoutError on every idle poll.
            socket_timeout=(_BLOCK_MS / 1000) + 2,
        )
    return _client


def _touch_heartbeat() -> None:
    try:
        _HEARTBEAT_FILE.write_text(str(time.time()))
    except OSError as exc:
        log.warning("could not write event consumer heartbeat file %s: %s", _HEARTBEAT_FILE, exc)


# Mirrors the file heartbeat into Redis so the API's /internal/metrics can report its age (the file lives in this
# container). The TTL outlives a few cycles, so an expired key means the consumer stopped completing them.
_HEARTBEAT_REDIS_KEY = "worker:event_consumer:heartbeat"
_HEARTBEAT_REDIS_TTL_SECONDS = 120


def _publish_heartbeat(client: redis.Redis) -> None:
    try:
        client.set(_HEARTBEAT_REDIS_KEY, str(time.time()), ex=_HEARTBEAT_REDIS_TTL_SECONDS)
    except redis.RedisError as exc:
        log.warning("could not publish event consumer heartbeat to redis: %s", exc)


# Progress inside a long cycle (waiting on a busy tenant lock) refreshes the Redis key too, but at most this often:
# a stalled consumer stops calling it, so the key still expires, while a busy one is not reported as down.
_PROGRESS_PUBLISH_INTERVAL_SECONDS = 10
_last_progress_publish = 0.0


def _progress_heartbeat(client: redis.Redis) -> None:
    global _last_progress_publish
    _touch_heartbeat()
    now = time.monotonic()
    if now - _last_progress_publish >= _PROGRESS_PUBLISH_INTERVAL_SECONDS:
        _last_progress_publish = now
        _publish_heartbeat(client)


def _ensure_group(client: redis.Redis) -> None:
    try:
        client.xgroup_create(_STREAM_KEY, _GROUP_NAME, id="0", mkstream=True)
    except redis.ResponseError as error:
        if "BUSYGROUP" not in str(error):
            raise


def _recreate_group(client: redis.Redis) -> None:
    """Re-create the consumer group after Redis lost it (a restart without persistence, FLUSHALL, a deleted
    key). Created from the start of the stream: replaying retained entries is safe because every ingested
    event type's write is an idempotent upsert (see webhook_requeue_sweep.py), and entries that were
    delivered but never acknowledged are not lost either way -- their webhook_deliveries rows are still
    'queued' and the API's requeue sweep puts them back on the stream. Never raises: a failure here (Redis
    still down) is logged and retried on the next pass of the run loop."""
    log.warning("consumer group %s is missing from stream %s (Redis restarted or lost it); recreating it", _GROUP_NAME, _STREAM_KEY)
    try:
        _ensure_group(client)
    except (redis.RedisError, OSError):
        log.exception("could not recreate consumer group %s", _GROUP_NAME)
        time.sleep(5)


def _is_ref_only_push(payload: dict) -> bool:
    """A push that only creates or deletes a branch or tag (delete-on-merge, say), so nobody pushed commits.
    GitHub sends a separate `create` event for a new branch or tag, which is recorded (#1387, #2144)."""
    if payload.get("deleted") is True or (payload.get("ref") or "").startswith("refs/tags/"):
        return True
    return payload.get("created") is True and not payload.get("commits")


def _summarize(event_type: str, payload: dict) -> str:
    """Per-event-type summary text from the raw webhook body."""
    if event_type == "push":
        commits = payload.get("commits") or []
        count = len(commits)
        branch = (payload.get("ref") or "").removeprefix("refs/heads/")
        noun = "commit" if count == 1 else "commits"
        return f"pushed {count} {noun} to {branch}" if branch else f"pushed {count} {noun}"

    if event_type == "pull_request":
        pr = payload.get("pull_request") or {}
        action = payload.get("action", "")
        verb = "merged" if action == "closed" and pr.get("merged") else action
        return f"{verb} PR #{payload.get('number')}: {pr.get('title', '')}"

    if event_type == "issues":
        issue = payload.get("issue") or {}
        action = payload.get("action", "")
        return f"{action} issue #{issue.get('number')}: {issue.get('title', '')}"

    if event_type == "release":
        release = payload.get("release") or {}
        return f"created release {release.get('tag_name', '')}"

    if event_type == "create":
        ref_type = payload.get("ref_type", "")
        ref = payload.get("ref") or ""
        return f"created {ref_type} {ref}".strip()

    return event_type


def _normalize(event_type: str, payload: dict, received_at: datetime) -> dict | None:
    """Return repo_events column values, or None for a malformed payload.

    The receiver only validates JSON-ness, so don't crash the loop on bad shapes."""
    repository = payload.get("repository") or {}
    sender = payload.get("sender") or {}
    repo_full_name = repository.get("full_name")
    if not repo_full_name:
        return None
    return {
        "event_type": event_type,
        "actor": sender.get("login", ""),
        "actor_avatar": sender.get("avatar_url", ""),
        "repo": repo_full_name,
        "summary": _summarize(event_type, payload),
        # No common top-level timestamp across payload shapes; use ingestion time.
        "occurred_at": received_at,
    }


# event_type -> security_alerts.kind, using GitHub REST API's alert vocabulary.
_ALERT_KIND_BY_EVENT_TYPE = {
    "dependabot_alert": "dependabot",
    "code_scanning_alert": "code_scanning",
    "secret_scanning_alert": "secret_scanning",
}


def _parse_alert_timestamp(value: str | None, fallback: datetime) -> datetime:
    """Parse GitHub's trailing-'Z' ISO 8601 (fromisoformat rejects it before 3.11).

    Falls back to received_at for a missing/malformed value."""
    if not value:
        return fallback
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return fallback


def _normalize_security_alert(event_type: str, payload: dict, received_at: datetime) -> dict | None:
    """Return security_alerts column values, or None for a malformed payload."""
    repository = payload.get("repository") or {}
    repo_full_name = repository.get("full_name")
    alert = payload.get("alert") or {}
    number = alert.get("number")
    if not repo_full_name or number is None:
        return None

    kind = _ALERT_KIND_BY_EVENT_TYPE[event_type]
    state = alert.get("state", "")
    if kind == "dependabot":
        severity = (alert.get("security_advisory") or {}).get("severity")
        details = {
            "action": payload.get("action"),
            "dependency": alert.get("dependency"),
            "security_advisory": alert.get("security_advisory"),
        }
    elif kind == "code_scanning":
        # rule.severity is error/warning/note; the critical/high/medium/low tier the alert sweep and
        # the UI use is rule.security_severity_level (absent for non-security rules, which fall back).
        rule = alert.get("rule") or {}
        severity = rule.get("security_severity_level") or rule.get("severity")
        details = {
            "action": payload.get("action"),
            "rule": alert.get("rule"),
            "tool": alert.get("tool"),
        }
    else:  # secret_scanning -- no severity in GitHub's payload for this alert type
        severity = None
        # GitHub's webhook alert carries no `state`, only a `resolution` once it is closed.
        state = "resolved" if alert.get("resolution") else "open"
        details = {
            "action": payload.get("action"),
            "secret_type": alert.get("secret_type"),
            "secret_type_display_name": alert.get("secret_type_display_name"),
            # Only present once the alert is resolved.
            "resolution": alert.get("resolution"),
        }

    return {
        "repo": repo_full_name,
        "kind": kind,
        "number": number,
        "state": state,
        "severity": severity,
        "details": details,
        "created_at": _parse_alert_timestamp(alert.get("created_at"), received_at),
        "updated_at": _parse_alert_timestamp(alert.get("updated_at"), received_at),
    }


def _normalize_member_event(payload: dict) -> dict | None:
    """Return repo_collaborators column values for a `member` event, or None if malformed.

    `changes.permission` is optional on both 'added' and 'edited' per GitHub's schemas; an 'added' event may carry
    `changes.role_name` instead, which is used next, and "unknown" is the last fallback (the identity check treats
    it as possibly admin). is_outside_collaborator is None: this event can't determine it; the reconciliation
    poll fills it in."""
    repository = payload.get("repository") or {}
    repo_full_name = repository.get("full_name")
    member = payload.get("member") or {}
    login = member.get("login")
    if not repo_full_name or not login:
        return None

    changes = payload.get("changes") or {}
    permission = (changes.get("permission") or {}).get("to") or (changes.get("role_name") or {}).get("to")
    return {
        "repo": repo_full_name,
        "login": login,
        "permission": permission or "unknown",
        "is_outside_collaborator": None,
    }


def _normalize_organization_event(payload: dict) -> dict | None:
    """Return org_members column values for member_added/member_removed, else None.

    `role`/`avatar_url` use `or` fallbacks: GitHub can send explicit nulls, and both
    columns are NOT NULL, so a None would leave the entry unacked forever."""
    membership = payload.get("membership") or {}
    user = membership.get("user") or {}
    login = user.get("login")
    if not login:
        return None
    return {
        "login": login,
        "avatar_url": user.get("avatar_url") or "",
        "role": membership.get("role") or "member",
    }


_DROP_ERROR_MAX = 300


def _mark_dropped(
    pg_conn: psycopg.Connection, delivery_row_id: str | int, reason: str, error: str | None = None
) -> None:
    """Give a delivery the consumer is abandoning a terminal status. Left at 'queued' it would look stuck,
    and webhook_requeue_sweep would re-queue it every tick forever (and crowd out genuinely stuck rows).

    ``reason`` is a short code and ``error`` a short detail (already free of tokens), kept on the row so an admin
    can see why it was dropped; both are cleared if the delivery is reprocessed."""
    with pg_conn.cursor() as cur:
        cur.execute(
            "UPDATE webhook_deliveries SET status = 'dropped', drop_reason = %s, drop_error = %s "
            "WHERE id = %s AND status IN ('queued', 'queue_failed')",
            (reason, error[:_DROP_ERROR_MAX] if error else None, delivery_row_id),
        )
    pg_conn.commit()


# Why each still-unacked entry last failed, so a drop for exhausted attempts can say more than the count.
# Only the consumer thread touches it; a restart forgets it and the count message is used alone.
_last_errors: dict[str, str] = {}
# An entry a peer finishes is never popped here, so the oldest are evicted past this size.
_LAST_ERRORS_MAX = 1000


def _remember_error(entry_id: str, exc: Exception) -> None:
    _last_errors[entry_id] = sanitize_error(exc)
    if len(_last_errors) > _LAST_ERRORS_MAX:
        del _last_errors[next(iter(_last_errors))]


class TenantLockBusy(Exception):
    """The tenant's membership lock is held elsewhere, so the entry can't be processed yet."""


# Membership entries set aside because their tenant's lock was busy, per tenant in arrival order. They stay
# unacked in Redis, so a crash still recovers them through the pending sweep. Kept locally (rather than
# left to that sweep) so that waiting costs no delivery attempt (a removal must not be dropped for
# waiting out a long reconcile) and so a tenant's later events can't overtake an earlier one (a stale
# "added" processed after a newer "removed" would resurrect access). Only the consumer thread touches it.
_deferred: dict[str, deque] = {}
# Failed (not merely blocked) attempts per deferred entry id; at _MAX_DELIVERY_ATTEMPTS it is dropped like
# any poison pill, so a permanently failing head can't hold its tenant's later events back forever.
_deferred_failures: dict[str, int] = {}
# A failed deferred entry is not retried before this many seconds have passed (monotonic deadline kept in
# _deferred_retry_at). Without it the retry loop (every few seconds) would burn all the attempts on a
# short outage and drop a member removal; with it the attempts span about as long as the pending sweep's.
_DEFERRED_FAILURE_BACKOFF_S = _RECLAIM_IDLE_MS / 1000
_deferred_retry_at: dict[str, float] = {}
# Deferred entries stay in this consumer's pending list, where a peer's _sweep_pending would see them go idle
# past _RECLAIM_IDLE_MS while they wait out a long reconcile, claim and process them, and leave this process
# to run them a second time from _deferred, possibly after newer events (#1684). _refresh_deferred re-claims
# them for this consumer at most this often, well inside _RECLAIM_IDLE_MS, which resets their idle time.
_DEFERRED_REFRESH_S = 10.0
_deferred_refreshed_at = 0.0
# Atomic per entry: re-claim it (JUSTID: no delivery attempt is counted) only while it is still pending for
# this consumer, so a refresh can never take back an entry a peer already claimed. Returns the ids kept.
_REFRESH_OWNED_LUA = """
local kept = {}
for i = 3, #ARGV do
  local p = redis.call('XPENDING', KEYS[1], ARGV[1], ARGV[i], ARGV[i], 1)
  if p[1] and p[1][2] == ARGV[2] then
    redis.call('XCLAIM', KEYS[1], ARGV[1], ARGV[2], 0, ARGV[i], 'JUSTID')
    kept[#kept + 1] = ARGV[i]
  end
end
return kept
"""


def _tenant_key(fields: dict) -> str:
    return str(fields.get("tenant_id") or "")


def _dispatch(pg_conn: psycopg.Connection, redis_client: redis.Redis, entry_id: str, fields: dict) -> None:
    """_process_entry, but a membership entry whose tenant lock is busy (or that has an earlier entry
    waiting on it) is queued locally instead of raising."""
    key = _tenant_key(fields)
    if fields.get("event_type") in _ORG_MEMBERSHIP_EVENT_TYPES and key in _deferred:
        # A recreated group replays from 0 and can redeliver an entry that is already waiting.
        if not any(queued_id == entry_id for queued_id, _ in _deferred[key]):
            _deferred[key].append((entry_id, fields))
        return
    try:
        _process_entry(pg_conn, redis_client, entry_id, fields)
    except TenantLockBusy:
        log.info("stream entry %s deferred: membership lock for tenant %s is busy", entry_id, key)
        _deferred.setdefault(key, deque()).append((entry_id, fields))


def _refresh_deferred(redis_client: redis.Redis, *, force: bool = False) -> None:
    """Keep this consumer's deferred entries from looking idle to a peer (see _DEFERRED_REFRESH_S), and
    forget any it no longer owns: a peer that claimed one anyway (this process stalled past
    _RECLAIM_IDLE_MS) now processes it, so running it here as well would apply it twice and out of order."""
    global _deferred_refreshed_at
    if not _deferred:
        return
    now = time.monotonic()
    if not force and now - _deferred_refreshed_at < _DEFERRED_REFRESH_S:
        return
    ids = [entry_id for queue in _deferred.values() for entry_id, _ in queue]
    owned = set(redis_client.eval(_REFRESH_OWNED_LUA, 1, _STREAM_KEY, _GROUP_NAME, _CONSUMER_NAME, *ids))
    _deferred_refreshed_at = now
    for key in list(_deferred):
        kept = deque(item for item in _deferred[key] if item[0] in owned)
        for entry_id, _ in _deferred[key]:
            if entry_id not in owned:
                log.warning("deferred stream entry %s was claimed by another consumer; leaving it to that consumer", entry_id)
                _deferred_failures.pop(entry_id, None)
                _deferred_retry_at.pop(entry_id, None)
        if kept:
            _deferred[key] = kept
        else:
            _deferred.pop(key, None)


def _retry_deferred(pg_conn: psycopg.Connection, redis_client: redis.Redis) -> None:
    """Non-waiting attempts, oldest entry of each tenant first, at most _DEFERRED_RETRY_BUDGET per call.

    A tenant stops at its first entry that is still blocked or just failed: later entries must not
    overtake it. A failing head is retried on later calls and dropped after _MAX_DELIVERY_ATTEMPTS."""
    budget = _DEFERRED_RETRY_BUDGET
    for key in list(_deferred):
        queue = _deferred[key]
        while queue and budget > 0:
            entry_id, fields = queue[0]
            if time.monotonic() < _deferred_retry_at.get(entry_id, 0.0):
                break  # backing off after a failure; later entries of this tenant wait behind it
            budget -= 1
            try:
                _process_entry(pg_conn, redis_client, entry_id, fields, lock_wait_s=0)
            except TenantLockBusy:
                break
            except Exception as exc:
                log.exception("failed to process deferred stream entry %s", entry_id)
                _rollback_quietly(pg_conn)
                failures = _deferred_failures.get(entry_id, 0) + 1
                if failures < _MAX_DELIVERY_ATTEMPTS:
                    _deferred_failures[entry_id] = failures
                    _deferred_retry_at[entry_id] = time.monotonic() + _DEFERRED_FAILURE_BACKOFF_S
                    break
                log.error("deferred stream entry %s failed %d times, dropping", entry_id, failures)
                row_id = fields.get("delivery_row_id")
                if row_id is not None:
                    _mark_dropped(pg_conn, row_id, "too_many_failures", sanitize_error(exc))
                redis_client.xack(_STREAM_KEY, _GROUP_NAME, entry_id)
            _deferred_failures.pop(entry_id, None)
            _deferred_retry_at.pop(entry_id, None)
            queue.popleft()
        if not queue:
            _deferred.pop(key, None)
        if budget <= 0:
            break


def _delivery_is_live(cur, delivery_row_id, tenant_id: int) -> bool:
    """Lock the delivery row until the surrounding commit and report whether it is still to be processed for
    the tenant it was read with.

    Run inside the write transaction, right before the writes: the API drops a tenant's waiting deliveries when
    its last installation is removed (#1324), and that UPDATE blocks on this lock, so a write already under way
    commits before the purge deletes it, while one that starts later sees 'dropped'.

    A 'processed' row is not live either: its writes were committed together with that status, so the entry is
    only here again because the XACK after the commit failed. Running it again after an uninstall purge would put
    back the rows the purge deleted (repo_events, the daily counts), so it is acknowledged without writing.

    A row handed back in the meantime (tenant_id NULL, see the API's _enqueue_adopted) is out of reach of that
    purge's UPDATE. It stays 'queued', so the next sync of the installation adopts and enqueues it again."""
    cur.execute("SELECT status, tenant_id FROM webhook_deliveries WHERE id = %s FOR UPDATE", (delivery_row_id,))
    row = cur.fetchone()
    return row is not None and row[0] not in ("dropped", "processed") and row[1] == tenant_id


def _redelivery_of_processed(cur, tenant_id: int, delivery_id: str | None, delivery_row_id) -> bool:
    """Whether another row of this tenant with the same GitHub delivery id was already processed (the key the
    repo_events dedupe uses). A first delivery that failed or is still queued does not count."""
    if not delivery_id:
        return False
    cur.execute(
        "SELECT 1 FROM webhook_deliveries WHERE tenant_id = %s AND delivery_id = %s AND id <> %s AND status = 'processed' LIMIT 1",
        (tenant_id, delivery_id, delivery_row_id),
    )
    return cur.fetchone() is not None


def _skip_dropped(pg_conn: psycopg.Connection, redis_client: redis.Redis, entry_id: str, delivery_row_id) -> None:
    """Ack a delivery that is no longer to be processed: dropped after it was queued (the tenant uninstalled the
    App), already processed (a redelivery after a failed XACK) or taken from this tenant; writes nothing."""
    pg_conn.rollback()
    log.info("webhook_deliveries row %s was dropped, already processed or handed back, skipping", delivery_row_id)
    redis_client.xack(_STREAM_KEY, _GROUP_NAME, entry_id)


def _process_entry(
    pg_conn: psycopg.Connection,
    redis_client: redis.Redis,
    entry_id: str,
    fields: dict,
    lock_wait_s: float | None = None,
) -> None:
    delivery_row_id = fields.get("delivery_row_id")
    if delivery_row_id is None:
        log.error("stream entry %s missing delivery_row_id, dropping: %r", entry_id, fields)
        redis_client.xack(_STREAM_KEY, _GROUP_NAME, entry_id)
        return

    with pg_conn.cursor() as cur:
        cur.execute(
            "SELECT tenant_id, delivery_id, event_type, payload, received_at, status FROM webhook_deliveries WHERE id = %s",
            (delivery_row_id,),
        )
        row = cur.fetchone()

    if row is None:
        log.error("webhook_deliveries row %s referenced by stream entry %s not found, dropping", delivery_row_id, entry_id)
        redis_client.xack(_STREAM_KEY, _GROUP_NAME, entry_id)
        return

    tenant_id, delivery_id, event_type, payload_bytes, received_at, status = row
    if status == "dropped":
        # An admin reprocess publishes the entry before it commits: wait on its row lock and look again.
        with pg_conn.cursor() as cur:
            cur.execute("SELECT status FROM webhook_deliveries WHERE id = %s FOR UPDATE", (delivery_row_id,))
            locked = cur.fetchone()
            status = locked[0] if locked else "dropped"
        pg_conn.rollback()
    if status in ("dropped", "processed"):
        return _skip_dropped(pg_conn, redis_client, entry_id, delivery_row_id)
    if tenant_id is None:
        # No tenant to scope a normalized row to. Ack so it doesn't sit pending forever;
        # the raw payload stays in webhook_deliveries.
        log.warning("webhook_deliveries row %s has no tenant_id, skipping normalization", delivery_row_id)
        redis_client.xack(_STREAM_KEY, _GROUP_NAME, entry_id)
        return

    if event_type in _NOT_YET_NORMALIZED_EVENT_TYPES:
        # No normalizer for membership/team. Ack, but leave webhook_deliveries.status
        # 'queued' so a future consumer can still find it.
        log.debug("webhook_deliveries row %s is a %s event with no consumer yet, leaving queued", delivery_row_id, event_type)
        redis_client.xack(_STREAM_KEY, _GROUP_NAME, entry_id)
        return

    try:
        payload = json.loads(payload_bytes)
    except json.JSONDecodeError:
        log.error("webhook_deliveries row %s has malformed JSON payload, dropping", delivery_row_id)
        _mark_dropped(pg_conn, delivery_row_id, "malformed_payload", "The stored body is not valid JSON")
        redis_client.xack(_STREAM_KEY, _GROUP_NAME, entry_id)
        return

    if event_type in _ORG_MEMBERSHIP_EVENT_TYPES:
        # Held for the whole write so it can't land between the reconciliation job's roster
        # fetch and snapshot apply.
        if org_membership_store.try_acquire_tenant_lock(
            pg_conn,
            tenant_id,
            timeout_s=_TENANT_LOCK_WAIT_SECONDS if lock_wait_s is None else lock_wait_s,
            on_wait=lambda: _progress_heartbeat(redis_client),
        ) is None:
            raise TenantLockBusy(tenant_id)
        try:
            with pg_conn.cursor() as cur:
                cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
                if not _delivery_is_live(cur, delivery_row_id, tenant_id):
                    return _skip_dropped(pg_conn, redis_client, entry_id, delivery_row_id)
                if _redelivery_of_processed(cur, tenant_id, delivery_id, delivery_row_id):
                    # GitHub reuses the delivery GUID on a redelivery, which arrives with a fresh received_at: an
                    # old "removed" replayed after a re-add would pass the out-of-order guard and revoke the member.
                    log.info("webhook_deliveries row %s redelivers an already processed %s event, skipping", delivery_row_id, event_type)
                    cur.execute("UPDATE webhook_deliveries SET status = 'processed' WHERE id = %s", (delivery_row_id,))
                    pg_conn.commit()
                    redis_client.xack(_STREAM_KEY, _GROUP_NAME, entry_id)
                    return
                if event_type == "member":
                    member_normalized = _normalize_member_event(payload)
                    action = payload.get("action")
                    if member_normalized is None:
                        log.error("webhook_deliveries row %s has no repository.full_name or member.login, dropping", delivery_row_id)
                        _mark_dropped(pg_conn, delivery_row_id, "missing_fields", "No repository.full_name or member.login")
                        redis_client.xack(_STREAM_KEY, _GROUP_NAME, entry_id)
                        return
                    if action == "removed":
                        org_membership_store.remove_repo_collaborator(
                            cur, tenant_id=tenant_id, repo=member_normalized["repo"], login=member_normalized["login"],
                            event_received_at=received_at,
                        )
                    else:
                        # Same out-of-order gap as org members. A later reconcile prunes a resurrected row only when
                        # the login is neither a member nor an outside collaborator, the roster is complete (2FA
                        # overlay and outside-collaborator list both available) and granted_at < synced_at; otherwise
                        # it persists until its next "removed" (see org_membership_store's docstring).
                        org_membership_store.upsert_repo_collaborator(cur, tenant_id=tenant_id, granted_at=received_at, **member_normalized)
                else:  # organization
                    action = payload.get("action")
                    if action == "member_removed":
                        login = ((payload.get("membership") or {}).get("user") or {}).get("login")
                        if not login:
                            log.error("webhook_deliveries row %s has no membership.user.login, dropping", delivery_row_id)
                            _mark_dropped(pg_conn, delivery_row_id, "missing_fields", "No membership.user.login")
                            redis_client.xack(_STREAM_KEY, _GROUP_NAME, entry_id)
                            return
                        org_membership_store.remove_org_member(cur, tenant_id=tenant_id, login=login, event_received_at=received_at)
                        gh_user_id = ((payload.get("membership") or {}).get("user") or {}).get("id")
                        # A surviving org_members row means this removal is older than a re-add.
                        cur.execute("SELECT 1 FROM org_members WHERE tenant_id = %s AND login = %s", (tenant_id, login))
                        if isinstance(gh_user_id, int) and cur.fetchone() is None:
                            org_membership_store.revoke_github_membership(
                                cur, tenant_id=tenant_id, github_user_id=gh_user_id, login=login
                            )
                    elif action == "member_added":
                        org_normalized = _normalize_organization_event(payload)
                        if org_normalized is None:
                            log.error("webhook_deliveries row %s has no membership.user.login, dropping", delivery_row_id)
                            _mark_dropped(pg_conn, delivery_row_id, "missing_fields", "No membership.user.login")
                            redis_client.xack(_STREAM_KEY, _GROUP_NAME, entry_id)
                            return
                        # A late duplicate of an "added" whose "removed" was already processed re-inserts the row (no
                        # tombstones; accepted, see org_membership_store's docstring): the next reconcile removes it.
                        org_membership_store.upsert_org_member(cur, tenant_id=tenant_id, added_at=received_at, **org_normalized)
                    else:
                        # member_invited/renamed/deleted don't affect org_members -- ack as a no-op.
                        log.debug("webhook_deliveries row %s is an organization/%s event, no-op for org_members", delivery_row_id, action)
                cur.execute("UPDATE webhook_deliveries SET status = 'processed' WHERE id = %s", (delivery_row_id,))
            pg_conn.commit()
            redis_client.xack(_STREAM_KEY, _GROUP_NAME, entry_id)
            return
        except BaseException:
            # Any failure, not just psycopg.Error, must roll back before release_tenant_lock:
            # that call commits, so a KeyError/TypeError raised after a write would otherwise
            # commit the partial write. For a DB error it also avoids pg_advisory_unlock failing
            # on an aborted transaction and leaking the lock. Re-raised for the caller's handling.
            pg_conn.rollback()
            raise
        finally:
            org_membership_store.release_tenant_lock(pg_conn, tenant_id)

    if event_type in _SECURITY_ALERT_EVENT_TYPES:
        alert_normalized = _normalize_security_alert(event_type, payload, received_at)
        if alert_normalized is None:
            log.error("webhook_deliveries row %s has no repository.full_name or alert.number, dropping", delivery_row_id)
            _mark_dropped(pg_conn, delivery_row_id, "missing_fields", "No repository.full_name or alert.number")
            redis_client.xack(_STREAM_KEY, _GROUP_NAME, entry_id)
            return

        with pg_conn.cursor() as cur:
            # Session context for RLS; see the repo_events branch below.
            cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
            if not _delivery_is_live(cur, delivery_row_id, tenant_id):
                return _skip_dropped(pg_conn, redis_client, entry_id, delivery_row_id)
            # GitHub sends state null for a code scanning alert found outside the default branch (a pull
            # request, say). It isn't an alert on the repo, so nothing is stored or changed (#2142).
            if alert_normalized["state"] is not None:
                security_alerts_store.upsert_security_alert(cur, tenant_id=tenant_id, **alert_normalized)
            cur.execute("UPDATE webhook_deliveries SET status = 'processed' WHERE id = %s", (delivery_row_id,))
        pg_conn.commit()
        redis_client.xack(_STREAM_KEY, _GROUP_NAME, entry_id)
        return

    if (event_type == "release" and payload.get("action") != "published") or (
        event_type == "push" and _is_ref_only_push(payload)
    ):
        # GitHub sends created/published/released/edited/deleted separately, so one publish arrives as
        # several deliveries; only "published" is recorded so a release is counted once. A push that only
        # creates or deletes a ref is not recorded either, see _is_ref_only_push.
        with pg_conn.cursor() as cur:
            cur.execute("UPDATE webhook_deliveries SET status = 'processed' WHERE id = %s", (delivery_row_id,))
        pg_conn.commit()
        redis_client.xack(_STREAM_KEY, _GROUP_NAME, entry_id)
        return

    normalized = _normalize(event_type, payload, received_at)
    if normalized is None:
        log.error("webhook_deliveries row %s has no repository.full_name, dropping", delivery_row_id)
        _mark_dropped(pg_conn, delivery_row_id, "missing_fields", "No repository.full_name")
        redis_client.xack(_STREAM_KEY, _GROUP_NAME, entry_id)
        return

    with pg_conn.cursor() as cur:
        # Plain SET (not SET LOCAL) read by this table's RLS policy, scoped to this
        # connection -- narrower than granting clevis_worker BYPASSRLS.
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        if not _delivery_is_live(cur, delivery_row_id, tenant_id):
            return _skip_dropped(pg_conn, redis_client, entry_id, delivery_row_id)
        # An install-time (or gap-heal) backfill may already have stored this event under a backfill id;
        # counting it again here would double it in repo_events and the daily rollup (issue #1388).
        if not repo_events_store.adopt_backfilled_twin(
            cur, tenant_id=tenant_id, delivery_id=delivery_id, repo=normalized["repo"],
            event_type=normalized["event_type"], actor=normalized["actor"], occurred_at=normalized["occurred_at"],
        ):
            repo_events_store.insert_event_and_upsert_daily_count(cur, tenant_id=tenant_id, delivery_id=delivery_id, **normalized)
        cur.execute("UPDATE webhook_deliveries SET status = 'processed' WHERE id = %s", (delivery_row_id,))
    pg_conn.commit()
    redis_client.xack(_STREAM_KEY, _GROUP_NAME, entry_id)


def _rollback_quietly(pg_conn: psycopg.Connection) -> None:
    """Clear an aborted transaction after a failed entry so the shared connection stays
    usable for the rest of the batch."""
    try:
        pg_conn.rollback()
    except Exception:  # noqa: BLE001 -- best effort; the outer loop reconnects on a dead conn
        log.exception("rollback after a failed stream entry itself failed")


def _sweep_pending(pg_conn: psycopg.Connection, redis_client: redis.Redis) -> None:
    """Reclaim entries idle past _RECLAIM_IDLE_MS, or drop ones that failed too many times."""
    # Entries waiting locally on a busy tenant lock are being handled; reclaiming them would re-run them
    # out of order and spend delivery attempts on a wait. They are filtered out, and the listing is paged
    # past them, so a first page made up entirely of waiting entries can't hide the ones behind it.
    waiting = {entry_id for queue in _deferred.values() for entry_id, _ in queue}
    pending: list = []
    cursor = "-"
    while True:
        page = redis_client.xpending_range(
            _STREAM_KEY, _GROUP_NAME, min=cursor, max="+", count=100, idle=_RECLAIM_IDLE_MS
        )
        pending = [p for p in page if p["message_id"] not in waiting]
        if pending or len(page) < 100:
            break
        cursor = f"({page[-1]['message_id']}"  # exclusive: continue after the last entry seen
    if not pending:
        return

    # >= / <, not > / <=: XCLAIM increments times_delivered before processing, so
    # otherwise an entry at the limit gets one extra attempt.
    to_drop = [p["message_id"] for p in pending if p["times_delivered"] >= _MAX_DELIVERY_ATTEMPTS]
    to_claim = [p["message_id"] for p in pending if p["times_delivered"] < _MAX_DELIVERY_ATTEMPTS]

    for message_id in to_drop:
        # A peer may have dropped and acked it since the listing; an admin may then have reprocessed the row.
        if not redis_client.xpending_range(_STREAM_KEY, _GROUP_NAME, min=message_id, max=message_id, count=1, idle=0):
            continue
        log.error("stream entry %s exceeded %d delivery attempts, dropping", message_id, _MAX_DELIVERY_ATTEMPTS)
        for _entry_id, entry_fields in redis_client.xrange(_STREAM_KEY, min=message_id, max=message_id):
            row_id = entry_fields.get("delivery_row_id")
            if row_id is not None:
                _mark_dropped(
                    pg_conn, row_id, "delivery_attempts_exceeded",
                    f"Delivered {_MAX_DELIVERY_ATTEMPTS} times without being acknowledged"
                    + (f": {_last_errors[message_id]}" if message_id in _last_errors else ""),
                )
        redis_client.xack(_STREAM_KEY, _GROUP_NAME, message_id)
        _last_errors.pop(message_id, None)

    if not to_claim:
        return
    claimed = redis_client.xclaim(_STREAM_KEY, _GROUP_NAME, _CONSUMER_NAME, min_idle_time=_RECLAIM_IDLE_MS, message_ids=to_claim)
    for entry_id, fields in claimed:
        # Each entry can wait up to _TENANT_LOCK_WAIT_SECONDS, so a long batch must not let the deferred go idle.
        _refresh_deferred(redis_client)
        try:
            _dispatch(pg_conn, redis_client, entry_id, fields)
            _last_errors.pop(entry_id, None)
        except Exception as exc:
            log.exception("failed to process reclaimed stream entry %s", entry_id)
            _remember_error(entry_id, exc)
            _rollback_quietly(pg_conn)


def run() -> None:
    # Retried: this daemon thread has no supervisor, so an uncaught exception (e.g. Redis
    # not up yet at startup) would kill the consumer silently.
    redis_client = None
    while redis_client is None:
        try:
            redis_client = _redis_client()
            _ensure_group(redis_client)
        except (redis.RedisError, OSError):
            log.exception("event consumer initialization error")
            redis_client = None
            time.sleep(5)
    log.info("event consumer started, group=%s consumer=%s", _GROUP_NAME, _CONSUMER_NAME)
    _touch_heartbeat()  # initialised and connected: healthy until the first cycle completes
    _publish_heartbeat(redis_client)

    group_was_missing = False  # the previous cycle also found the group gone
    while True:
        cycle_completed = False
        group_missing = False
        try:
            with psycopg.connect(_DB_URL) as pg_conn:
                _refresh_deferred(redis_client)
                _retry_deferred(pg_conn, redis_client)
                _sweep_pending(pg_conn, redis_client)

                response = redis_client.xreadgroup(
                    _GROUP_NAME, _CONSUMER_NAME, {_STREAM_KEY: ">"}, count=_BATCH_SIZE, block=_BLOCK_MS
                )
                for _stream_key, entries in response or []:
                    for entry_id, fields in entries:
                        _refresh_deferred(redis_client)
                        try:
                            _dispatch(pg_conn, redis_client, entry_id, fields)
                        except Exception as exc:
                            _remember_error(entry_id, exc)
                            # Left unacked on purpose; _sweep_pending reclaims it later. Roll back first so
                            # an aborted transaction doesn't poison the rest of the batch.
                            log.exception("failed to process stream entry %s", entry_id)
                            _rollback_quietly(pg_conn)
            cycle_completed = True
        except redis.ResponseError as error:
            if "NOGROUP" in str(error):
                group_missing = True
                _recreate_group(redis_client)
                if group_was_missing:
                    # Recreated last pass and it is gone again (or never took): don't spin on it.
                    time.sleep(5)
            else:
                log.exception("event consumer connection error")
                time.sleep(5)
        except (psycopg.OperationalError, redis.RedisError):
            log.exception("event consumer connection error")
            time.sleep(5)
        except Exception:
            log.exception("event consumer loop error")
            time.sleep(5)
        group_was_missing = group_missing
        if cycle_completed:
            # Only a cycle that reached Redis and Postgres counts as alive, so the container healthcheck
            # goes unhealthy when the consumer is stuck in an error loop instead of being refreshed by it.
            _touch_heartbeat()
            _publish_heartbeat(redis_client)


def start_background_thread() -> threading.Thread:
    thread = threading.Thread(target=run, daemon=True, name="event-consumer")
    thread.start()
    return thread
