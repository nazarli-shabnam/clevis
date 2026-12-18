"""env.py must give each migration its own transaction (#1394): 0074's `SET LOCAL lock_timeout = '5s'` would
otherwise stay in force for every later migration of the same `alembic upgrade`."""

from pathlib import Path

ENV = Path(__file__).resolve().parents[1] / "alembic" / "env.py"


def test_each_migration_runs_in_its_own_transaction():
    assert "transaction_per_migration=True" in ENV.read_text(encoding="utf-8")
