from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool, text

from src.core.config import settings
from src.core.db import Base  # noqa: F401 — imports models, registers metadata

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata

# Every API replica runs `alembic upgrade head` from entrypoint.sh on start. Without a lock two replicas
# starting together both see the same pending revisions and race on the DDL (duplicate objects, or one
# failing halfway). A session-level advisory lock makes the second wait until the first has committed, after
# which it finds nothing left to do. Released explicitly below, and by Postgres if the connection dies.
_MIGRATION_LOCK_SQL = "hashtext('clevis:alembic-migrations')"


def run_migrations_offline() -> None:
    context.configure(
        url=settings.database_url.get_secret_value(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    configuration = config.get_section(config.config_ini_section, {})
    configuration["sqlalchemy.url"] = settings.database_url.get_secret_value()
    connectable = engine_from_config(
        configuration,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        use_lock = connection.dialect.name == "postgresql"
        if use_lock:
            connection.execute(text(f"SELECT pg_advisory_lock({_MIGRATION_LOCK_SQL})"))
            # End the implicit transaction the SELECT opened, so Alembic's own transaction below is the one
            # that commits the migrations. The session-level lock outlives it.
            connection.commit()
        try:
            # One transaction per migration, not one for the whole upgrade: 0074 runs `SET LOCAL lock_timeout = '5s'`, which
            # in a shared transaction stayed in force for every later migration of the same `upgrade` (#1394). Each
            # migration still commits atomically; a failure now leaves the earlier ones applied, and the next run resumes.
            context.configure(
                connection=connection,
                target_metadata=target_metadata,
                compare_server_default=True,
                transaction_per_migration=True,
            )
            with context.begin_transaction():
                context.run_migrations()
        finally:
            if use_lock:
                connection.rollback()
                connection.execute(text(f"SELECT pg_advisory_unlock({_MIGRATION_LOCK_SQL})"))
                connection.commit()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
