from collections.abc import Generator
from contextlib import contextmanager
from datetime import date, datetime
import logging

from sqlalchemy import (
    event,
    Boolean,
    CheckConstraint,
    Date,
    BigInteger,
    DateTime,
    ForeignKey,
    SmallInteger,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    PrimaryKeyConstraint,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from src.core.config import settings

logger = logging.getLogger(__name__)


class Base(DeclarativeBase):
    pass


class GitHubInstallation(Base):
    __tablename__ = "github_installations"
    __table_args__ = (
        CheckConstraint(
            "(org_id IS NOT NULL AND owner_user_id IS NULL) "
            "OR (org_id IS NULL AND owner_user_id IS NOT NULL)",
            name="ck_github_installations_org_xor_owner",
        ),
        Index(
            "uq_github_installations_org_account",
            "org_id",
            "account_login",
            unique=True,
            postgresql_where="org_id IS NOT NULL",
        ),
        Index(
            "uq_github_installations_user_account",
            "owner_user_id",
            "account_login",
            unique=True,
            postgresql_where="owner_user_id IS NOT NULL",
        ),
        # Webhooks and the permission/uninstall paths look a row up by GitHub's installation id alone.
        # Not unique: existing data may hold duplicates, and a failed unique build would block startup.
        Index("ix_github_installations_installation_id", "installation_id"),
        # Tenant-scoped reads and the RLS policy filter on tenant_id (migration 0098).
        Index("ix_github_installations_tenant_id", "tenant_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_login: Mapped[str] = mapped_column(String, nullable=False)
    account_type: Mapped[str] = mapped_column(String, nullable=False)
    installation_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    auth_mode: Mapped[str] = mapped_column(String, nullable=False)
    token_ref: Mapped[str] = mapped_column(String, nullable=False)
    # Exactly one of org_id / owner_user_id is set: org-connected installs vs. personal installs.
    org_id: Mapped[int | None] = mapped_column(ForeignKey("orgs.id"), nullable=True)
    owner_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # Installation `permissions` as last observed; NULL = never permission-checked
    # (see src.services.app_permissions).
    granted_permissions: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    permissions_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Last time granted_permissions actually differed (permissions_synced_at moves on every sync).
    permissions_changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Migration 0125: when GitHub suspended the installation; NULL = not suspended.
    suspended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AuditLog(Base):
    __tablename__ = "audit_logs"
    __table_args__ = (
        # The org activity log reads "this tenant's newest rows" with a before_id cursor.
        Index("ix_audit_logs_tenant_id_id", "tenant_id", "id"),
        # "This tenant's newest row for action X": the digest sweep's MAX(created_at) for
        # 'digest.sent' on every tick, and the first-run checklist's has-any-action probe.
        Index("ix_audit_logs_tenant_id_action_created_at", "tenant_id", "action", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    actor: Mapped[str] = mapped_column(String, nullable=False)
    action: Mapped[str] = mapped_column(String, nullable=False)
    target: Mapped[str] = mapped_column(String, nullable=False)
    payload: Mapped[str] = mapped_column(Text, nullable=False)
    # Nullable: actor/target are free text, so pre-migration rows can't be attributed to a tenant.
    tenant_id: Mapped[int | None] = mapped_column(ForeignKey("tenants.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (
        Index("ix_jobs_status_job_type", "status", "job_type"),
        # Per-org job views read "this tenant's newest jobs".
        Index("ix_jobs_tenant_id_id", "tenant_id", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_type: Mapped[str] = mapped_column(String, nullable=False)
    payload: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False, default="queued", server_default=text("'queued'"))
    result: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The tenant the job was enqueued for, so an org's admins can see their own jobs. Nullable: jobs
    # that predate the column can only be attributed when their payload names the tenant or owner.
    tenant_id: Mapped[int | None] = mapped_column(ForeignKey("tenants.id"), nullable=True)
    # One shared cap for crash-reclaims and transient-failure requeues, so a job can't retry forever.
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    # Touched by the worker's _JobHeartbeat every ~10s so _reclaim_stale_jobs can tell slow-but-alive
    # from crashed; updated_at only changes at claim and finish.
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class WebhookDelivery(Base):
    """Durable landing spot for verified GitHub webhook payloads before Redis Streams enqueue.

    No RLS: written with no tenant context and read across tenants. Access control is HMAC
    verification at the receiver."""

    __tablename__ = "webhook_deliveries"
    __table_args__ = (
        Index("ix_webhook_deliveries_tenant_id", "tenant_id"),
        Index("ix_webhook_deliveries_status", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # Nullable: resolution can fail (e.g. org uninstalled between delivery and processing).
    tenant_id: Mapped[int | None] = mapped_column(ForeignKey("tenants.id"), nullable=True)
    # X-GitHub-Delivery. Not unique: GitHub redelivers the same id on retry; the event consumer dedupes.
    delivery_id: Mapped[str] = mapped_column(String, nullable=False)
    event_type: Mapped[str] = mapped_column(String, nullable=False)  # X-GitHub-Event
    installation_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # Exact verified raw bytes, so what HMAC was checked against is preserved for re-verification.
    payload: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    # queued | queue_failed (XADD failed, retried by webhook_requeue_sweep) | queue_abandoned
    # (past max retry age, never retried again) | processed (handled by the worker's event consumer) |
    # dropped (the consumer gave up on it: malformed or missing required fields, or too many failed
    # attempts; never re-queued).
    status: Mapped[str] = mapped_column(String, nullable=False, default="queued", server_default=text("'queued'"))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # Set by the consumer when it drops a delivery (migration 0117): a short code (malformed_payload,
    # missing_fields, too_many_failures, delivery_attempts_exceeded) and a short redacted detail. NULL on rows
    # dropped before the columns existed and on every row that was not dropped; a reprocess clears both.
    drop_reason: Mapped[str | None] = mapped_column(String, nullable=True)
    drop_error: Mapped[str | None] = mapped_column(Text, nullable=True)


class RepoEvent(Base):
    """Normalized, deduplicated event store, populated by the worker's Redis Streams consumer.

    Strict tenant_id RLS (no OR-NULL): the consumer skips deliveries with a null tenant_id."""

    __tablename__ = "repo_events"
    __table_args__ = (
        Index("ix_repo_events_tenant_id", "tenant_id"),
        # Activity feed: a tenant's newest events (ORDER BY occurred_at DESC LIMIT n).
        Index("ix_repo_events_tenant_id_occurred_at", "tenant_id", "occurred_at"),
        # Inactive members: each login's newest push (DISTINCT ON (actor) ... ORDER BY actor, occurred_at DESC).
        Index("ix_repo_events_tenant_id_event_type_actor_occurred_at", "tenant_id", "event_type", "actor", "occurred_at"),
        # Per tenant: backfill ids ("backfill:<GitHub event id>") are global, so the same real event can
        # legitimately be stored once for each tenant whose feed contains it.
        UniqueConstraint("tenant_id", "delivery_id", name="uq_repo_events_tenant_delivery"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), nullable=False)
    # Idempotency key: ON CONFLICT DO NOTHING here makes re-normalizing a redelivery safe.
    delivery_id: Mapped[str] = mapped_column(String, nullable=False)
    event_type: Mapped[str] = mapped_column(String, nullable=False)
    actor: Mapped[str] = mapped_column(String, nullable=False)
    actor_avatar: Mapped[str] = mapped_column(String, nullable=False)
    repo: Mapped[str] = mapped_column(String, nullable=False)
    summary: Mapped[str] = mapped_column(String, nullable=False)
    # The event's own timestamp where the payload has one, else the delivery's received_at.
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class RepoEventDailyCount(Base):
    """Per-(tenant, repo, event_type, day) rollup, upserted in the same transaction as each RepoEvent.

    Only counted when the RepoEvent insert actually happened, so redeliveries don't double-count."""

    __tablename__ = "repo_event_daily_counts"
    __table_args__ = (
        PrimaryKeyConstraint("tenant_id", "repo", "event_type", "day", name="pk_repo_event_daily_counts"),
        Index("ix_repo_event_daily_counts_tenant_id_day", "tenant_id", "day"),
    )

    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), nullable=False)
    repo: Mapped[str] = mapped_column(String, nullable=False)
    event_type: Mapped[str] = mapped_column(String, nullable=False)
    day: Mapped[date] = mapped_column(Date, nullable=False)
    count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    # How many of `count` came from bot actors (login ending in "[bot]"); migration 0116. Human activity is
    # count - bot_count. Days older than repo_events' retention before 0116 are not attributed (0).
    bot_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")


class SecurityAlert(Base):
    """Normalized Dependabot/code-scanning/secret-scanning alert state (``kind`` discriminates).

    Upserted, not insert-and-skip: a redelivered alert webhook reflects a real state transition."""

    __tablename__ = "security_alerts"
    __table_args__ = (
        Index("ix_security_alerts_tenant_id", "tenant_id"),
        Index("ix_security_alerts_tenant_id_repo", "tenant_id", "repo"),
        UniqueConstraint("tenant_id", "repo", "kind", "number", name="uq_security_alerts_tenant_repo_kind_number"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), nullable=False)
    repo: Mapped[str] = mapped_column(String, nullable=False)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    number: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(String, nullable=False)
    severity: Mapped[str | None] = mapped_column(String, nullable=True)
    details: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # When Clevis first stored the row (GitHub's created_at can predate it); never changed by the upsert.
    ingested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    # When a new critical/high alert was announced to alert destinations (migration 0071); NULL = not yet.
    alert_notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Set by the SLA-breach sweep before it messages ``sla_breach`` destinations (migration 0082).
    sla_notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class SecurityAlertSync(Base):
    """That a repo's open alerts of one kind were read in full from GitHub (the alert backfill), so the
    security_alerts rows for it can be trusted as complete. No row = only webhook events populate it, and a
    repo with few or zero rows is ambiguous ("no alerts" vs "not yet ingested")."""

    __tablename__ = "security_alert_syncs"

    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), primary_key=True)
    repo: Mapped[str] = mapped_column(String, primary_key=True)
    kind: Mapped[str] = mapped_column(String, primary_key=True)
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class RepoMoveEdge(Base):
    """One `old -> new` ``owner/name`` move of a GitHub repository (by its stable numeric id), lowercased
    (migration 0090). Lets the repository.renamed/transferred handler apply moves that arrive out of order
    and recover a transfer-and-rename's old name."""

    __tablename__ = "repo_move_edges"

    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), primary_key=True)
    github_repo_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    old_name: Mapped[str] = mapped_column(String, primary_key=True)
    new_name: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class CacheSizePoint(Base):
    """An org's total Actions cache bytes on one day (migration 0094), recorded by the cockpit read."""

    __tablename__ = "cache_size_points"

    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    total_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class OrgMember(Base):
    """Current org membership (row deleted on member_removed), populated from `organization` webhooks.

    No webhook covers later role changes, so `role` can drift until the reconciliation poll corrects it."""

    __tablename__ = "org_members"
    __table_args__ = (
        Index("ix_org_members_tenant_id", "tenant_id"),
        UniqueConstraint("tenant_id", "login", name="uq_org_members_tenant_login"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), nullable=False)
    login: Mapped[str] = mapped_column(String, nullable=False)
    avatar_url: Mapped[str] = mapped_column(String, nullable=False)
    role: Mapped[str] = mapped_column(String, nullable=False, server_default="member")
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # NULL = never polled. Only the reconciliation poll sets this (no webhook covers 2FA); a False
    # default would misrepresent an un-polled row as confirmed "2FA off".
    two_factor_enabled: Mapped[bool | None] = mapped_column(Boolean, nullable=True)


class RepoCollaborator(Base):
    """Current direct repo access grants (row deleted on `removed`), populated from `member` webhooks.

    `source` is only 'direct' for now; team-based access ('team') is deferred."""

    __tablename__ = "repo_collaborators"
    __table_args__ = (
        Index("ix_repo_collaborators_tenant_id", "tenant_id"),
        Index("ix_repo_collaborators_tenant_id_repo", "tenant_id", "repo"),
        UniqueConstraint("tenant_id", "repo", "login", name="uq_repo_collaborators_tenant_repo_login"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), nullable=False)
    repo: Mapped[str] = mapped_column(String, nullable=False)
    login: Mapped[str] = mapped_column(String, nullable=False)
    permission: Mapped[str] = mapped_column(String, nullable=False)
    source: Mapped[str] = mapped_column(String, nullable=False, server_default="direct")
    # NULL = not yet known: the `member` event alone can't determine org membership.
    is_outside_collaborator: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ActivitySyncCursor(Base):
    """Per-tenant event-backfill watermark, upserted after each successful backfill run.

    Per-tenant, not per-repo: GitHub's Events API is org/user-scoped. No row until the first sync."""

    __tablename__ = "activity_sync_cursors"

    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), primary_key=True)
    account_login: Mapped[str] = mapped_column(String, nullable=False)
    account_type: Mapped[str] = mapped_column(String, nullable=False)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Why the last run could not read all the history (hit a page/repo cap, skipped a repo); NULL = nothing known missing.
    incomplete_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class BackgroundLoopStatus(Base):
    """Last tick of each API background loop (migration 0120), written by ``run_sweep_loop`` and read by the
    workspace-admin Ingestion health view. Instance-wide, not tenant data: no RLS. ``last_ok_at`` is the last tick
    that did not raise; ``last_error`` is the newest failure (cleared by the next good tick)."""

    __tablename__ = "background_loop_status"

    label: Mapped[str] = mapped_column(String, primary_key=True)
    last_tick_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_ok_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(String, nullable=True)
    interval_seconds: Mapped[int] = mapped_column(Integer, nullable=False)


class OrgMembershipSyncCursor(Base):
    """Per-org-tenant watermark for the membership reconciliation poll; mirrors ActivitySyncCursor.

    org_login is cached here because the sweep has no payload to read it from."""

    __tablename__ = "org_membership_sync_cursors"

    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), primary_key=True)
    org_login: Mapped[str] = mapped_column(String, nullable=False)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class SavedToken(Base):
    __tablename__ = "saved_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    org: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    label: Mapped[str | None] = mapped_column(String, nullable=True)
    encrypted_token: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
    # Best-effort backfill matched on free-text org; nullable since renamed/deleted orgs won't match.
    tenant_id: Mapped[int | None] = mapped_column(ForeignKey("tenants.id"), nullable=True)
    # What the last probe of the token against GitHub found (services/saved_token_health.py). All NULL until the
    # first probe: "ok" (works), "invalid" (GitHub rejected it, or it cannot be decrypted) or "unknown" (the probe
    # could not tell, e.g. a rate limit or network error). expires_at is GitHub's own expiry header, if it sent one.
    health_status: Mapped[str | None] = mapped_column(String, nullable=True)
    health_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # When health_status last *changed* (not when it was last checked): dates the notification-feed item.
    health_changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    health_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    scopes: Mapped[str | None] = mapped_column(Text, nullable=True)


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        # Case-insensitive uniqueness needs a functional index; callers must compare/insert lowercased.
        Index("uq_users_email_lower", text("lower(email)"), unique=True),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(Text, nullable=False)
    name: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Null for users who only sign in with GitHub (no email/password credential).
    password_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_workspace_admin: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    # Bumped by POST /auth/me/revoke-sessions to invalidate all previously issued JWTs.
    token_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    # GitHub identity (set when the user links / signs in via GitHub OAuth).
    github_user_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, unique=True)
    github_login: Mapped[str | None] = mapped_column(Text, nullable=True)
    avatar_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # True for accounts created by GitHub sign-in or first-run setup (email trusted); self-registered
    # accounts start False until they click the verification link.
    email_verified: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    email_verify_token: Mapped[str | None] = mapped_column(Text, nullable=True, unique=True)
    email_verify_token_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Set by a workspace admin (migration 0106): the account cannot sign in or use a session until it is cleared.
    disabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Per-account opt-out of the new-device sign-in email (migration 0121); the other security notices have none.
    notify_new_device: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    # TOTP two-factor (migration 0107). The secret is Fernet-encrypted; totp_enabled_at is NULL until the user
    # confirmed a code; totp_last_step blocks replaying an accepted code; recovery codes are stored as hashes.
    totp_secret_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    totp_enabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    totp_last_step: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    totp_recovery_hashes: Mapped[list | None] = mapped_column(JSONB, nullable=True)

    @property
    def mfa_enabled(self) -> bool:
        return self.totp_enabled_at is not None

    @property
    def has_password(self) -> bool:
        """False for an account created through GitHub sign-in: it has no password to change or confirm with."""
        return bool(self.password_hash)


class Org(Base):
    __tablename__ = "orgs"
    __table_args__ = (
        # Composite FK: tenant_id must name a tenant whose org_id is this org (not a personal tenant,
        # another org's, or one shared across orgs).
        ForeignKeyConstraint(["tenant_id", "id"], ["tenants.id", "tenants.org_id"], name="fk_orgs_tenant_id_reciprocal"),
        # org_repo.get_by_login_ci filters lower(github_login) on every org-scoped request, which the
        # plain unique index on github_login cannot serve. Not unique (see ix_github_installations_*).
        Index("ix_orgs_github_login_lower", text("lower(github_login)")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # Nullable: filled lazily on a member's next auth via the GitHub membership check.
    github_org_id: Mapped[int | None] = mapped_column(Integer, nullable=True, unique=True)
    github_login: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # Opt-in public score badge; off by default.
    badge_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    # Migration 0089: revoke the API tokens a member created when they are removed from the org.
    revoke_tokens_on_creator_leave: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    # Per-org override of the instance-wide `score_hygiene_checks` setting; NULL = follow the instance.
    score_hygiene_checks: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # Migration 0096: repository names or `*`/`?` globs left out of this org's scans, so they affect neither the
    # checks nor the score. NULL = none.
    scoring_excluded_repos: Mapped[list[str] | None] = mapped_column(ARRAY(Text), nullable=True)
    # Migration 0097: the score this org wants to stay at or above (1-100); NULL = no target. Drives the banner,
    # the chart line and the standing `below_target` notification while the latest score is under it.
    target_score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Per-org override of the instance-wide `scheduled_scan_cadence`: True = scan on a schedule, False = never,
    # NULL = follow the instance setting.
    scheduled_scans: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # Per-org leadership digest (migration 0083): `digest_enabled` overrides the instance `digest_cadence`
    # (True = send, False = never, NULL = follow); `digest_recipients` is the admin's chosen list of emails
    # (NULL = every verified org admin).
    digest_enabled: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    digest_recipients: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    # Per-org overrides of the instance `pr_nudge_cadence` / `dependabot_triage_cadence` (migration 0084):
    # True = run on a schedule, False = never, NULL = follow the instance.
    pr_nudge_schedule: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    dependabot_triage_schedule: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # Same override pattern for the scheduled stale-cache clear (migration 0094).
    stale_cache_clear_schedule: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # Stays nullable: a new Org and its Tenant reference each other, and NOT NULL can't be deferred
    # like a FK can. org_repo.get_or_create self-heals missing values.
    tenant_id: Mapped[int | None] = mapped_column(Integer, nullable=True)


class Tenant(Base):
    __tablename__ = "tenants"
    __table_args__ = (
        CheckConstraint(
            "(kind = 'org' AND org_id IS NOT NULL AND personal_user_id IS NULL) "
            "OR (kind = 'personal' AND org_id IS NULL AND personal_user_id IS NOT NULL)",
            name="ck_tenants_kind_xor",
        ),
        Index("uq_tenants_org_id", "org_id", unique=True, postgresql_where="org_id IS NOT NULL"),
        Index(
            "uq_tenants_personal_user_id",
            "personal_user_id",
            unique=True,
            postgresql_where="personal_user_id IS NOT NULL",
        ),
        # Redundant with the PK, but required so orgs.tenant_id can declare a composite FK to
        # (id, org_id).
        UniqueConstraint("id", "org_id", name="uq_tenants_id_org_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(Text, nullable=False)  # "org" | "personal"
    org_id: Mapped[int | None] = mapped_column(ForeignKey("orgs.id"), nullable=True)
    personal_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class NotificationRead(Base):
    """When a user last marked an org's in-app notifications read (one row per user and tenant).

    The notifications themselves are derived on demand from existing tables, so this is the only
    stored state; keeping it server-side makes "read" follow the user across browsers and devices."""

    __tablename__ = "notification_reads"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True)
    last_read_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class NotificationDismissal(Base):
    """One in-app notification a user has marked read on its own (one row per user, tenant and item).

    Keyed by the feed's stable item id (``kind:source_row_id``). Separate from NotificationRead's cursor
    so reading one item neither moves the cursor nor affects any other item."""

    __tablename__ = "notification_dismissals"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True)
    item_id: Mapped[str] = mapped_column(Text, primary_key=True)
    dismissed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class NotificationPreference(Base):
    """Which in-app notification kinds a user has muted for an org (one row per user and tenant).

    No row means nothing is muted. Kept apart from NotificationRead because a preference can be set
    before the user has ever marked anything read."""

    __tablename__ = "notification_preferences"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True)
    muted_kinds: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False, server_default=text("'{}'"))


class NotificationSnooze(Base):
    """A notification kind or repository a user has snoozed in an org until ``until`` (#1289). Expired rows are
    ignored on read; snoozing the same target again replaces the end time."""

    __tablename__ = "notification_snoozes"
    __table_args__ = (CheckConstraint("scope IN ('kind', 'repo')", name="ck_notification_snoozes_scope"),)

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True)
    scope: Mapped[str] = mapped_column(String, primary_key=True)
    target: Mapped[str] = mapped_column(String, primary_key=True)
    until: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class Membership(Base):
    __tablename__ = "memberships"
    __table_args__ = (
        UniqueConstraint("tenant_id", "user_id", name="uq_memberships_tenant_user"),
        # Created by 0047 and widened to include "pat" by 0101; `alembic check` does not compare CHECK constraints.
        CheckConstraint("source IN ('github', 'invite', 'pat')", name="ck_memberships_source"),
        # The unique constraint leads with tenant_id, so "which tenants is this user in" needs its own index (0098).
        Index("ix_memberships_user_id", "user_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), nullable=False)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    role: Mapped[str] = mapped_column(String, nullable=False)  # "admin" | "member"
    # How access was granted: "github" (verified GitHub org status), "invite" (accepted
    # invitation) or "pat" (org connected by pasting a PAT). GitHub-driven reconciliation only
    # ever demotes/deletes "github" and "pat" rows.
    source: Mapped[str] = mapped_column(Text, nullable=False, default="github", server_default="github")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Invitation(Base):
    __tablename__ = "invitations"
    __table_args__ = (
        # Partial unique on lower(email) so a concurrent double-insert of the same pending invite
        # gets IntegrityError. Declared here too so create_all (tests) enforces it.
        Index(
            "uq_invitations_org_email_pending",
            "org_id",
            text("lower(email)"),
            unique=True,
            postgresql_where="status = 'pending'",
        ),
        Index("ix_invitations_tenant_id", "tenant_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("orgs.id"), nullable=False)
    email: Mapped[str] = mapped_column(Text, nullable=False)
    token: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    status: Mapped[str] = mapped_column(
        String, nullable=False, default="pending", server_default=text("'pending'")
    )  # pending|accepted|revoked
    invited_by_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    # The role accepting grants ("member" | "admin"); migration 0118. Never changes an existing membership.
    role: Mapped[str] = mapped_column(Text, nullable=False, default="member", server_default=text("'member'"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # NULL = the pre-expiry reminder email is still owed; the reminder sweep stamps it before sending (migration 0119).
    reminder_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), nullable=False)


class ScanResult(Base):
    __tablename__ = "scan_results"
    __table_args__ = (
        Index("ix_scan_results_owner_created_at", "owner", "created_at"),
        # Serves the tenant-scoped "latest scan" reads (public badge, /orgs/{org}/score).
        Index("ix_scan_results_tenant_id_created_at", "tenant_id", text("created_at DESC")),
        # Owner reads compare lower(owner) (a caller can type any casing), which the plain owner index can't serve.
        Index("ix_scan_results_lower_owner_created_at", text("lower(owner)"), text("created_at DESC")),
        # Foreign key to users: deleting a user checks this column (0098).
        Index("ix_scan_results_scanned_by_user_id", "scanned_by_user_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner: Mapped[str] = mapped_column(String, nullable=False)
    # NULL when a scan had no scored checks (nothing was assessed).
    score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    total_checks: Mapped[int] = mapped_column(Integer, nullable=False)
    failed_checks: Mapped[int] = mapped_column(Integer, nullable=False)
    checks_json: Mapped[str] = mapped_column(Text, nullable=False)
    # Repositories the org's scoring exclusions left out of this scan; NULL = unknown (stored before 0127).
    excluded_repos: Mapped[list[str] | None] = mapped_column(ARRAY(Text), nullable=True)
    # Set for personal-endpoint scans only, to gate GET /me/analytics/history; org scans leave it null.
    scanned_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # Best-effort backfill (owner -> org, else scanner's personal tenant); nullable for unmatched rows.
    tenant_id: Mapped[int | None] = mapped_column(ForeignKey("tenants.id"), nullable=True)


class AppConfig(Base):
    __tablename__ = "app_config"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class AutomationRepoSetting(Base):
    """Per-(tenant, repo, feature) opt-in switch + saved options for write automations.

    ``enabled`` defaults False; ``mode`` is feature-specific; ``extra`` holds per-feature JSON."""

    __tablename__ = "automation_repo_settings"
    __table_args__ = (Index("ix_automation_repo_settings_tenant_feature", "tenant_id", "feature"),)

    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), primary_key=True)
    repo: Mapped[str] = mapped_column(String, primary_key=True)
    feature: Mapped[str] = mapped_column(String, primary_key=True)
    mode: Mapped[str | None] = mapped_column(String, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    extra: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class NotificationDestination(Base):
    """A per-tenant chat/webhook destination for alerts. The URL (a bearer-style secret for
    Slack/Teams incoming webhooks) and the optional signing secret are Fernet-encrypted."""

    __tablename__ = "notification_destinations"
    __table_args__ = (Index("ix_notification_destinations_tenant_id", "tenant_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), nullable=False)
    kind: Mapped[str] = mapped_column(String, nullable=False)  # slack | teams | generic | email
    name: Mapped[str] = mapped_column(String, nullable=False)
    encrypted_url: Mapped[str] = mapped_column(Text, nullable=False)
    # HMAC-SHA256 signing secret, `generic` destinations only.
    encrypted_secret: Mapped[str | None] = mapped_column(Text, nullable=True)
    events: Mapped[list] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    # `score_drop` fires when a scan's score falls by at least this many points.
    min_score_drop: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("10"))
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    # Alert filters (migration 0104), applied to the item-list events (new_critical_alert, sla_breach): only alerts at
    # or above `min_severity` (low|medium|high|critical; NULL = all) and in a repo matching `repo_glob` (comma-separated
    # case-insensitive globs; NULL = all) are sent. An alert with no severity (secret scanning) always passes the floor.
    min_severity: Mapped[str | None] = mapped_column(String, nullable=True)
    repo_glob: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Last time an alert claimed this destination; drives the cooldown (see notifications.notify_score_drop).
    last_notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Delivery health (migration 0088), set by notification_repo.record_delivery after every send attempt.
    last_status: Mapped[str | None] = mapped_column(String, nullable=True)  # ok | failed
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    consecutive_failures: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class RepoOwner(Base):
    """Who owns a repository, derived from its CODEOWNERS file by services/repo_owner_sweep.py (migration 0103).
    A row with no owners means "looked, found none"; ``synced_at`` drives the re-check."""

    __tablename__ = "repo_owners"

    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), primary_key=True)
    repo: Mapped[str] = mapped_column(String, primary_key=True)
    owners: Mapped[list] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    source: Mapped[str] = mapped_column(String, nullable=False, server_default=text("'codeowners'"))
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class CheckWaiver(Base):
    """An accepted-risk exception for a security check (see migration 0067). While unexpired, a failing
    check it covers is left out of the score; it stays visible, stamped as waived, in the scan."""

    __tablename__ = "check_waivers"
    __table_args__ = (Index("ix_check_waivers_tenant_id_check_id", "tenant_id", "check_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    check_id: Mapped[str] = mapped_column(Text, nullable=False)
    # NULL = the whole org; otherwise only these repositories.
    repos: Mapped[list[str] | None] = mapped_column(ARRAY(Text), nullable=True)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    owner: Mapped[str] = mapped_column(Text, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_by: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    # Set once the expiry sweep has audited and alerted this waiver's lapse, so that happens once.
    expiry_noted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # How many "about to expire" windows (services/waivers.WARNING_DAYS) the sweep has already announced for the
    # current expiry; 0 = none. Create and renew set it to the windows the expiry is already inside, so the
    # admin who just chose a date is not warned about it, and a renewal re-arms the later warnings.
    expiry_warning_stage: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="0")
    # A revoked waiver stays in the register but no longer applies, holds no cap slot and cannot be changed.
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_by: Mapped[str | None] = mapped_column(Text, nullable=True)


class WaiverRequest(Base):
    """A member's request for a check waiver (#1274). Pending until an org admin approves it (which creates the
    ``check_waivers`` row it points at) or denies it; the decision is kept for the record."""

    __tablename__ = "waiver_requests"
    __table_args__ = (Index("ix_waiver_requests_tenant_id_status", "tenant_id", "status"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    check_id: Mapped[str] = mapped_column(Text, nullable=False)
    # NULL = the whole org; otherwise only these repositories (same meaning as CheckWaiver.repos).
    repos: Mapped[list[str] | None] = mapped_column(ARRAY(Text), nullable=True)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    requested_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    requested_by: Mapped[str] = mapped_column(Text, nullable=False)
    requested_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    # pending | approved | denied
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="pending")
    decided_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decision_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The waiver an approval created. A revoked waiver is kept, so this stays set.
    waiver_id: Mapped[int | None] = mapped_column(ForeignKey("check_waivers.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class PendingInstallation(Base):
    """A GitHub App installation Clevis heard about (``installation.created``) that nobody has connected yet.
    A notice board only: it grants nothing and creates no org. Not tenant data (none exists until the org is
    connected), so no RLS; reads are filtered by the signed-in user's GitHub id (migration 0086)."""

    __tablename__ = "pending_installations"
    __table_args__ = (
        Index("ix_pending_installations_sender", "sender_github_id"),
        Index("ix_pending_installations_requester", "requester_github_id"),
    )

    installation_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    account_login: Mapped[str] = mapped_column(Text, nullable=False)
    account_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # `sender` is whoever completed the installation on GitHub (the approving owner for a request);
    # `requester` is the member who asked for it, when GitHub reports one.
    sender_github_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    sender_login: Mapped[str | None] = mapped_column(Text, nullable=True)
    requester_github_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    requester_login: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class GitHubAppCredentials(Base):
    """The GitHub App's credentials when Clevis created the App through GitHub's manifest flow (migration 0087).
    One row at most (``id`` is pinned to 1). The secrets are Fernet-encrypted with ``JOB_SECRET_KEY``; environment
    variables take precedence field by field (services/github_app_credentials.py). Not tenant data: no RLS, and the
    worker role has no grant on it."""

    __tablename__ = "github_app_credentials"
    __table_args__ = (CheckConstraint("id = 1", name="ck_github_app_credentials_single_row"),)

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, autoincrement=False, default=1)
    app_id: Mapped[str] = mapped_column(Text, nullable=False)
    slug: Mapped[str | None] = mapped_column(Text, nullable=True)
    client_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    client_secret_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    webhook_secret_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    private_key_enc: Mapped[str] = mapped_column(Text, nullable=False)
    created_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class ApiToken(Base):
    """Scoped, revocable machine token. Only a SHA-256 hash is stored; the plaintext is shown once."""

    __tablename__ = "api_tokens"
    __table_args__ = (
        Index("ix_api_tokens_tenant_id", "tenant_id"),
        # ON DELETE SET NULL from users: without it every user delete scans api_tokens (0098).
        Index("ix_api_tokens_created_by_user_id", "created_by_user_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), nullable=False)
    name: Mapped[str] = mapped_column(String, nullable=False)
    token_hash: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    prefix: Mapped[str] = mapped_column(String, nullable=False)
    scope: Mapped[str] = mapped_column(String, nullable=False, server_default="read")
    created_by: Mapped[str] = mapped_column(String, nullable=False)
    # NULL = unknown creator (created before migration 0089 with an email that matched no user, or the user is gone).
    created_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Set when the creator deleted their account, which would otherwise read as "unknown creator" (0123).
    creator_departed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # NULL = never expires (every token created before this column existed).
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class RevokedToken(Base):
    """A session JWT that was logged out before it expired, keyed by its ``jti`` or legacy fingerprint.

    Not tenant data (no RLS): require_auth checks it before any tenant context exists. Rows are only
    needed until the token's own ``exp`` and are purged opportunistically on logout.
    """

    __tablename__ = "revoked_tokens"
    __table_args__ = (
        Index("ix_revoked_tokens_expires_at", "expires_at"),
        # ON DELETE CASCADE from users (0098).
        Index("ix_revoked_tokens_user_id", "user_id"),
    )

    jti: Mapped[str] = mapped_column(String, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class UserSession(Base):
    """One issued session JWT, keyed by its ``jti``, so a user can list their sessions and end one.

    Not tenant data (no RLS), like RevokedToken: require_auth touches it before any tenant context exists,
    and every query filters by the authenticated user. Holds an IP and user-agent hint (personal data).
    Ending a session writes its jti to ``revoked_tokens`` (what require_auth actually checks) and deletes
    the row here.
    """

    __tablename__ = "user_sessions"
    __table_args__ = (Index("ix_user_sessions_user_id", "user_id"),)

    jti: Mapped[str] = mapped_column(String, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    user_agent: Mapped[str | None] = mapped_column(String, nullable=True)
    ip: Mapped[str | None] = mapped_column(String, nullable=True)


# Pool sizing. require_auth opens a transaction at the start of every request, so a connection stays
# checked out for the whole request, including slow GitHub calls; the default 5 + 10 overflow and a
# 30s checkout wait let ~15 concurrent proxying requests starve everything else for half a minute.
# Hard-coded (not env vars) because a wrong value is an outage, not a preference; keep the total
# (pool_size + max_overflow) well under Postgres' max_connections once the worker is counted.
_POOL_SIZE = 10
_MAX_OVERFLOW = 10
# Fail a request that can't get a connection quickly, rather than hold it open for 30s first.
_POOL_TIMEOUT_SECONDS = 10
# Retire connections before a proxy/firewall idle timeout silently drops them.
_POOL_RECYCLE_SECONDS = 1800
# Matches the worker's bound on a connect (apps/worker/src/worker.py): a dead host must not hang a
# request thread indefinitely.
_CONNECT_TIMEOUT_SECONDS = 5


def _build_engine(url: str):
    """The API's engine. ``pool_pre_ping`` makes a connection killed by a Postgres restart or a
    network blip get replaced transparently instead of failing the first request that draws it."""
    return create_engine(
        url,
        pool_size=_POOL_SIZE,
        max_overflow=_MAX_OVERFLOW,
        pool_timeout=_POOL_TIMEOUT_SECONDS,
        pool_recycle=_POOL_RECYCLE_SECONDS,
        pool_pre_ping=True,
        connect_args={"connect_timeout": _CONNECT_TIMEOUT_SECONDS},
    )


engine = _build_engine(settings.database_url.get_secret_value())
SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)


def set_session_user(db: Session, user_id: int) -> None:
    """Set app.user_id alone, for write paths that know the acting user but not a single tenant.

    Satisfies the RLS self-access clause (user_id match) on memberships/github_installations.

    Transaction-scoped (SET LOCAL) and re-applied by `_reapply_session_user` at the start of every later
    transaction, exactly like the tenant: a plain SET survives COMMIT on the physical connection, and the
    cleanup RESET after a rollback re-checks a connection out of the pool, which may be a different one,
    so the request's own connection could go back to the pool still carrying this user (#1743).
    """
    db.execute(text(f"SET LOCAL app.user_id = {int(user_id)}"))
    # Kept on the Session too: it is what re-applies the setting after a commit, and the connection
    # setting alone can be inherited from a pooled connection, so it is not proof of who is acting.
    db.info["user_id"] = int(user_id)


def session_user_id(db: Session) -> int | None:
    """The user `require_auth` recorded on this session, or None outside an authenticated request."""
    return db.info.get("user_id")


def set_session_tenant(db: Session, tenant_id: int) -> None:
    """Set app.tenant_id alone, for system paths with no acting user (e.g. the webhook receiver).

    Only sets session state for RLS; tenant_id must come from a trusted resolution
    (e.g. resolve_installation_tenant_id()).

    The tenant is remembered on the Session and re-applied by `_reapply_session_tenant` at the start of
    every later transaction: a commit hands the connection back to the pool and the next statement may
    draw a different one, so a one-off SET would be silently lost mid-sweep. SET LOCAL (transaction
    scoped) also means no connection is ever returned to the pool carrying the setting.
    """
    db.execute(text(f"SET LOCAL app.tenant_id = {int(tenant_id)}"))
    db.info["tenant_id"] = int(tenant_id)


@contextmanager
def tenant_write(db: Session, tenant_id: int):
    """Point app.tenant_id at ``tenant_id`` for one write to a tenant other than the session's, then put it back.
    RLS only accepts an INSERT into memberships/github_installations from the row's own tenant (0122). It is put
    on the Session too, so a savepoint or commit inside the block does not fall back to the session's tenant."""
    previous = db.execute(text("SELECT current_setting('app.tenant_id', true)")).scalar() or ""
    remembered = db.info.get("tenant_id")
    set_config = text("SELECT set_config('app.tenant_id', :value, true)")
    db.execute(set_config, {"value": str(int(tenant_id))})
    db.info["tenant_id"] = int(tenant_id)
    completed = False
    try:
        yield
        completed = True
    finally:
        if remembered is None:
            db.info.pop("tenant_id", None)
        else:
            db.info["tenant_id"] = remembered
        if db.in_transaction():
            try:
                db.execute(set_config, {"value": previous})
            except SQLAlchemyError:
                # A failed transaction takes no SQL (its rollback clears the setting); don't hide why it failed.
                if completed:
                    raise


@event.listens_for(Session, "after_begin")
def _reapply_session_tenant(session: Session, transaction, connection) -> None:
    tenant_id = session.info.get("tenant_id")
    if tenant_id is not None:
        connection.execute(text(f"SET LOCAL app.tenant_id = {int(tenant_id)}"))


@event.listens_for(Session, "after_begin")
def _reapply_session_user(session: Session, transaction, connection) -> None:
    user_id = session.info.get("user_id")
    if user_id is not None:
        connection.execute(text(f"SET LOCAL app.user_id = {int(user_id)}"))


def release_connection(db: Session) -> None:
    """Hand the request's pooled connection back before a slow external call (a scan is hundreds of GitHub
    calls) instead of holding it, in an open transaction, for the whole call.

    The RLS context set by the auth dependencies is remembered on the Session and re-applied to each new
    transaction, so it is forgotten here (the RESETs below are belt and braces). The session reconnects on its next use; re-apply the
    context (`set_tenant_session_context` / `set_session_user`) before touching tenant data again, and read
    anything needed from ORM objects first: committing expires them.
    """
    db.commit()
    db.info.pop("tenant_id", None)
    db.info.pop("user_id", None)
    db.execute(text("RESET app.tenant_id"))
    db.execute(text("RESET app.user_id"))
    db.commit()


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        # Belt and braces: the context is SET LOCAL (transaction-scoped), so nothing should survive the
        # rollback, but a stray plain SET must never reach the next request.
        try:
            db.rollback()
            db.execute(text("RESET app.tenant_id"))
            db.execute(text("RESET app.user_id"))
            db.commit()
            db.close()
        except Exception:
            # If the reset may not have taken, invalidate() so a possibly tenant-scoped connection
            # is discarded rather than reused.
            logger.exception("failed to reset tenant session context; invalidating connection instead of reusing it")
            db.invalidate()
