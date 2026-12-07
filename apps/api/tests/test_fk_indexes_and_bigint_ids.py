"""Migrations 0098/0099: the foreign-key/tenant lookup indexes exist, and GitHub ids above int4 fit."""

from sqlalchemy import text

from src.core.db import User

# Above 2**31 - 1, the largest value an integer column holds.
_BIG_GITHUB_ID = 3_000_000_000

_EXPECTED_INDEXES = {
    "ix_memberships_user_id": ("memberships", "(user_id)"),
    "ix_invitations_tenant_id": ("invitations", "(tenant_id)"),
    "ix_github_installations_tenant_id": ("github_installations", "(tenant_id)"),
    "ix_api_tokens_created_by_user_id": ("api_tokens", "(created_by_user_id)"),
    "ix_revoked_tokens_user_id": ("revoked_tokens", "(user_id)"),
    "ix_scan_results_scanned_by_user_id": ("scan_results", "(scanned_by_user_id)"),
}


def test_the_lookup_indexes_exist_on_the_expected_columns(db):
    rows = db.execute(
        text(
            "SELECT indexname, tablename, indexdef FROM pg_indexes WHERE indexname = ANY(:names)"
        ),
        {"names": list(_EXPECTED_INDEXES)},
    ).fetchall()
    found = {row.indexname: row for row in rows}

    assert set(found) == set(_EXPECTED_INDEXES)
    for name, (table, columns) in _EXPECTED_INDEXES.items():
        assert found[name].tablename == table
        assert columns in found[name].indexdef, found[name].indexdef
        assert not found[name].indexdef.upper().startswith("CREATE UNIQUE")


def test_github_id_columns_are_bigint(db):
    rows = db.execute(
        text(
            "SELECT table_name, column_name, data_type FROM information_schema.columns "
            "WHERE table_schema = 'public' AND (table_name, column_name) IN "
            "(('github_installations', 'installation_id'), ('users', 'github_user_id'), "
            "('webhook_deliveries', 'installation_id'))"
        )
    ).fetchall()

    assert {(r.table_name, r.column_name): r.data_type for r in rows} == {
        ("github_installations", "installation_id"): "bigint",
        ("users", "github_user_id"): "bigint",
        ("webhook_deliveries", "installation_id"): "bigint",
    }


def test_a_github_user_id_above_int4_can_be_stored(db):
    user = User(
        email="bigint-github-id@test.local",
        name=None,
        password_hash=None,
        github_user_id=_BIG_GITHUB_ID,
    )
    db.add(user)
    db.flush()

    stored = db.execute(
        text("SELECT github_user_id FROM users WHERE id = :id"), {"id": user.id}
    ).scalar_one()
    assert stored == _BIG_GITHUB_ID


def test_resolve_installation_tenant_id_accepts_an_id_above_int4(db):
    # With the old integer signature this failed with "function ... does not exist" for a bigint argument.
    resolved = db.execute(
        text("SELECT resolve_installation_tenant_id(:iid)"), {"iid": _BIG_GITHUB_ID}
    ).scalar_one()

    assert resolved is None
