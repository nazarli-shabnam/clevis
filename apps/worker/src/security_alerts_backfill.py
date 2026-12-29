"""Backfill of already-open Dependabot, code scanning and secret scanning alerts into security_alerts.

The webhook path only sees alerts raised after the App was installed, so a repo with old critical alerts could
look clean until a new alert event arrived. This reads each repo's open Dependabot, code scanning and secret
scanning alerts through GitHub's REST list endpoints and records, per (repo, kind), that the list was read in
full (security_alert_syncs), which is what lets the API trust the stored rows for that repo and kind.

REST alert objects have the same fields as the webhook payloads' ``alert``, so they go through the event
consumer's own normalizer and the same upsert.
"""

from datetime import datetime, timedelta, timezone

import httpx

import event_consumer
from backfill import _get_with_retry, _is_secondary_rate_limit

_PER_PAGE = 100
# Bound on the alert pages read per (repo, kind), so a looping Link header can't run forever. A listing
# that would exceed it is NOT recorded as complete.
_MAX_PAGES = 30
_MAX_REPOS = 500

# security_alerts.kind -> the list endpoint (all with state=open).
_ALERT_PATHS = {
    "dependabot": "dependabot/alerts",
    "code_scanning": "code-scanning/alerts",
    "secret_scanning": "secret-scanning/alerts",
}
# security_alerts.kind -> the webhook event type the consumer's normalizer expects.
_EVENT_TYPE = {kind: f"{kind}_alert" for kind in _ALERT_PATHS}


class IncompleteListing(Exception):
    """A list could not be read in full (page cap or a non-list body); its alerts must not count as complete."""


def list_repos(client: httpx.Client, base: str, headers: dict, account_login: str, account_type: str) -> list[str]:
    """Full names of the repos the token can see, newest push first, capped at _MAX_REPOS."""
    if account_type == "User":
        path, params, items_key = "/installation/repositories", {"per_page": _PER_PAGE}, "repositories"
    else:
        path, params, items_key = f"/orgs/{account_login}/repos", {"per_page": _PER_PAGE, "sort": "pushed"}, None
    url = f"{base}{path}"
    repos: list[dict] = []
    for _ in range(_MAX_PAGES):
        resp = _get_with_retry(client, url, headers, params)
        resp.raise_for_status()
        body = resp.json()
        page = body.get(items_key, []) if items_key and isinstance(body, dict) else body
        if not isinstance(page, list):
            raise IncompleteListing(f"{path} returned a body that is not a list")
        repos.extend(r for r in page if isinstance(r, dict))
        next_link = resp.links.get("next")
        if not next_link or len(repos) >= _MAX_REPOS:
            break
        url, params = next_link["url"], None
    return [r["full_name"] for r in repos[:_MAX_REPOS] if isinstance(r.get("full_name"), str)]


def is_unreadable(error: httpx.HTTPStatusError) -> bool:
    """A genuine 4xx (e.g. 403: the token lacks the alerts permission): that (repo, kind) is unknown, so it is
    skipped and never recorded as complete. Rate limits and 5xx are not, and propagate so the job is retried.
    Nor is a 401: the token itself is no longer valid, so every other list would fail the same way and the job
    must fail rather than finish "done" having read nothing."""
    resp = error.response
    return (
        400 <= resp.status_code < 500
        and resp.status_code not in (401, 429)
        and not _is_secondary_rate_limit(resp)
    )


def _no_code_scanning_analysis(resp: httpx.Response) -> bool:
    """A code scanning 404 that GitHub explains as "no analysis found": code scanning never ran on the repo, so it
    really has no alerts. Any other 404 (the repo went private, was removed from the installation or deleted)
    says nothing about the alerts."""
    try:
        body = resp.json()
    except ValueError:
        return False
    return isinstance(body, dict) and "no analysis found" in str(body.get("message", "")).lower()


def fetch_open_alerts(
    client: httpx.Client, base: str, headers: dict, full_name: str, kind: str
) -> list[dict]:
    """Every open alert of one kind for a repo. A code scanning 404 "no analysis found" (code scanning never ran)
    is a real "no alerts"; any other 404 is raised like other failures, so the stored alerts are not closed from it.

    Raises httpx.HTTPStatusError for any other failure (see is_unreadable) and IncompleteListing past the page cap."""
    url = f"{base}/repos/{full_name}/{_ALERT_PATHS[kind]}"
    params: dict | None = {"state": "open", "per_page": _PER_PAGE}
    if kind == "secret_scanning":
        params["hide_secret"] = "true"  # the list otherwise carries the literal secrets
    alerts: list[dict] = []
    for _ in range(_MAX_PAGES):
        resp = _get_with_retry(client, url, headers, params)
        if resp.status_code == 404 and kind == "code_scanning" and _no_code_scanning_analysis(resp):
            return []
        resp.raise_for_status()
        page = resp.json()
        if not isinstance(page, list):
            raise IncompleteListing(f"{full_name} {kind}: expected a list page")
        alerts.extend(a for a in page if isinstance(a, dict))
        next_link = resp.links.get("next")
        if not next_link:
            return alerts
        url, params = next_link["url"], None
    raise IncompleteListing(f"{full_name} {kind}: more than {_MAX_PAGES} pages")


def fetch_secret_alert(client: httpx.Client, base: str, headers: dict, full_name: str, number: int) -> dict:
    """One secret scanning alert, without the literal secret. Raises like fetch_open_alerts."""
    url = f"{base}/repos/{full_name}/{_ALERT_PATHS['secret_scanning']}/{int(number)}"
    resp = _get_with_retry(client, url, headers, {"hide_secret": "true"})
    resp.raise_for_status()
    body = resp.json()
    return body if isinstance(body, dict) else {}


def normalize(kind: str, full_name: str, alert: dict, received_at: datetime) -> dict | None:
    """security_alerts column values for one REST alert, or None if it lacks a number."""
    return event_consumer._normalize_security_alert(
        _EVENT_TYPE[kind], {"repository": {"full_name": full_name}, "alert": alert}, received_at
    )


# An alert created more recently than this is left for the alert sweep to announce: its webhook may simply not
# have been processed yet, and stamping it here would suppress the one notification it deserves.
_RECENT = timedelta(hours=1)


def is_old(created_at: datetime, received_at: datetime) -> bool:
    return created_at <= received_at - _RECENT


# Defaults and config keys mirror the API's dependabot_burndown.sla_days(kind), which the SLA-breach sweep uses
# (`<kind>_sla_<severity>_days`: dependabot_sla_* and code_scanning_sla_*).
_SLA_DEFAULTS = {"critical": 7, "high": 30}


def sla_windows(read_config) -> dict[str, dict[str, int]]:
    """Critical/high SLA windows in days per alert kind from app_config (`read_config(key, default) -> str`);
    a bad stored value falls back to the default, like the API's reader."""
    out: dict[str, dict[str, int]] = {}
    for kind in ("dependabot", "code_scanning"):  # secret scanning alerts have no severity, so no window
        out[kind] = {}
        for severity, default in _SLA_DEFAULTS.items():
            try:
                value = int(read_config(f"{kind}_sla_{severity}_days", str(default)))
            except ValueError:
                value = default
            out[kind][severity] = value if 1 <= value <= 3650 else default  # same bound as the API reader
    return out


def mark_announced(
    cur, *, tenant_id: int, repo: str, kind: str, number: int, sla_days: int | None = None
) -> None:
    """Stamp a backfilled, pre-existing alert as already announced. Without this the alert sweep would message
    every destination about each old critical/high alert at once. Only for alerts old enough (is_old).

    An alert (of either kind) already past its SLA window (`sla_days` for that kind and severity, None = no window)
    is also stamped as SLA-announced, so the SLA sweep does not replay the backlog either; one still inside its
    window is left to breach later."""
    cur.execute(
        "UPDATE security_alerts SET alert_notified_at = NOW(), "
        "sla_notified_at = CASE WHEN created_at <= NOW() - make_interval(days => %s::int) "
        "THEN NOW() ELSE sla_notified_at END "
        "WHERE tenant_id = %s AND repo = %s AND kind = %s AND number = %s AND alert_notified_at IS NULL",
        (sla_days, tenant_id, repo, kind, number),
    )


# Marks a row the sync closed because a listing no longer held it, not because GitHub said it was fixed (it may
# have been dismissed, deleted or moved). A later webhook for the alert replaces ``details``, so the mark goes
# away once the real state is known; the burn-down keeps these closures in its trend but out of fix times.
_CLOSED_BY_SYNC = '{"closed_by_sync": true}'


def close_missing(cur, *, tenant_id: int, repo: str, kind: str, open_numbers: list[int], fetched_before) -> None:
    """Close stored ``open`` alerts that a complete listing no longer contains (a close webhook was missed), so
    the stored rows the matrix trusts do not keep a stale open finding. Only rows Clevis stored before the
    listing began: one ingested since is newer than what was read and must not be closed from it. The row's own
    ``updated_at`` (GitHub's, maintained by the webhook upsert) is guarded: an alert reopened by a webhook while
    the listing was being read has ``updated_at`` after ``fetched_before`` and is left open. The close still stamps
    ``updated_at`` because the burn-down reads it as the close time, but with ``fetched_before`` rather than the
    commit time: the alert was last seen closed then, and a reopen GitHub stamps after it must still win the
    webhook upsert's ``updated_at`` comparison instead of being dropped as older than the close.

    Secret scanning is never closed this way: GitHub's list returns only the default patterns unless generic
    ones are named, so a missing alert may still be open."""
    if kind == "secret_scanning":
        return
    cur.execute(
        "UPDATE security_alerts SET state = 'fixed', updated_at = %s, details = details || %s::jsonb "
        "WHERE tenant_id = %s AND repo = %s AND kind = %s AND state = 'open' "
        "AND NOT (number = ANY(%s)) AND ingested_at < %s AND updated_at < %s",
        (fetched_before, _CLOSED_BY_SYNC, tenant_id, repo, kind, open_numbers, fetched_before, fetched_before),
    )


def close_unlisted_repos(
    cur, *, tenant_id: int, account_login: str, listed_repos: list[str], fetched_before
) -> None:
    """Close stored ``open`` alerts of this account's repos that a complete repo listing no longer contains
    (renamed, deleted, transferred away or removed from the installation, none of which has a webhook here), so
    they are not counted twice or kept alive in the burn-down, digest and SLA items.

    Scoped to the account's own repos (a personal tenant may hold webhook alerts for another installation), and
    like close_missing only to rows stored and last updated before the listing began. The caller must only pass a listing that
    was read in full (not truncated at _MAX_REPOS). The close is stamped with ``fetched_before``, as in close_missing."""
    cur.execute(
        "UPDATE security_alerts SET state = CASE WHEN kind = 'secret_scanning' THEN 'resolved' ELSE 'fixed' END, updated_at = %s, details = details || %s::jsonb "
        "WHERE tenant_id = %s AND kind = ANY(%s) AND state = 'open' "
        "AND lower(split_part(repo, '/', 1)) = lower(%s) AND NOT (repo = ANY(%s)) AND ingested_at < %s "
        "AND updated_at < %s",
        (fetched_before, _CLOSED_BY_SYNC, tenant_id, list(_ALERT_PATHS), account_login, listed_repos, fetched_before, fetched_before),
    )


def stored_open_numbers(conn, *, tenant_id: int, repo: str, kind: str) -> set[int]:
    with conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute(
            "SELECT number FROM security_alerts WHERE tenant_id = %s AND repo = %s AND kind = %s AND state = 'open'",
            (tenant_id, repo, kind),
        )
        numbers = {number for (number,) in cur.fetchall()}
    conn.commit()
    return numbers


def mark_synced(cur, *, tenant_id: int, repo: str, kind: str) -> None:
    """Record that (repo, kind)'s open alerts were read in full just now."""
    cur.execute(
        """
        INSERT INTO security_alert_syncs (tenant_id, repo, kind, synced_at)
        VALUES (%s, %s, %s, NOW())
        ON CONFLICT (tenant_id, repo, kind) DO UPDATE SET synced_at = EXCLUDED.synced_at
        """,
        (tenant_id, repo, kind),
    )


def job_created_at(conn, job_id: int) -> datetime | None:
    """When the job was enqueued; None for an id with no row. Everything this job recorded as synced is newer."""
    with conn.cursor() as cur:
        cur.execute("SELECT created_at FROM jobs WHERE id = %s", (job_id,))
        row = cur.fetchone()
    conn.commit()
    return row[0] if row else None


def synced_since(conn, *, tenant_id: int, since: datetime | None) -> set[tuple[str, str]]:
    """The (repo, kind) pairs recorded complete at or after ``since``: the checkpoints an earlier attempt of the
    same job left, so a retry does not read them again. Empty when ``since`` is unknown."""
    if since is None:
        return set()
    with conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute("SELECT repo, kind FROM security_alert_syncs WHERE tenant_id = %s AND synced_at >= %s", (tenant_id, since))
        rows = cur.fetchall()
    conn.commit()
    return {(repo, kind) for repo, kind in rows}


def now() -> datetime:
    return datetime.now(timezone.utc)


def db_now(conn) -> datetime:
    """The database's current time, read in a transaction that is committed at once so no transaction stays open
    across the GitHub calls that follow."""
    with conn.cursor() as cur:
        cur.execute("SELECT clock_timestamp()")
        value = cur.fetchone()[0]
    conn.commit()
    return value
