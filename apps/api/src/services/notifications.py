"""Outbound chat/webhook alerts (Slack, Teams, generic signed webhook).

Destination URLs are user-supplied and the server calls them, so every send re-validates
that the URL is https and resolves only to public addresses (no loopback, private, link-local
or otherwise reserved ranges) and never follows redirects. Failures are reported as a short
reason that never includes the URL, since a Slack/Teams webhook URL is itself a secret.
"""

from __future__ import annotations

import fnmatch
import hashlib
import hmac
import ipaddress
import json
import logging
import re
import socket
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote, urlsplit, urlunsplit

import anyio
import httpx
from sqlalchemy import text as sql_text
from sqlalchemy.orm import Session

from src.core._crypto import decrypt_job_token
from src.core.config import settings
from src.core.db import NotificationDestination
from src.services import email, github_paths
from src.repositories import audit_repo, notification_repo

logger = logging.getLogger(__name__)

KINDS = ("slack", "teams", "generic", "email")
EVENT_SCORE_DROP = "score_drop"
EVENT_WAIVER_EXPIRED = "waiver_expired"
EVENT_WAIVER_EXPIRING = "waiver_expiring"
EVENT_WAIVER_REQUESTED = "waiver_requested"
EVENT_NEW_CRITICAL_ALERT = "new_critical_alert"
EVENT_STALE_PR_SUMMARY = "stale_pr_summary"
EVENT_AUTOMATION_FAILED = "automation_failed"
EVENT_SLA_BREACH = "sla_breach"
EVENT_REPO_MADE_PUBLIC = "repo_made_public"
EVENT_APP_ACCESS_LOST = "app_access_lost"
EVENT_MEMBERSHIP_CHANGED = "membership_changed"
EVENTS = (
    EVENT_SCORE_DROP,
    EVENT_WAIVER_EXPIRED,
    EVENT_WAIVER_EXPIRING,
    EVENT_WAIVER_REQUESTED,
    EVENT_NEW_CRITICAL_ALERT,
    EVENT_STALE_PR_SUMMARY,
    EVENT_AUTOMATION_FAILED,
    EVENT_SLA_BREACH,
    EVENT_MEMBERSHIP_CHANGED,
    EVENT_REPO_MADE_PUBLIC,
    EVENT_APP_ACCESS_LOST,
)
_TIMEOUT_SECONDS = 5
# httpx's timeout bounds each socket operation, not the whole request: an endpoint that drips its response
# headers a byte every few seconds never trips it. This caps one delivery end to end, and _post cancels the
# request at that point, so such an endpoint can't hold up the sweep (and every other tenant's alerts)
# nor leave a request running behind a "timed out" answer.
_DELIVERY_DEADLINE_SECONDS = 15
# Destinations are messaged in parallel so one slow endpoint can't stall a scan request for
# (destinations x timeout).
_MAX_PARALLEL_SENDS = 5
# A destination is alerted at most once per window, so concurrent scans or a flapping score can't spam it.
ALERT_COOLDOWN = timedelta(hours=1)


class UnsafeDestinationURL(ValueError):
    pass


class DeliveryTimeout(Exception):
    pass


# NAT64 addresses carry an IPv4 destination in the IPv6 address, but Python's ipaddress treats the
# well-known 64:ff9b::/96 prefix as global even when that IPv4 address is private (for example
# 64:ff9b::7f00:1 embeds 127.0.0.1). The local-use 64:ff9b:1::/48 prefix is never globally routable.
_NAT64_WELL_KNOWN_PREFIX = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL_USE_PREFIX = ipaddress.ip_network("64:ff9b:1::/48")


def _is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True only for globally routable unicast addresses, unwrapping NAT64 prefixes."""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip in _NAT64_LOCAL_USE_PREFIX:
            return False
        if ip in _NAT64_WELL_KNOWN_PREFIX:
            # RFC 6052 puts the IPv4 destination in the low 32 bits of the well-known prefix.
            return _is_public_ip(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
    return ip.is_global and not ip.is_multicast


def _resolve_public_ip(url: str) -> str:
    """Return a public IP the https `url` resolves to, or raise UnsafeDestinationURL.

    Every resolved address must be public. Malformed input (bad port, over-long IDN label, broken
    IPv6 literal) is an UnsafeDestinationURL too, so callers can answer 422 instead of 500."""
    try:
        parts = urlsplit(url)
        port = parts.port or 443
    except ValueError as exc:
        raise UnsafeDestinationURL("destination URL is not valid") from exc
    if parts.scheme != "https" or not parts.hostname:
        raise UnsafeDestinationURL("destination URL must be an https URL")
    if parts.username or parts.password:
        raise UnsafeDestinationURL("destination URL must not contain credentials")
    try:
        # What _post sends in the Host header and SNI: a host that cannot be IDNA-encoded (a label over 63
        # characters, an empty label) is refused here, with a reason, instead of failing every delivery later.
        parts.hostname.encode("idna")
    except UnicodeError as exc:
        raise UnsafeDestinationURL("destination host name is not valid") from exc
    try:
        infos = socket.getaddrinfo(parts.hostname, port, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError) as exc:
        raise UnsafeDestinationURL("destination host could not be resolved") from exc
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not _is_public_ip(ip):
            raise UnsafeDestinationURL("destination host must resolve to a public address")
    # Pin to one address, so prefer IPv4: a host without IPv6 routing can't fall back to another record.
    return next((i[4][0] for i in infos if i[0] == socket.AF_INET), infos[0][4][0])


# Resolver threads in flight process-wide. A slot is held until getaddrinfo really returns (not just until the
# caller stops waiting), so a resolver that hangs can only ever pin this many threads, however many deliveries run.
_MAX_RESOLVER_THREADS = 16
_resolver_slots = threading.BoundedSemaphore(_MAX_RESOLVER_THREADS)


def _resolve_within(url: str, seconds: float) -> str:
    """_resolve_public_ip, raising DeliveryTimeout when it has not answered within `seconds`.

    getaddrinfo has no timeout of its own, so it runs on a daemon thread the caller stops waiting for at the
    deadline. The thread keeps its _resolver_slots slot until the lookup ends; when every slot is taken by stuck
    lookups, waiting for one counts against the same deadline."""
    deadline = time.monotonic() + max(seconds, 0.0)
    slots = _resolver_slots  # release the object acquired, even if the global is swapped meanwhile
    if not slots.acquire(timeout=max(seconds, 0.0)):
        raise DeliveryTimeout
    outcome: list = []

    def resolve() -> None:
        try:
            outcome.append(("ok", _resolve_public_ip(url)))
        except BaseException as exc:  # handed back to the caller below
            outcome.append(("error", exc))
        finally:
            slots.release()

    try:
        worker = threading.Thread(target=resolve, name="notify-dns", daemon=True)
        worker.start()
    except BaseException:
        slots.release()
        raise
    worker.join(max(deadline - time.monotonic(), 0.0))
    if not outcome:
        raise DeliveryTimeout
    kind, value = outcome[0]
    if kind == "error":
        raise value
    return value


def validate_destination_url(url: str) -> None:
    """Raise UnsafeDestinationURL unless `url` is an https URL resolving only to public IPs."""
    _resolve_public_ip(url)


def _retry_delay(value: str | None) -> float:
    """Retry-After allows either delta seconds or an HTTP date."""
    if value:
        value = value.strip()
        if value.isascii() and value.isdecimal():
            return float(value)
        try:
            until = parsedate_to_datetime(value)
            if until.tzinfo is None:  # HTTP dates without an explicit zone use GMT.
                until = until.replace(tzinfo=timezone.utc)
            return max(0.0, (until - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            pass
    return 0.25


async def _wait_for_retry(delay: float) -> bool:
    """Reserve one HTTP timeout for the next attempt, even if the scheduler wakes us late."""
    deadline = anyio.current_effective_deadline()
    if delay + _TIMEOUT_SECONDS >= deadline - anyio.current_time():
        return False
    await anyio.sleep(delay)
    return _TIMEOUT_SECONDS < deadline - anyio.current_time()


async def _post_async(url: str, ip: str, body: bytes, headers: dict) -> tuple[int, bool]:
    """POST to the validated `ip` instead of re-resolving the hostname, closing the DNS-rebinding
    window between validation and connect. TLS still verifies the certificate against the hostname
    (SNI), and the Host header carries it. Returns (status code, is_success)."""
    parts = urlsplit(url)
    host = f"[{ip}]" if ":" in ip else ip
    netloc = f"{host}:{parts.port}" if parts.port else host
    pinned = urlunsplit(("https", netloc, parts.path, parts.query, ""))
    # httpx encodes header values as ASCII, and SNI must be ASCII too, so an IDN host (https://bücher.de/x) is
    # sent in its punycode form (#1323). A host already ASCII, including an IP literal, is unchanged.
    hostname = parts.hostname.encode("idna").decode("ascii")
    host_header = f"[{hostname}]" if ":" in hostname else hostname
    if parts.port:
        host_header = f"{host_header}:{parts.port}"
    # stream(): only the status is needed, so a hostile endpoint can't make us buffer a huge body.
    async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS, follow_redirects=False) as client:
        # Keep the same validated address and signed bytes. Close the response
        # before sleeping and account for both attempts as one delivery.
        first_status = None
        retried = False
        while True:
            try:
                async with client.stream(
                    "POST",
                    pinned,
                    content=body,
                    headers={**headers, "Host": host_header},
                    extensions={"sni_hostname": hostname},
                ) as resp:
                    status = resp.status_code
                    # A gateway failure or a server error can follow successful processing.
                    # Only retry an explicit rate limit or service-unavailable response.
                    if retried or status not in (429, 503):
                        return status, resp.is_success
                    delay = _retry_delay(resp.headers.get("Retry-After"))
            except httpx.HTTPError as exc:
                if first_status is not None:
                    return first_status, False
                # A read or write timeout can mean the POST already reached the receiver.
                if retried or not isinstance(exc, (httpx.ConnectTimeout, httpx.PoolTimeout)):
                    raise
                if not await _wait_for_retry(_retry_delay(None)):
                    raise
            else:
                if not await _wait_for_retry(delay):
                    return status, False
                first_status = status
            retried = True


def _post(url: str, ip: str, body: bytes, headers: dict, deadline: float | None = None) -> tuple[int, bool]:
    """Deliver a POST with at most one retry within _DELIVERY_DEADLINE_SECONDS in total, raising DeliveryTimeout past it.

    httpx's timeout bounds each socket operation, so an endpoint dripping its response a byte at a time never
    trips it. The request therefore runs as a cancellable task under a hard deadline: on expiry the task is
    cancelled, which closes its connection and client, so nothing is left running behind a "timed out" answer.
    Callers are plain threads (the sweeps, the notify_* thread pools, a sync route), never an event loop."""

    async def run() -> tuple[int, bool]:
        with anyio.fail_after(_DELIVERY_DEADLINE_SECONDS if deadline is None else deadline):
            return await _post_async(url, ip, body, headers)

    try:
        return anyio.run(run)
    except TimeoutError:
        raise DeliveryTimeout from None


def build_payload(kind: str, event: str, text: str, data: dict) -> dict:
    if kind == "slack":
        return {"text": text}
    if kind == "teams":
        # Adaptive-card envelope accepted by Teams "Workflows" webhook triggers.
        return {
            "type": "message",
            "attachments": [
                {
                    "contentType": "application/vnd.microsoft.card.adaptive",
                    "content": {
                        "type": "AdaptiveCard",
                        "version": "1.4",
                        "body": [{"type": "TextBlock", "text": text, "wrap": True}],
                    },
                }
            ],
        }
    return {"event": event, "text": text, "data": data, "sent_at": datetime.now(timezone.utc).isoformat()}


def sign(secret: str, body: bytes, timestamp: str) -> str:
    """HMAC-SHA256 over ``"<timestamp>.<body>"``; the timestamp travels in ``X-Clevis-Timestamp`` so a
    receiver can reject stale deliveries (replay) as well as forged ones."""
    return "sha256=" + hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()


_EMAIL_SUBJECTS = {
    "score_drop": "Clevis: security score dropped for {org}",
    "waiver_expired": "Clevis: check waivers expired for {org}",
    "waiver_expiring": "Clevis: check waivers about to expire for {org}",
    "waiver_requested": "Clevis: a check waiver was requested for {org}",
    "new_critical_alert": "Clevis: new critical alert for {org}",
    "stale_pr_summary": "Clevis: stale PR summary for {org}",
    "automation_failed": "Clevis: automation failed for {org}",
    "sla_breach": "Clevis: Dependabot SLA breached for {org}",
    "repo_made_public": "Clevis: repository made public in {org}",
    "app_access_lost": "Clevis: GitHub App access lost for {org}",
    "membership_changed": "Clevis: membership changes in {org}",
    "test": "Clevis: test message for {org}",
}


def verified_member_emails(db: Session, tenant_id: int) -> set[str]:
    """Lower-cased emails of the org's members whose address is verified and whose account is not disabled: the
    only people an email destination may message, so the instance's SMTP can't be pointed at arbitrary addresses."""
    rows = db.execute(
        sql_text(
            "SELECT u.email FROM memberships m JOIN users u ON u.id = m.user_id "
            "WHERE m.tenant_id = :t AND u.email IS NOT NULL AND u.email_verified = true AND u.disabled_at IS NULL"
        ),
        {"t": tenant_id},
    ).fetchall()
    return {r[0].lower() for r in rows}


def allowed_emails_for(db: Session, tenant_id: int, destinations: list[NotificationDestination]) -> set[str] | None:
    """The verified-member addresses to pass to send(), or None when no destination is an email one
    (so the member query is only paid for when it is needed)."""
    if any(d.kind == "email" for d in destinations):
        return verified_member_emails(db, tenant_id)
    return None


def _send_email(
    dest: NotificationDestination, event: str, text: str, data: dict, allowed: set[str] | None
) -> tuple[bool, str]:
    if not email.is_configured():
        return False, "SMTP is not configured"
    try:
        stored = json.loads(decrypt_job_token(dest.encrypted_url, settings.job_secret_key.get_secret_value()))
    except Exception:  # decrypt/parse failure: don't let one bad destination break the caller
        logger.exception("notification destination %s could not be decoded", dest.id)
        return False, "internal error"
    # Recipients are re-checked against the org's current verified members on every send, so someone who
    # has since left (or lost verification) stops receiving alerts without anyone editing the destination.
    recipients = [r for r in stored if allowed is None or r.lower() in allowed]
    if not recipients:
        return False, "no eligible recipients"
    subject = _EMAIL_SUBJECTS.get(event, "Clevis alert").format(org=data.get("org", "your organization"))
    sent = 0
    for address in recipients:
        try:
            email.send_email(address, subject, text)
            sent += 1
        except Exception:
            logger.exception("notification email to a recipient of destination %s failed", dest.id)
    # Delivered to anyone counts as sent: a False here releases the alert claim and the next scan would
    # message everyone again, repeating it to the recipients who already got it. The detail still says
    # how many of them did (and the failures are logged).
    return sent > 0, f"{sent}/{len(recipients)} sent"


def send(
    dest: NotificationDestination,
    event: str,
    text: str,
    data: dict | None = None,
    *,
    email_allowed: set[str] | None = None,
) -> tuple[bool, str]:
    """Deliver one message. Returns (ok, short reason); never raises and never echoes the URL.

    `email_allowed` (email destinations): the org's current verified-member addresses, from
    verified_member_emails; recipients outside it are skipped."""
    if dest.kind == "email":
        return _send_email(dest, event, text, data or {}, email_allowed)
    key = settings.job_secret_key.get_secret_value()
    try:
        url = decrypt_job_token(dest.encrypted_url, key)
        # One deadline covers the DNS lookup and the POST together, so a slow resolver can't stretch a delivery.
        started = time.monotonic()
        ip = _resolve_within(url, _DELIVERY_DEADLINE_SECONDS)
        body = json.dumps(build_payload(dest.kind, event, text, data or {})).encode()
        headers = {"Content-Type": "application/json", "X-Clevis-Event": event}
        if dest.kind == "generic" and dest.encrypted_secret:
            timestamp = str(int(time.time()))
            headers["X-Clevis-Timestamp"] = timestamp
            headers["X-Clevis-Signature"] = sign(decrypt_job_token(dest.encrypted_secret, key), body, timestamp)
        remaining = _DELIVERY_DEADLINE_SECONDS - (time.monotonic() - started)
        if remaining <= 0:
            raise DeliveryTimeout
        status_code, success = _post(url, ip, body, headers, deadline=remaining)
    except UnsafeDestinationURL as exc:
        return False, str(exc)
    except DeliveryTimeout:
        return False, "timed out"
    except httpx.HTTPError:
        return False, "request failed"
    except Exception:  # decrypt failures etc.: don't let one bad destination break the caller
        logger.exception("notification destination %s could not be sent", dest.id)
        return False, "internal error"
    return success, f"HTTP {status_code}"


_MAX_STORED_MESSAGE_CHARS = 4000


def sent_payload(dest: NotificationDestination, event: str, ok: bool, detail: str, text: str, data: dict | None) -> dict:
    """The ``notification.sent`` audit payload. It carries the exact message so a failed delivery can be resent
    verbatim (``POST .../deliveries/{id}/resend``). Everything in it already went to the destination; a message
    too large to keep is stored without its data, and the resend then reports it cannot replay."""
    message: dict = {"text": text, "data": data or {}}
    if len(json.dumps(message, default=str)) > _MAX_STORED_MESSAGE_CHARS:
        message = {"text": text[:_MAX_STORED_MESSAGE_CHARS], "truncated": True}
    return {"destination_id": dest.id, "kind": dest.kind, "event": event, "ok": ok, "detail": detail, "message": message}


# After this many failed sends in a row a destination is paused (see notification_repo.pause_if_failing): a dead
# webhook would otherwise be retried, and audited, on every alert forever.
PAUSE_AFTER_FAILURES = 10


def _record_delivery(
    db: Session, dest: NotificationDestination, ok: bool, detail: str, tenant_id: int, org_login: str, actor: str
) -> None:
    """Record one send attempt; the failure that reaches PAUSE_AFTER_FAILURES pauses the destination and audits it."""
    notification_repo.record_delivery(db, dest.id, ok, detail)
    if ok:
        return
    # The pause and its audit row commit together: an audit failure undoes the pause, so the next failing send
    # reaches the threshold again and retries both.
    failures = notification_repo.pause_if_failing(db, dest.id, PAUSE_AFTER_FAILURES, commit=False)
    if failures is None:
        db.rollback()
        return
    try:
        audit_repo.write(
            db,
            actor=actor,
            action="notification.destination_paused",
            target=org_login,
            payload={"destination_id": dest.id, "kind": dest.kind, "consecutive_failures": failures, "error": detail[:300]},
            tenant_id=tenant_id,
            commit=False,
        )
        db.commit()
    except Exception:
        db.rollback()
        raise


def notify_score_drop(
    db: Session, tenant_id: int, org_login: str, previous: int | None, current: int | None, *, actor: str = "system"
) -> None:
    """Message every enabled destination subscribed to score drops whose threshold is met.

    Best-effort by contract: a delivery problem is audit-logged and swallowed, never raised into
    the scan request that triggered it."""
    if previous is None or current is None:
        return  # a scan with no scored checks has no score to compare
    drop = previous - current
    if drop <= 0:
        return
    text = f"Clevis: security score for {org_login} dropped {drop} points ({previous} -> {current})."
    data = {"org": org_login, "previous": previous, "current": current}
    targets = [
        d
        for d in notification_repo.list_for_tenant(db, tenant_id)
        if d.enabled and EVENT_SCORE_DROP in d.events and drop >= d.min_score_drop
    ]
    # Claim each destination atomically before sending: this is what makes concurrent scans alert once.
    targets = [d for d in targets if notification_repo.claim_for_alert(db, d.id, ALERT_COOLDOWN)]
    if not targets:
        return
    # The claim commits, which expires the rows; reload here so the sender threads don't lazy-load
    # through the shared Session.
    for d in targets:
        db.refresh(d)
    allowed = allowed_emails_for(db, tenant_id, targets)
    with ThreadPoolExecutor(max_workers=_MAX_PARALLEL_SENDS) as pool:
        results = list(pool.map(lambda d: send(d, EVENT_SCORE_DROP, text, data, email_allowed=allowed), targets))
    for dest, (ok, detail) in zip(targets, results):
        if not ok:
            notification_repo.release_alert_claim(db, dest.id)
        _record_delivery(db, dest, ok, detail, tenant_id, org_login, actor)
        audit_repo.write(
            db,
            actor=actor,
            action="notification.sent",
            target=org_login,
            payload=sent_payload(dest, EVENT_SCORE_DROP, ok, detail, text, data),
            tenant_id=tenant_id,
        )


def _chat_safe(value: object, limit: int = 80) -> str:
    """Make a GitHub-derived name safe to embed in the chat ``text`` of Slack/Teams messages.

    Workflow names (and similar) are written by anyone with repo write access, so they could carry Slack
    control sequences (``<!channel>``, ``<https://evil|label>``) or Teams markdown links. Escape ``& < >``
    as Slack requires, drop the markdown characters that build links/emphasis, flatten whitespace and cap
    the length. The raw value still travels, untouched, in the structured ``data`` of generic webhooks."""
    cleaned = str(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    cleaned = re.sub(r"[\[\]*`]", "", cleaned)
    return _plain_safe(cleaned, limit)


def _plain_safe(value: object, limit: int = 80) -> str:
    """The plain-text counterpart of _chat_safe, for email bodies and the ``text`` of generic webhooks:
    whitespace flattened and length capped, but nothing escaped (those readers don't parse chat markup)."""
    cleaned = " ".join(str(value).split())
    return cleaned[: limit - 1] + "…" if len(cleaned) > limit else cleaned


_CHAT_KINDS = ("slack", "teams")


_SEVERITY_RANK = {"low": 0, "medium": 1, "high": 2, "critical": 3}


def passes_filter(dest: NotificationDestination, item: dict) -> bool:
    """Whether an alert item ``{"repo", "severity"?}`` clears the destination's severity floor and repo glob. An item
    with no (or an unrecognised) severity, such as a secret-scanning alert, is never held back by the floor."""
    floor = _SEVERITY_RANK.get(dest.min_severity or "")
    rank = _SEVERITY_RANK.get(str(item.get("severity") or "").lower())
    if floor is not None and rank is not None and rank < floor:
        return False
    if dest.repo_glob:
        repo = str(item.get("repo") or "").lower()
        short = repo.rsplit("/", 1)[-1]  # alerts carry "owner/name"; a pattern without "/" matches the bare name
        includes, excludes = [], []
        for raw in dest.repo_glob.split(","):
            pattern = raw.strip().lower()
            # A bare "!" must not turn a non-matching filter into a subscription to everything.
            if pattern.startswith("!") and len(pattern) > 1:
                excludes.append(pattern[1:].strip())
            elif pattern:
                includes.append(pattern)

        def matches(pattern: str) -> bool:
            return fnmatch.fnmatchcase(repo if "/" in pattern else short, pattern)

        if any(matches(pattern) for pattern in excludes):
            return False
        # Exclusions alone start from all repos. A comma-only filter still matches nothing.
        return any(matches(pattern) for pattern in includes) if includes else bool(excludes)
    return True


def _notify_event(
    db: Session,
    tenant_id: int,
    org_login: str,
    event: str,
    text: str,
    data: dict,
    *,
    actor: str,
    plain_text: str | None = None,
    repo: str | None = None,
    items: list[dict] | None = None,
    rebuild: Callable[[list[dict]], tuple[str, str, dict]] | None = None,
) -> None:
    """Message every enabled destination subscribed to ``event`` and audit each delivery. Best-effort,
    like notify_score_drop: a delivery problem is audit-logged and swallowed, never raised to the caller.
    No cooldown claim: callers only announce each occurrence once.

    ``text`` goes to Slack/Teams; ``plain_text`` (when given) to email and generic webhooks instead, so a
    message built with _chat_safe names doesn't reach them with chat escaping such as ``&amp;``."""
    targets = [d for d in notification_repo.list_for_tenant(db, tenant_id) if d.enabled and event in d.events]
    if repo is not None:
        targets = [d for d in targets if passes_filter(d, {"repo": repo})]
    # `items` (with `rebuild`) lets a destination's severity floor and repo glob drop alerts from its own copy of
    # the message: (chat text, plain text, data) is rebuilt for the ones that remain, and a destination left with
    # none is not messaged at all.
    messages: dict[int, tuple[str, str | None, dict]] = {}
    for d in list(targets):
        if items is None or rebuild is None:
            messages[d.id] = (text, plain_text, data)
            continue
        kept = [i for i in items if passes_filter(d, i)]
        if not kept:
            targets.remove(d)
        elif len(kept) == len(items):
            messages[d.id] = (text, plain_text, data)
        else:
            messages[d.id] = rebuild(kept)
    if not targets:
        return
    allowed = allowed_emails_for(db, tenant_id, targets)

    def text_for(d: NotificationDestination) -> str:
        chat, plain, _ = messages[d.id]
        return chat if plain is None or d.kind in _CHAT_KINDS else plain

    with ThreadPoolExecutor(max_workers=_MAX_PARALLEL_SENDS) as pool:
        results = list(pool.map(lambda d: send(d, event, text_for(d), messages[d.id][2], email_allowed=allowed), targets))
    for dest, (ok, detail) in zip(targets, results):
        _record_delivery(db, dest, ok, detail, tenant_id, org_login, actor)
        audit_repo.write(
            db,
            actor=actor,
            action="notification.sent",
            target=org_login,
            payload=sent_payload(dest, event, ok, detail, text_for(dest), messages[dest.id][2]),
            tenant_id=tenant_id,
        )


def notifications_url(org_login: str, *, kind: str | None = None, unread: bool = False) -> str:
    """Link to the UI's Notifications page for ``org_login`` (``?org=`` switches the scope, see ScopeDeepLink),
    optionally filtered to one feed ``kind`` and/or unread items; "" when the UI's address is not configured."""
    if not settings.cors_origins:
        return ""
    params = [("org", org_login)] + ([("kind", kind)] if kind else []) + ([("unread", "1")] if unread else [])
    return f"{settings.cors_origins[0]}/notifications?" + "&".join(f"{k}={quote(v, safe='')}" for k, v in params)


def notify_waiver_expired(
    db: Session, tenant_id: int, org_login: str, expired: list[dict], *, actor: str = "system"
) -> None:
    """``expired`` is a list of ``{"check_id", "repos", "owner", "reason"}`` dicts. Expiries are rare and
    each is reported once."""
    if not expired:
        return
    names = ", ".join(sorted({e["check_id"] for e in expired}))
    text = (
        f"Clevis: {len(expired)} check waiver{'s' if len(expired) != 1 else ''} for {org_login} expired "
        f"({names}). The check{'s' if len(expired) != 1 else ''} count toward the score again on the next scan."
    )
    _notify_event(db, tenant_id, org_login, EVENT_WAIVER_EXPIRED, text, {"org": org_login, "waivers": expired}, actor=actor)


def notify_waiver_expiring(
    db: Session, tenant_id: int, org_login: str, expiring: list[dict], *, actor: str = "system"
) -> None:
    """``expiring`` is a list of ``{"waiver_id", "check_id", "expires_at", "days_left"}`` dicts for waivers that
    just entered a warning window. Each window is announced once per waiver, so these are rare."""
    if not expiring:
        return
    names = ", ".join(sorted({e["check_id"] for e in expiring}))
    soonest = min(e["days_left"] for e in expiring)
    renew_url = f"{settings.cors_origins[0]}/settings/org/{quote(org_login, safe='')}/settings#waivers" if settings.cors_origins else ""
    # The waivers entered different windows, so only the earliest deadline is stated for a group.
    many = len(expiring) != 1
    deadline = f"within {soonest} day{'s' if soonest != 1 else ''}"
    shared = any(e.get("score_drop_shared") for e in expiring)
    if shared:
        # Attribute each shared loss once in the webhook as well as the text.
        # Keep the marker only on the contributing row to bound replay size.
        expiring = [e.copy() for e in expiring]
        seen = set()
        for entry in expiring:
            if not entry.get("score_drop_shared"):
                continue
            key = entry["expires_at"]
            if key in seen:
                entry["score_drop"] = 0
                del entry["score_drop_shared"]
            seen.add(key)
    drop = sum(e.get("score_drop") or 0 for e in expiring)
    if shared:
        cost = f" Shared expiries count once toward an estimated {drop} point{'s' if drop != 1 else ''}."
    else:
        cost = f" Together they add about {drop} point{'s' if drop != 1 else ''} to the score." if drop and many else (
            f" It adds {drop} point{'s' if drop != 1 else ''} to the score." if drop else ""
        )
    text = (
        f"Clevis: {len(expiring)} check waiver{'s' if many else ''} for {org_login} "
        f"{'expire soon, the earliest ' + deadline if many else 'expires ' + deadline} ({names}). "
        f"After a waiver lapses its check counts toward the score again.{cost}"
        + (f" Renew {'them' if many else 'it'}: {renew_url}" if renew_url else "")
    )
    _notify_event(
        db, tenant_id, org_login, EVENT_WAIVER_EXPIRING, text,
        {"org": org_login, "waivers": expiring, "renew_url": renew_url or None}, actor=actor,
    )


def _review_links(org_login: str, alerts: list[dict]) -> str:
    """The "Review: ..." tail of the alert message, pointing only at pages that list the alerts it names: the feed
    holds critical Dependabot and code scanning alerts, the burn-down adds the high ones, and secret scanning
    alerts are listed on GitHub only."""
    parts: list[str] = []
    others = [a for a in alerts if a["kind"] != "secret_scanning"]
    if others and all(a["severity"] == "critical" for a in others):
        parts.append(notifications_url(org_login, kind="critical_alert", unread=True))
    elif others and settings.cors_origins:
        parts.append(f"{settings.cors_origins[0]}/security/burndown?org={quote(org_login, safe='')}&kind=all")
    secret_repos = {a["repo"] for a in alerts if a["kind"] == "secret_scanning"}
    if secret_repos:
        path = (
            f"{quote(next(iter(secret_repos)))}/security/secret-scanning"
            if len(secret_repos) == 1
            else f"orgs/{quote(org_login, safe='')}/security/alerts/secret-scanning"
        )
        parts.append(f"{github_paths.web_base(settings.github_api_base)}/{path}")
    parts = [p for p in parts if p]
    return f" Review: {' and '.join(parts)}" if parts else ""


def notify_waiver_requested(db: Session, tenant_id: int, org_login: str, request: dict, *, title: str, actor: str) -> None:
    """A member asked for a waiver. ``request`` is its audit payload (id, check, repos, reason, requester, expiry)."""
    url = (
        f"{settings.cors_origins[0]}/settings/org/{quote(org_login, safe='')}/settings?waiver_request={request['request_id']}"
        if settings.cors_origins
        else ""
    )

    def render(safe) -> str:
        scope = ", ".join(safe(r) for r in request["repos"][:5]) if request["repos"] else "the whole organization"
        if request["repos"] and len(request["repos"]) > 5:
            scope += f" and {len(request['repos']) - 5} more"
        # The reason is free text from a member: it goes after Clevis's own link, quoted, with URL schemes broken
        # so chat and mail clients do not turn a planted address into a second "Decide" link.
        reason = safe(request["reason"], 300).replace("://", ": //")
        return (
            f"Clevis: {safe(request['requested_by'])} asked to waive {safe(title)} for {scope} in {safe(org_login)} "
            f"until {request['requested_expires_at'][:10]}."
            + (f" Decide: {url}" if url else "")
            + f' Reason given by the requester: "{reason}"'
        )

    _notify_event(
        db, tenant_id, org_login, EVENT_WAIVER_REQUESTED, render(_chat_safe), {"org": org_login, "request": request},
        actor=actor, plain_text=render(_plain_safe),
    )


def notify_new_critical_alerts(
    db: Session, tenant_id: int, org_login: str, alerts: list[dict], *, actor: str = "system"
) -> None:
    """``alerts`` is a list of ``{"repo", "kind", "number", "severity"}`` dicts for newly ingested
    critical/high alerts (secret-scanning alerts carry no severity and always count)."""
    if not alerts:
        return
    def render(alerts: list[dict], safe) -> str:
        shown = "; ".join(f"{safe(a['repo'])} ({safe(a['kind'].replace('_', ' '))} #{int(a['number'])})" for a in alerts[:5])
        more = f" and {len(alerts) - 5} more" if len(alerts) > 5 else ""
        return (
            f"Clevis: {len(alerts)} new critical/high security alert{'s' if len(alerts) != 1 else ''} in {org_login}: {shown}{more}."
            + _review_links(org_login, alerts)
        )

    def build(alerts: list[dict]) -> tuple[str, str, dict]:
        return render(alerts, _chat_safe), render(alerts, _plain_safe), {"org": org_login, "alerts": alerts}

    chat, plain, data = build(alerts)
    _notify_event(
        db, tenant_id, org_login, EVENT_NEW_CRITICAL_ALERT, chat, data, actor=actor, plain_text=plain, items=alerts, rebuild=build
    )


def notify_app_access_lost(db: Session, tenant_id: int, org_login: str, what: str, sender: str) -> None:
    """``what`` is "suspended" or "uninstalled"."""
    after = "until it is unsuspended on GitHub" if what == "suspended" else "until it is installed and connected again"

    def render(safe) -> str:
        return (
            f"Clevis: the GitHub App for {safe(org_login)} was {what} by {safe(sender)}. "
            f"Scans, automations and backfills that need it stop {after}."
        )

    _notify_event(
        db, tenant_id, org_login, EVENT_APP_ACCESS_LOST, render(_chat_safe),
        {"org": org_login, "what": what, "actor": sender}, actor="system:app_access", plain_text=render(_plain_safe),
    )


def notify_repo_made_public(db: Session, tenant_id: int, org_login: str, repo: str, sender: str) -> None:
    _notify_event(
        db, tenant_id, org_login, EVENT_REPO_MADE_PUBLIC,
        f"Clevis: {_chat_safe(sender)} made {_chat_safe(repo, 160)} public.",
        {"org": org_login, "repo": repo, "actor": sender},
        actor="system:repository_alerts", repo=repo,
        plain_text=f"Clevis: {_plain_safe(sender)} made {_plain_safe(repo, 160)} public.",
    )


def notify_membership_changes(
    db: Session, tenant_id: int, org_login: str, changes: list[dict], *, actor: str = "system"
) -> None:
    """``changes`` is a list of ``{"subject", "by", "detail", "action", ...}`` dicts, one per removed, demoted,
    GitHub-revoked or refused-last-admin membership change since the last sweep tick, or one accepted invitation."""
    if not changes:
        return

    def context(c: dict, safe) -> str:
        # The role move and where the membership came from, so "had their role changed" is not all a reader gets.
        bits = []
        if c.get("previous_role") and c.get("role") and c["previous_role"] != c["role"]:
            bits.append(f"role {safe(str(c['previous_role']))} to {safe(str(c['role']))}")
        elif c.get("previous_role"):
            bits.append(f"was {safe(str(c['previous_role']))}")
        if c.get("source"):
            bits.append(f"{safe(str(c['source']))} membership")
        return f" [{', '.join(bits)}]" if bits else ""

    def render(safe) -> str:
        def line(c: dict) -> str:
            if c.get("action") == "invitation.accept":  # the member is the actor, and the role is the news
                return f"{safe(c['subject'])} {c['detail']} and joined as {safe(str(c.get('role', 'member')))}"
            return f"{safe(c['subject'])} {c['detail']} (by {safe(c['by'])}){context(c, safe)}"

        shown = "; ".join(line(c) for c in changes[:5])
        more = f" and {len(changes) - 5} more" if len(changes) > 5 else ""
        return f"Clevis: {len(changes)} membership change{'s' if len(changes) != 1 else ''} in {org_login}: {shown}{more}."

    _notify_event(
        db, tenant_id, org_login, EVENT_MEMBERSHIP_CHANGED, render(_chat_safe),
        {"org": org_login, "changes": changes}, actor=actor, plain_text=render(_plain_safe),
    )


def notify_sla_breaches(
    db: Session, tenant_id: int, org_login: str, breaches: list[dict], *, actor: str = "system"
) -> None:
    """``breaches`` is a list of ``{"repo", "number", "severity", "sla_days"}`` dicts (plus ``"kind"``:
    ``dependabot`` when absent, or ``code_scanning``) for open alerts that have just passed their SLA window."""
    if not breaches:
        return
    def render(breaches: list[dict], safe) -> str:
        kinds = {b.get("kind", "dependabot") for b in breaches}
        noun = "Dependabot" if kinds == {"dependabot"} else "code scanning" if kinds == {"code_scanning"} else "security"
        shown = "; ".join(
            f"{safe(b['repo'])} #{int(b['number'])} ({safe(str(b['severity']))}, SLA {b['sla_days']}d)" for b in breaches[:5]
        )
        more = f" and {len(breaches) - 5} more" if len(breaches) > 5 else ""
        link = notifications_url(org_login, kind="sla_breach", unread=True)
        return (
            f"Clevis: {len(breaches)} {noun} alert{'s' if len(breaches) != 1 else ''} in {org_login} "
            f"{'have' if len(breaches) != 1 else 'has'} passed the remediation SLA: {shown}{more}."
            + (f" Review: {link}" if link else "")
        )

    def build(breaches: list[dict]) -> tuple[str, str, dict]:
        return render(breaches, _chat_safe), render(breaches, _plain_safe), {"org": org_login, "breaches": breaches}

    chat, plain, data = build(breaches)
    _notify_event(
        db, tenant_id, org_login, EVENT_SLA_BREACH, chat, data, actor=actor, plain_text=plain, items=breaches, rebuild=build
    )


def notify_stale_prs(
    db: Session, tenant_id: int, org_login: str, repo: str, prs: list[dict], *, actor: str = "system"
) -> None:
    """``prs`` is a list of ``{"number", "title", "action"}`` dicts for the stale pull requests a nudge
    sweep just acted on."""
    if not prs:
        return
    def render(safe) -> str:
        return (
            f"Clevis: {len(prs)} stale pull request{'s' if len(prs) != 1 else ''} in {safe(org_login)}/{safe(repo)} "
            f"{'were' if len(prs) != 1 else 'was'} nudged: " + ", ".join(f"#{int(p['number'])}" for p in prs[:10]) + "."
        )

    _notify_event(
        db, tenant_id, org_login, EVENT_STALE_PR_SUMMARY, render(_chat_safe), {"org": org_login, "repo": repo, "prs": prs},
        actor=actor, plain_text=render(_plain_safe),
    )


def notify_scheduled_automation_failed(
    db: Session, tenant_id: int, org_login: str, label: str, consecutive: int, reason: str | None, *, actor: str
) -> None:
    """An unattended automation run failed (``consecutive`` runs in a row). Same event as a rejected manual workflow
    dispatch, so a destination subscribed to ``automation_failed`` hears about both."""

    def render(safe) -> str:
        # Longer than the default: this is a sentence of ours with the recovery step at its end, not a name.
        why = f": {safe(reason, 300)}" if reason else ""
        return (
            f"Clevis: scheduled {safe(label)} has failed {consecutive} time{'s' if consecutive != 1 else ''} "
            f"in {safe(org_login)}{why}."
        )

    _notify_event(
        db, tenant_id, org_login, EVENT_AUTOMATION_FAILED, render(_chat_safe),
        {"org": org_login, "automation": label, "consecutive_failures": consecutive, "reason": reason},
        actor=actor, plain_text=render(_plain_safe),
    )


def notify_automation_failed(
    db: Session, tenant_id: int, org_login: str, repo: str, failures: list[dict], *, actor: str = "system"
) -> None:
    """``failures`` is a list of ``{"workflow", "message"}`` dicts for workflow dispatches GitHub rejected."""
    if not failures:
        return
    def render(safe) -> str:
        return (
            f"Clevis: {len(failures)} workflow dispatch{'es' if len(failures) != 1 else ''} failed in "
            f"{safe(org_login)}/{safe(repo)}: " + ", ".join(safe(f["workflow"]) for f in failures[:5]) + "."
        )

    _notify_event(
        db, tenant_id, org_login, EVENT_AUTOMATION_FAILED, render(_chat_safe),
        {"org": org_login, "repo": repo, "failures": failures}, actor=actor, plain_text=render(_plain_safe),
    )
