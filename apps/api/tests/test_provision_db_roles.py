"""The role provisioning the API entrypoint runs. Every run here is rolled back, so no password or grant changes."""

import os
from contextlib import contextmanager
from unittest.mock import patch

import psycopg
import pytest

from src.cli import provision_db_roles
from src.core.config import settings


@pytest.fixture()
def owner():
    url = os.environ.get("TEST_OWNER_DATABASE_URL", settings.database_url.get_secret_value())
    with psycopg.connect(url.replace("+psycopg", "", 1)) as conn:
        if not conn.execute("SELECT rolcreaterole OR rolsuper FROM pg_roles WHERE rolname = current_user").fetchone()[0]:
            pytest.skip("needs a database owner that can create roles")
        conn.rollback()

        @contextmanager
        def same_connection(_url):
            yield conn  # no commit on exit, unlike a real connection's context

        with patch.object(provision_db_roles.psycopg, "connect", same_connection):
            yield conn
        conn.rollback()


def _can(conn, role, table, privilege):
    return conn.execute("SELECT has_table_privilege(%s, %s, %s)", (role, table, privilege)).fetchone()[0]


def test_both_roles_are_created_restricted(owner, monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://owner@localhost/x")
    monkeypatch.setenv("API_DB_PASSWORD", "api-test-pw")
    monkeypatch.setenv("WORKER_DB_PASSWORD", "worker-test-pw")

    assert provision_db_roles.main() == 0

    assert "clevis_api, clevis_worker" in capsys.readouterr().out
    for role in ("clevis_api", "clevis_worker"):
        flags = owner.execute("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = %s", (role,)).fetchone()
        assert flags == (False, False)
    assert _can(owner, "clevis_api", "audit_logs", "INSERT")
    assert not _can(owner, "clevis_api", "audit_logs", "UPDATE") and not _can(owner, "clevis_api", "audit_logs", "DELETE")
    assert not _can(owner, "clevis_worker", "github_app_credentials", "SELECT")


def test_a_role_without_a_password_is_left_alone(owner, monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", "postgresql://owner@localhost/x")
    monkeypatch.delenv("API_DB_PASSWORD", raising=False)
    monkeypatch.delenv("WORKER_DB_PASSWORD", raising=False)
    assert provision_db_roles.main() == 0
    assert "none" in capsys.readouterr().out


def test_it_needs_the_owner_url(monkeypatch, capsys):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert provision_db_roles.main() == 1
    assert "DATABASE_URL" in capsys.readouterr().err


def test_an_owner_that_is_not_a_superuser_can_provision(owner):
    owner.execute("CREATE ROLE clevis_tmp_owner CREATEROLE")
    owner.execute("GRANT clevis_tmp_owner TO CURRENT_USER")  # a non-superuser creator cannot SET ROLE without it
    owner.execute("SET LOCAL ROLE clevis_tmp_owner")
    provision_db_roles._provision(owner, "clevis_tmp_role", "pw", {}, [], [])
    assert owner.execute("SELECT rolcanlogin FROM pg_roles WHERE rolname = 'clevis_tmp_role'").fetchone()[0]


def test_a_role_that_bypasses_rls_is_refused(owner):
    if not owner.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user").fetchone()[0]:
        pytest.skip("only a superuser can create a BYPASSRLS role")
    owner.execute("CREATE ROLE clevis_tmp_role BYPASSRLS")
    with pytest.raises(RuntimeError, match="BYPASSRLS"):
        provision_db_roles._provision(owner, "clevis_tmp_role", "pw", {}, [], [])


def test_provisioning_does_not_depend_on_public_badge_scan(owner):
    # Databases that recorded 0103 before it was renumbered never had it, so 0124 drops it everywhere.
    assert owner.execute("SELECT to_regprocedure('public_badge_scan(text)')").fetchone()[0] is None
    assert "public_badge_scan(text)" not in provision_db_roles.API_FUNCTIONS
