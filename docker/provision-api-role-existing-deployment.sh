#!/bin/sh
set -e

# Manual provisioning for the clevis_api Postgres role on an EXISTING deployment (a db
# volume that's already initialized, so docker-entrypoint-initdb.d/02-create-api-role.sh
# won't run automatically -- see docs/self-hosting.md).
#
# Deliberately NOT placed under docker/postgres-init/: that whole directory auto-runs on
# every fresh volume via docker-entrypoint-initdb.d, at a point before Alembic has
# created any tables yet -- the GRANT ... ON users, orgs, ... statements below would
# fail with "relation does not exist" if this ran automatically on a fresh volume. This
# script is for the existing-deployment case only, where those tables already exist,
# and is meant to be copied into the db container and run by hand.
#
# Bundles role creation and every grant (schema, table, sequence -- matching migration
# 0032's grant list exactly) into ONE psql invocation wrapped in a single transaction,
# so a failure partway through leaves the role either fully provisioned or not created
# at all -- never stuck with CONNECT but no table access.
if [ -z "$API_DB_PASSWORD" ]; then
  echo "ERROR: API_DB_PASSWORD must be set in the db container's environment" >&2
  exit 1
fi

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  -v api_password="$API_DB_PASSWORD" -v db_name="$POSTGRES_DB" <<-'EOSQL'
BEGIN;

-- Same lock as migration 0078: whichever of the two runs second sees the other's committed
-- function/role, so the audit_logs_for_admin_filtered grant below cannot be skipped by both.
SELECT pg_advisory_xact_lock(hashtext('clevis:api-role-grants'));

-- psql's :'var' substitution doesn't reach inside a dollar-quoted string, so the DO
-- block is built as text via format()/%L (which also handles escaping the password
-- safely) and executed with \gexec, rather than interpolating :'api_password'
-- directly inside $do$...$do$. Mirrors docker/postgres-init/02-create-api-role.sh.
SELECT format($fmt$
DO $do$
BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'clevis_api') THEN
    CREATE ROLE clevis_api WITH LOGIN PASSWORD %L;
  END IF;
END
$do$;
$fmt$, :'api_password') \gexec

-- Runs unconditionally (not just on first creation) so re-running this script always
-- converges the role to the current API_DB_PASSWORD and to the least-privilege
-- attributes below. NOBYPASSRLS matters: the whole point of this role is to actually be
-- subject to Row-Level Security, unlike DB_USER.
SELECT format($fmt$
ALTER ROLE clevis_api WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD %L;
$fmt$, :'api_password') \gexec

GRANT CONNECT ON DATABASE :"db_name" TO clevis_api;
GRANT USAGE ON SCHEMA public TO clevis_api;
GRANT SELECT, INSERT, UPDATE, DELETE ON users, orgs, tenants, memberships, invitations, github_installations, saved_tokens, audit_logs, scan_results, jobs, app_config, webhook_deliveries TO clevis_api;
GRANT USAGE, SELECT ON users_id_seq, orgs_id_seq, tenants_id_seq, memberships_id_seq, invitations_id_seq, github_installations_id_seq, saved_tokens_id_seq, audit_logs_id_seq, scan_results_id_seq, jobs_id_seq, webhook_deliveries_id_seq TO clevis_api;

-- repo_events (migration 0036): the API doesn't write this table itself (only
-- apps/worker's consumer does), but CI runs apps/worker's tests under clevis_api too (no
-- separate clevis_worker CI provisioning), so the consumer's tests need this grant to
-- pass. Guarded by existence -- this script is safe to re-run, and a re-run against a
-- deployment that hasn't applied migration 0036 yet would otherwise fail on "relation
-- does not exist" and roll back every grant in this transaction.
DO $do$
BEGIN
  IF EXISTS (SELECT FROM pg_tables WHERE schemaname = 'public' AND tablename = 'repo_events') THEN
    GRANT SELECT, INSERT, DELETE ON repo_events TO clevis_api;
    GRANT UPDATE (delivery_id) ON repo_events TO clevis_api;
    GRANT USAGE, SELECT ON repo_events_id_seq TO clevis_api;
  END IF;
END
$do$;

-- repo_event_daily_counts (migration 0037): same reasoning as repo_events above -- CI
-- runs apps/worker's tests as clevis_api, and this table has no sequence (composite PK),
-- so only the table grant is needed.
DO $do$
BEGIN
  IF EXISTS (SELECT FROM pg_tables WHERE schemaname = 'public' AND tablename = 'repo_event_daily_counts') THEN
    GRANT SELECT, INSERT, UPDATE ON repo_event_daily_counts TO clevis_api;
  END IF;
END
$do$;

-- activity_sync_cursors (migration 0038): same reasoning as repo_event_daily_counts
-- above -- CI runs apps/worker's tests as clevis_api, and this table has no sequence
-- (tenant_id is the PK), so only the table grant is needed.
DO $do$
BEGIN
  IF EXISTS (SELECT FROM pg_tables WHERE schemaname = 'public' AND tablename = 'activity_sync_cursors') THEN
    GRANT SELECT, INSERT, UPDATE ON activity_sync_cursors TO clevis_api;
  END IF;
END
$do$;

-- security_alerts (migration 0039): same reasoning as activity_sync_cursors above -- CI
-- runs apps/worker's tests as clevis_api, and this table upserts (not just inserts), so
-- UPDATE is needed alongside SELECT/INSERT; it has a surrogate id sequence, unlike the
-- two tables above.
DO $do$
BEGIN
  IF EXISTS (SELECT FROM pg_tables WHERE schemaname = 'public' AND tablename = 'security_alerts') THEN
    GRANT SELECT, INSERT, UPDATE ON security_alerts TO clevis_api;
    GRANT USAGE, SELECT ON security_alerts_id_seq TO clevis_api;
  END IF;
END
$do$;

-- security_alert_syncs (migration 0080): the Security matrix reads it, the tests seed it, and CI runs
-- apps/worker's tests as clevis_api too. Upserted like the cursor tables above (composite PK, no sequence);
-- no DELETE: the uninstall purge goes through purge_tenant_github_data().
DO $do$
BEGIN
  IF EXISTS (SELECT FROM pg_tables WHERE schemaname = 'public' AND tablename = 'security_alert_syncs') THEN
    GRANT SELECT, INSERT, UPDATE ON security_alert_syncs TO clevis_api;
  END IF;
END
$do$;

-- pending_installations (migration 0086): notices from installation.created webhooks. The API writes it from the
-- webhook receiver, reads it for Settings and deletes rows once connected or past their age limit; no sequence
-- is used (the primary key is GitHub's installation id) and the worker never touches it.
DO $do$
BEGIN
  IF EXISTS (SELECT FROM pg_tables WHERE schemaname = 'public' AND tablename = 'pending_installations') THEN
    GRANT SELECT, INSERT, UPDATE, DELETE ON pending_installations TO clevis_api;
  END IF;
END
$do$;

-- repo_move_edges (migration 0090): remembered old -> new repo names. The API reads and writes it (no DELETE: the
-- uninstall purge is SECURITY DEFINER); composite primary key, so no sequence; the worker never touches it.
DO $do$
BEGIN
  IF EXISTS (SELECT FROM pg_tables WHERE schemaname = 'public' AND tablename = 'repo_move_edges') THEN
    GRANT SELECT, INSERT, UPDATE ON repo_move_edges TO clevis_api;
  END IF;
END
$do$;

-- cache_size_points (migration 0094): one row per (tenant, day) with the org's Actions cache bytes. The API reads
-- and upserts it from the cockpit and deletes by tenant on account deletion; composite primary key, so no sequence;
-- the worker never touches it.
DO $do$
BEGIN
  IF EXISTS (SELECT FROM pg_tables WHERE schemaname = 'public' AND tablename = 'cache_size_points') THEN
    GRANT SELECT, INSERT, UPDATE, DELETE ON cache_size_points TO clevis_api;
  END IF;
END
$do$;

-- repo_owners (migration 0105): repository owners read from CODEOWNERS. The API's repo-owner sweep upserts it and the
-- Repositories page reads it; account deletion deletes by tenant. Composite primary key, so no sequence; the worker
-- never touches it.
DO $do$
BEGIN
  IF EXISTS (SELECT FROM pg_tables WHERE schemaname = 'public' AND tablename = 'repo_owners') THEN
    GRANT SELECT, INSERT, UPDATE, DELETE ON repo_owners TO clevis_api;
  END IF;
END
$do$;

-- github_app_credentials (migration 0087): the GitHub App's encrypted credentials when it was created from
-- Settings. The API reads them to mint tokens and verify webhooks and writes them once at creation; the primary key
-- is the constant 1 (no sequence) and the worker role deliberately gets nothing, so it can never read the App key.
DO $do$
BEGIN
  IF EXISTS (SELECT FROM pg_tables WHERE schemaname = 'public' AND tablename = 'github_app_credentials') THEN
    GRANT SELECT, INSERT, UPDATE, DELETE ON github_app_credentials TO clevis_api;
  END IF;
END
$do$;

-- org_members + repo_collaborators (migration 0040): same reasoning as security_alerts
-- above -- both upsert AND delete (a row is removed on member_removed/removed, not
-- soft-marked), so DELETE is needed alongside SELECT/INSERT/UPDATE; both have a
-- surrogate id sequence.
DO $do$
BEGIN
  IF EXISTS (SELECT FROM pg_tables WHERE schemaname = 'public' AND tablename = 'org_members') THEN
    GRANT SELECT, INSERT, UPDATE, DELETE ON org_members TO clevis_api;
    GRANT USAGE, SELECT ON org_members_id_seq TO clevis_api;
  END IF;
  IF EXISTS (SELECT FROM pg_tables WHERE schemaname = 'public' AND tablename = 'repo_collaborators') THEN
    GRANT SELECT, INSERT, UPDATE, DELETE ON repo_collaborators TO clevis_api;
    GRANT USAGE, SELECT ON repo_collaborators_id_seq TO clevis_api;
  END IF;
END
$do$;

-- org_membership_sync_cursors (migration 0041): same reasoning as activity_sync_cursors
-- above -- CI runs apps/worker's tests as clevis_api, and this table has no sequence
-- (tenant_id is the PK), so only the table grant is needed.
DO $do$
BEGIN
  IF EXISTS (SELECT FROM pg_tables WHERE schemaname = 'public' AND tablename = 'org_membership_sync_cursors') THEN
    GRANT SELECT, INSERT, UPDATE ON org_membership_sync_cursors TO clevis_api;
  END IF;
END
$do$;

-- automation_repo_settings (migration 0043): the per-(tenant, repo, feature) automation
-- opt-in + preset store. The API upserts (get-then-insert-or-update) and will delete
-- rows, so all four DML privileges are needed; composite PK, no sequence. Same existence
-- guard + CI-runs-as-clevis_api reasoning as the tables above.
DO $do$
BEGIN
  IF EXISTS (SELECT FROM pg_tables WHERE schemaname = 'public' AND tablename = 'automation_repo_settings') THEN
    GRANT SELECT, INSERT, UPDATE, DELETE ON automation_repo_settings TO clevis_api;
  END IF;
END
$do$;

-- notification_destinations (migration 0048): the API owns chat/webhook alert destination
-- CRUD, so all four DML privileges plus the surrogate id sequence. Same existence guard +
-- CI-runs-as-clevis_api reasoning as the tables above (migration 0048's own GRANT is
-- skipped in CI because clevis_api doesn't exist yet when Alembic runs).
DO $do$
BEGIN
  IF EXISTS (SELECT FROM pg_tables WHERE schemaname = 'public' AND tablename = 'notification_destinations') THEN
    GRANT SELECT, INSERT, UPDATE, DELETE ON notification_destinations TO clevis_api;
    GRANT USAGE, SELECT ON notification_destinations_id_seq TO clevis_api;
  END IF;
END
$do$;

-- api_tokens (migration 0049) + its two SECURITY DEFINER lookups, whose default PUBLIC
-- EXECUTE the migration revokes and re-grants only to clevis_api (skipped in CI for the
-- same reason as notification_destinations above).
DO $do$
BEGIN
  IF EXISTS (SELECT FROM pg_tables WHERE schemaname = 'public' AND tablename = 'api_tokens') THEN
    GRANT SELECT, INSERT, UPDATE, DELETE ON api_tokens TO clevis_api;
    GRANT USAGE, SELECT ON api_tokens_id_seq TO clevis_api;
  END IF;
  IF EXISTS (SELECT FROM pg_proc WHERE proname = 'resolve_api_token') THEN
    GRANT EXECUTE ON FUNCTION resolve_api_token(text) TO clevis_api;
  END IF;
  IF EXISTS (SELECT FROM pg_proc WHERE proname = 'public_badge_score') THEN
    GRANT EXECUTE ON FUNCTION public_badge_score(text) TO clevis_api;
  END IF;
  IF EXISTS (SELECT FROM pg_proc WHERE proname = 'public_badge_scan') THEN
    GRANT EXECUTE ON FUNCTION public_badge_scan(text) TO clevis_api;
  END IF;
  IF EXISTS (SELECT FROM pg_proc WHERE proname = 'public_badge_state') THEN
    GRANT EXECUTE ON FUNCTION public_badge_state(text) TO clevis_api;
  END IF;
END
$do$;

-- notification_reads (migration 0060): the per-user "notifications read up to" marker, read and
-- upserted by the API. Composite primary key, so no sequence. Same CI-runs-as-clevis_api
-- reasoning as above (migration 0060's own GRANT is skipped when clevis_api doesn't exist yet).
DO $do$
BEGIN
  IF EXISTS (SELECT FROM pg_tables WHERE schemaname = 'public' AND tablename = 'notification_reads') THEN
    GRANT SELECT, INSERT, UPDATE, DELETE ON notification_reads TO clevis_api;
  END IF;
END
$do$;

-- check_waivers (migration 0067): accepted-risk exceptions, read and written by the API. Serial id, so
-- the sequence grant too; same existence guard and CI reasoning as above.
DO $do$
BEGIN
  IF EXISTS (SELECT FROM pg_tables WHERE schemaname = 'public' AND tablename = 'check_waivers') THEN
    GRANT SELECT, INSERT, UPDATE, DELETE ON check_waivers TO clevis_api;
    GRANT USAGE, SELECT ON check_waivers_id_seq TO clevis_api;
  END IF;
END
$do$;

-- waiver_requests (migration 0095): members' pending requests for a waiver, read and written by the API
-- (DELETE because account deletion clears every tenant table). Serial id, so the sequence grant too; same
-- existence guard as above.
DO $do$
BEGIN
  IF EXISTS (SELECT FROM pg_tables WHERE schemaname = 'public' AND tablename = 'waiver_requests') THEN
    GRANT SELECT, INSERT, UPDATE, DELETE ON waiver_requests TO clevis_api;
    GRANT USAGE, SELECT ON waiver_requests_id_seq TO clevis_api;
  END IF;
END
$do$;

-- notification_preferences (migration 0066): per-user muted notification kinds, read and upserted by
-- the API. Composite primary key, so no sequence; same reasoning as notification_reads above.
DO $do$
BEGIN
  IF EXISTS (SELECT FROM pg_tables WHERE schemaname = 'public' AND tablename = 'notification_preferences') THEN
    GRANT SELECT, INSERT, UPDATE, DELETE ON notification_preferences TO clevis_api;
  END IF;
END
$do$;

-- notification_snoozes (migration 0112): per-user snoozed notification kinds and repositories. Composite
-- primary key, so no sequence.
DO $do$
BEGIN
  IF EXISTS (SELECT FROM pg_tables WHERE schemaname = 'public' AND tablename = 'notification_snoozes') THEN
    GRANT SELECT, INSERT, UPDATE, DELETE ON notification_snoozes TO clevis_api;
  END IF;
END
$do$;

-- background_loop_status (migration 0120): the last tick of each API background loop, upserted by run_sweep_loop.
-- Text primary key, so no sequence. No RLS (instance-wide, not tenant data).
DO $do$
BEGIN
  IF EXISTS (SELECT FROM pg_tables WHERE schemaname = 'public' AND tablename = 'background_loop_status') THEN
    GRANT SELECT, INSERT, UPDATE ON background_loop_status TO clevis_api;
  END IF;
END
$do$;

-- revoked_tokens (migration 0050): the per-session logout denylist require_auth reads and the
-- logout endpoint writes. Natural text primary key, so no sequence. No RLS (not tenant data).
-- Skipped in CI for the same reason as the tables above.
DO $do$
BEGIN
  IF EXISTS (SELECT FROM pg_tables WHERE schemaname = 'public' AND tablename = 'revoked_tokens') THEN
    GRANT SELECT, INSERT, UPDATE, DELETE ON revoked_tokens TO clevis_api;
  END IF;
END
$do$;

-- user_sessions (migration 0077) and notification_dismissals (migration 0076): migrations only grant
-- clevis_api when the role already exists, which is not true the first time this script runs (CI creates
-- the role after Alembic). Composite/text primary keys, so no sequences. Guarded by existence.
DO $do$
BEGIN
  IF EXISTS (SELECT FROM pg_tables WHERE schemaname = 'public' AND tablename = 'user_sessions') THEN
    GRANT SELECT, INSERT, UPDATE, DELETE ON user_sessions TO clevis_api;
  END IF;
  IF EXISTS (SELECT FROM pg_tables WHERE schemaname = 'public' AND tablename = 'notification_dismissals') THEN
    GRANT SELECT, INSERT, UPDATE, DELETE ON notification_dismissals TO clevis_api;
  END IF;
  -- Migration 0075's filtered workspace-admin audit read (PUBLIC EXECUTE is revoked there).
  IF to_regprocedure('public.audit_logs_for_admin_filtered(text, text, text, timestamptz, timestamptz, integer, integer)') IS NOT NULL THEN
    GRANT EXECUTE ON FUNCTION public.audit_logs_for_admin_filtered(text, text, text, timestamptz, timestamptz, integer, integer) TO clevis_api;
  END IF;
  -- Migration 0078's action-prefix overload of the same function (also PUBLIC-revoked).
  IF to_regprocedure('public.audit_logs_for_admin_filtered(text, text, text, text, timestamptz, timestamptz, integer, integer)') IS NOT NULL THEN
    GRANT EXECUTE ON FUNCTION public.audit_logs_for_admin_filtered(text, text, text, text, timestamptz, timestamptz, integer, integer) TO clevis_api;
  END IF;
END
$do$;

-- resolve_installation_tenant_id() (migration 0035) REVOKEs its default PUBLIC EXECUTE
-- and re-GRANTs it only to clevis_api -- but that migration's own GRANT is conditional
-- on clevis_api already existing, which isn't true the first time this script runs.
-- Guarded by existence so this still works against a deployment where migration 0035
-- hasn't run yet.
DO $do$
BEGIN
  -- Migration 0099 replaced the integer signature with a bigint one; grant whichever this deployment has.
  IF to_regprocedure('public.resolve_installation_tenant_id(integer)') IS NOT NULL THEN
    GRANT EXECUTE ON FUNCTION resolve_installation_tenant_id(integer) TO clevis_api;
  END IF;
  IF to_regprocedure('public.resolve_installation_tenant_id(bigint)') IS NOT NULL THEN
    GRANT EXECUTE ON FUNCTION resolve_installation_tenant_id(bigint) TO clevis_api;
  END IF;
  -- Same pattern for migration 0047's invitation token -> tenant lookup.
  IF EXISTS (SELECT FROM pg_proc WHERE proname = 'invitation_tenant_by_token') THEN
    GRANT EXECUTE ON FUNCTION invitation_tenant_by_token(text) TO clevis_api;
  END IF;
  -- Migration 0068's RLS-safe reads: pending invites by email, workspace-admin audit log.
  IF EXISTS (SELECT FROM pg_proc WHERE proname = 'pending_invitations_for_email') THEN
    GRANT EXECUTE ON FUNCTION pending_invitations_for_email(text) TO clevis_api;
    GRANT EXECUTE ON FUNCTION audit_logs_for_admin(text, integer) TO clevis_api;
    GRANT EXECUTE ON FUNCTION audit_log_actions() TO clevis_api;
  END IF;
  -- Migration 0069's uninstall purge (clevis_api has no DELETE on several of the tables it clears).
  IF EXISTS (SELECT FROM pg_proc WHERE proname = 'purge_tenant_github_data') THEN
    GRANT EXECUTE ON FUNCTION purge_tenant_github_data(integer) TO clevis_api;
  END IF;
  -- Migration 0093's account-deletion detach of a personal tenant's audit rows (audit_logs' RLS rejects a NULL tenant).
  IF EXISTS (SELECT FROM pg_proc WHERE proname = 'detach_tenant_audit_logs') THEN
    GRANT EXECUTE ON FUNCTION detach_tenant_audit_logs(integer) TO clevis_api;
  END IF;
END
$do$;

COMMIT;
EOSQL
