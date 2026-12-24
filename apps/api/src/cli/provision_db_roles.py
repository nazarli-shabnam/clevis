"""Create the restricted database roles (``clevis_api``, ``clevis_worker``) and give them their grants.

The API's entrypoint runs this after every migration, as the database owner, so a fresh volume and an existing one
end up the same. A role is handled only when its password is set. Safe to re-run: it converges the password and
role attributes and re-applies the grants.

Run by hand with ``DATABASE_URL`` pointing at the owner: ``python -m src.cli.provision_db_roles``.

A migration that adds a table, sequence or restricted function must also list it here: its own GRANT only takes
effect where the role already existed when it ran.
"""

import os
import sys

import psycopg
from psycopg import sql

_ALL = "SELECT, INSERT, UPDATE, DELETE"

# table -> privileges. A table with an integer id also needs its sequence, listed below.
API_TABLES = {
    **dict.fromkeys(
        (
            "users", "orgs", "tenants", "memberships", "invitations", "github_installations", "saved_tokens",
            "scan_results", "jobs", "app_config", "webhook_deliveries", "pending_installations",
            "cache_size_points", "repo_owners", "github_app_credentials", "org_members", "repo_collaborators",
            "automation_repo_settings", "notification_destinations", "api_tokens", "notification_reads",
            "check_waivers", "waiver_requests", "notification_preferences", "notification_snoozes",
            "revoked_tokens", "user_sessions", "notification_dismissals",
        ),
        _ALL,
    ),
    # Append-only for the API (account deletion detaches rows through a SECURITY DEFINER function).
    "audit_logs": "SELECT, INSERT",
    "repo_events": "SELECT, INSERT, DELETE",
    **dict.fromkeys(
        (
            "repo_event_daily_counts", "activity_sync_cursors", "security_alerts", "security_alert_syncs",
            "repo_move_edges", "org_membership_sync_cursors", "background_loop_status",
        ),
        "SELECT, INSERT, UPDATE",
    ),
}
API_COLUMNS = [("repo_events", "UPDATE (delivery_id)")]
API_SEQUENCE_TABLES = (
    "users", "orgs", "tenants", "memberships", "invitations", "github_installations", "saved_tokens", "audit_logs",
    "scan_results", "jobs", "webhook_deliveries", "repo_events", "security_alerts", "org_members",
    "repo_collaborators", "notification_destinations", "api_tokens", "check_waivers", "waiver_requests",
)
# SECURITY DEFINER functions whose PUBLIC EXECUTE their migration revokes.
API_FUNCTIONS = (
    "resolve_api_token(text)",
    "public_badge_score(text)",
    "public_badge_scan(text)",
    "public_badge_state(text)",
    "audit_logs_for_admin_filtered(text, text, text, timestamptz, timestamptz, integer, integer)",
    "audit_logs_for_admin_filtered(text, text, text, text, timestamptz, timestamptz, integer, integer)",
    "resolve_installation_tenant_id(bigint)",
    "invitation_tenant_by_token(text)",
    "pending_invitations_for_email(text)",
    "audit_logs_for_admin(text, integer)",
    "audit_log_actions()",
    "purge_tenant_github_data(integer)",
    "detach_tenant_audit_logs(integer)",
)

# The worker parses GitHub-controlled payloads: only what its handlers use, nothing on github_app_credentials.
WORKER_TABLES = {
    "jobs": "SELECT, UPDATE",
    "app_config": "SELECT",
    "audit_logs": "INSERT",
    "memberships": "SELECT, DELETE",
    "webhook_deliveries": "SELECT, UPDATE",
    "repo_events": "SELECT, INSERT",
    **dict.fromkeys(
        (
            "repo_event_daily_counts", "activity_sync_cursors", "security_alerts", "security_alert_syncs",
            "org_membership_sync_cursors",
        ),
        "SELECT, INSERT, UPDATE",
    ),
    "org_members": _ALL,
    "repo_collaborators": _ALL,
}
WORKER_COLUMNS = [
    ("users", "SELECT (id, github_user_id)"),
    ("memberships", "UPDATE (role)"),
    ("repo_events", "UPDATE (delivery_id)"),
    ("orgs", "SELECT (tenant_id, github_login, revoke_tokens_on_creator_leave)"),
    ("api_tokens", "SELECT (id, tenant_id, created_by_user_id, name, revoked_at), UPDATE (revoked_at)"),
]
WORKER_SEQUENCE_TABLES = ("audit_logs", "repo_events", "security_alerts", "org_members", "repo_collaborators")


def _provision(conn, role: str, password: str, tables, columns, sequence_tables, functions=()) -> None:
    name = sql.Identifier(role)
    if conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone() is None:
        conn.execute(sql.SQL("CREATE ROLE {} LOGIN").format(name))
    # Only LOGIN and PASSWORD: naming SUPERUSER, REPLICATION or BYPASSRLS needs a superuser, and an external
    # database's owner often is not one. CREATE ROLE leaves them all off.
    conn.execute(sql.SQL("ALTER ROLE {} WITH LOGIN PASSWORD {}").format(name, sql.Literal(password)))
    # The point of these roles is to be subject to Row-Level Security.
    if conn.execute("SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = %s", (role,)).fetchone()[0]:
        raise RuntimeError(f"role {role} is a superuser or has BYPASSRLS; remove that or drop the role")
    conn.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(sql.Identifier(conn.info.dbname), name))
    conn.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(name))
    # Table names, privileges and signatures are the constants above, never input.
    for table, privileges in [*tables.items(), *columns]:
        conn.execute(sql.SQL("GRANT {} ON {} TO {}").format(sql.SQL(privileges), sql.Identifier(table), name))
    for table in sequence_tables:
        conn.execute(
            sql.SQL("GRANT USAGE, SELECT ON SEQUENCE {} TO {}").format(sql.Identifier(f"{table}_id_seq"), name)
        )
    for signature in functions:
        conn.execute(sql.SQL("GRANT EXECUTE ON FUNCTION {} TO {}").format(sql.SQL(signature), name))


def provision(url: str, api_password: str | None, worker_password: str | None) -> list[str]:
    """Provision each role that has a password, all in one transaction. Returns the roles handled."""
    done = []
    with psycopg.connect(url.replace("+psycopg", "", 1)) as conn:
        # Same lock as migration 0078, so two replicas starting together queue instead of colliding.
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('clevis:api-role-grants'))")
        if api_password:
            _provision(
                conn, "clevis_api", api_password, API_TABLES, API_COLUMNS, API_SEQUENCE_TABLES, API_FUNCTIONS
            )
            conn.execute("REVOKE UPDATE, DELETE ON audit_logs FROM clevis_api")
            done.append("clevis_api")
        if worker_password:
            _provision(
                conn, "clevis_worker", worker_password, WORKER_TABLES, WORKER_COLUMNS, WORKER_SEQUENCE_TABLES
            )
            done.append("clevis_worker")
    return done


def main() -> int:
    url = os.environ.get("DATABASE_URL")
    if not url:
        print("ERROR: DATABASE_URL must point at the database owner", file=sys.stderr)
        return 1
    done = provision(url, os.environ.get("API_DB_PASSWORD"), os.environ.get("WORKER_DB_PASSWORD"))
    print(f"database roles provisioned: {', '.join(done) or 'none (no role password set)'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
