"""The startup error naming tables the restricted clevis_api role cannot read."""

import logging
from unittest.mock import MagicMock

from src.core import grants_posture
from src.core.db import engine


def _engine(role, missing=()):
    eng = MagicMock()
    conn = eng.connect.return_value.__enter__.return_value
    conn.execute.side_effect = [
        MagicMock(**{"scalar.return_value": role}),
        MagicMock(**{"scalars.return_value": list(missing)}),
    ]
    return eng


def test_missing_grants_are_named_in_one_error(caplog):
    with caplog.at_level(logging.ERROR, logger="src.core.grants_posture"):
        assert grants_posture.warn_if_grants_missing(_engine("clevis_api", ["repo_owners", "cache_size_points"])) is True
    assert "repo_owners, cache_size_points" in caplog.text
    assert "src.cli.provision_db_roles" in caplog.text


def test_a_fully_granted_role_gets_no_error(caplog):
    with caplog.at_level(logging.ERROR, logger="src.core.grants_posture"):
        assert grants_posture.warn_if_grants_missing(_engine("clevis_api")) is False
    assert caplog.text == ""


def test_any_other_role_is_not_checked():
    eng = _engine("clevis")
    assert grants_posture.missing_select_grants(eng) == []
    assert eng.connect.return_value.__enter__.return_value.execute.call_count == 1  # never ran the grants query


def test_an_undeterminable_check_never_raises(caplog):
    broken = MagicMock()
    broken.connect.side_effect = RuntimeError("db down")
    with caplog.at_level(logging.WARNING, logger="src.core.grants_posture"):
        assert grants_posture.warn_if_grants_missing(broken) is False
    assert "could not check" in caplog.text


def test_the_real_connection_can_read_every_mapped_table():
    # Runs as a superuser locally (nothing to check) and as the constrained clevis_api role in CI.
    assert grants_posture.missing_select_grants(engine) == []


def test_provisioning_lists_every_model_table_for_the_api_and_never_the_app_key_for_the_worker():
    from src.cli.provision_db_roles import API_SEQUENCE_TABLES, API_TABLES, WORKER_TABLES
    from src.core.db import Base

    assert set(Base.metadata.tables) <= set(API_TABLES)
    assert {t for t, table in Base.metadata.tables.items() if table.autoincrement_column is not None} <= set(
        API_SEQUENCE_TABLES
    )
    assert "github_app_credentials" not in WORKER_TABLES
