"""#1395: the Membership model declares the CHECK that migrations 0047/0101 create, so a schema built from the
models alone (`create_all`) cannot hold a source the membership logic does not understand."""

from src.core.db import Membership


def test_the_model_declares_the_source_check_with_the_values_the_database_allows():
    checks = {c.name: str(c.sqltext) for c in Membership.__table__.constraints if c.name == "ck_memberships_source"}
    assert checks == {"ck_memberships_source": "source IN ('github', 'invite', 'pat')"}
