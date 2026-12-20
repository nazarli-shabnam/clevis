"""Shared repo_events + repo_event_daily_counts write path for event_consumer and backfill."""

from collections import defaultdict
from datetime import datetime, timedelta, timezone

import psycopg

# Webhook rows are stamped with our receive time, not GitHub's created_at, so a backfilled event and
# its webhook copy never share a timestamp exactly; they land within seconds of each other.
WEBHOOK_TWIN_WINDOW = timedelta(minutes=2)

TwinKey = tuple[str, str, str]  # (repo, event_type, actor)


def webhook_events_between(cur: psycopg.Cursor, *, tenant_id: int, start: datetime, end: datetime) -> dict[TwinKey, list[datetime]]:
    """Webhook-sourced rows (not backfilled ones) near [start, end], grouped for twin matching.

    Backfill ids are 'backfill:<event id>' while webhook ids are GitHub's delivery GUIDs, so
    ON CONFLICT (tenant_id, delivery_id) cannot see that both describe the same real event."""
    cur.execute(
        """
        SELECT repo, event_type, actor, occurred_at FROM repo_events
        WHERE tenant_id = %s AND delivery_id NOT LIKE 'backfill:%%' AND occurred_at BETWEEN %s AND %s
        """,
        (tenant_id, start - WEBHOOK_TWIN_WINDOW, end + WEBHOOK_TWIN_WINDOW),
    )
    index: dict[TwinKey, list[datetime]] = defaultdict(list)
    for repo, event_type, actor, occurred_at in cur.fetchall():
        index[(repo, event_type, actor)].append(occurred_at)
    return index


def stored_delivery_ids(cur: psycopg.Cursor, *, tenant_id: int, delivery_ids: list[str]) -> set[str]:
    """The given delivery ids that are already stored. A replayed backfill id must be skipped before it can
    consume a webhook twin that belongs to an event whose backfill row was re-keyed."""
    cur.execute(
        "SELECT delivery_id FROM repo_events WHERE tenant_id = %s AND delivery_id = ANY(%s)", (tenant_id, delivery_ids)
    )
    return {row[0] for row in cur.fetchall()}


def consume_webhook_twin(index: dict[TwinKey, list[datetime]], *, repo: str, event_type: str, actor: str, occurred_at: datetime) -> bool:
    """True if a webhook row for the same repo/type/actor is within the window; that row is used up,
    so two backfilled events only match two webhook rows (a lone webhook row can't hide both)."""
    times = index.get((repo, event_type, actor), [])
    for i, seen_at in enumerate(times):
        if abs(seen_at - occurred_at) <= WEBHOOK_TWIN_WINDOW:
            del times[i]
            return True
    return False


def adopt_backfilled_twin(
    cur: psycopg.Cursor, *, tenant_id: int, delivery_id: str, repo: str, event_type: str, actor: str, occurred_at: datetime
) -> bool:
    """If a backfilled row for the same repo/type/actor is within the window, re-key the closest one to this
    webhook's delivery id and return True: the webhook is that row's twin, so it must not be inserted as well.

    This is the reverse order of consume_webhook_twin (the backfill ran before the webhook was consumed, e.g.
    deliveries adopted at install time, or a consumer/Redis outage). Re-keying uses the twin up, so a lone
    backfilled row accounts for exactly one webhook event, and the daily rollup is untouched (the event was
    already counted once). A delivery that is already stored is left alone (a replay).
    ponytail: matches on repo/type/actor/time only, since the two sources share no id; two distinct
    identical-looking events inside the window can be mistaken for one pair."""
    cur.execute(
        """
        UPDATE repo_events SET delivery_id = %(delivery_id)s
        WHERE id = (
            SELECT id FROM repo_events
            WHERE tenant_id = %(tenant_id)s AND delivery_id LIKE 'backfill:%%' AND repo = %(repo)s
              AND event_type = %(event_type)s AND actor = %(actor)s AND occurred_at BETWEEN %(lo)s AND %(hi)s
            ORDER BY abs(extract(epoch FROM occurred_at - %(at)s)) LIMIT 1 FOR UPDATE
        )
        AND NOT EXISTS (SELECT 1 FROM repo_events WHERE tenant_id = %(tenant_id)s AND delivery_id = %(delivery_id)s)
        RETURNING id
        """,
        {
            "tenant_id": tenant_id, "delivery_id": delivery_id, "repo": repo, "event_type": event_type, "actor": actor,
            "at": occurred_at, "lo": occurred_at - WEBHOOK_TWIN_WINDOW, "hi": occurred_at + WEBHOOK_TWIN_WINDOW,
        },
    )
    return cur.fetchone() is not None


def is_bot_login(login: str) -> bool:
    """GitHub names every bot account "<name>[bot]" (dependabot[bot], renovate[bot], github-actions[bot])."""
    return login.lower().endswith("[bot]")


def insert_event_and_upsert_daily_count(
    cur: psycopg.Cursor,
    *,
    tenant_id: int,
    delivery_id: str,
    event_type: str,
    actor: str,
    actor_avatar: str,
    repo: str,
    summary: str,
    occurred_at: datetime,
) -> bool:
    """Insert a repo_events row (ON CONFLICT (tenant_id, delivery_id) DO NOTHING) and, only if
    inserted, upsert the daily count. Returns True iff a new row was inserted.

    Caller must `SET app.tenant_id` on this connection first (RLS WITH CHECK).
    """
    cur.execute(
        """
        INSERT INTO repo_events
            (tenant_id, delivery_id, event_type, actor, actor_avatar, repo, summary, occurred_at)
        VALUES (%(tenant_id)s, %(delivery_id)s, %(event_type)s, %(actor)s, %(actor_avatar)s,
                %(repo)s, %(summary)s, %(occurred_at)s)
        ON CONFLICT (tenant_id, delivery_id) DO NOTHING
        RETURNING id
        """,
        {
            "tenant_id": tenant_id,
            "delivery_id": delivery_id,
            "event_type": event_type,
            "actor": actor,
            "actor_avatar": actor_avatar,
            "repo": repo,
            "summary": summary,
            "occurred_at": occurred_at,
        },
    )
    inserted = cur.fetchone() is not None
    if inserted:
        cur.execute(
            """
            INSERT INTO repo_event_daily_counts (tenant_id, repo, event_type, day, count, bot_count)
            VALUES (%(tenant_id)s, %(repo)s, %(event_type)s, %(day)s, 1, %(bot)s)
            ON CONFLICT (tenant_id, repo, event_type, day)
            DO UPDATE SET count = repo_event_daily_counts.count + 1,
                          bot_count = repo_event_daily_counts.bot_count + %(bot)s
            """,
            {
                "bot": 1 if is_bot_login(actor) else 0,
                "tenant_id": tenant_id,
                "repo": repo,
                "event_type": event_type,
                # The session timezone may not be UTC; force UTC so "day" is the UTC calendar day.
                "day": occurred_at.astimezone(timezone.utc).date(),
            },
        )
    return inserted
