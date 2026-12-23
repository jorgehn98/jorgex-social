from alembic import context
from sqlalchemy import create_engine, event, pool

import jorgex_social.access.models  # noqa: F401  (registers tables on the metadata)
import jorgex_social.account.models  # noqa: F401
import jorgex_social.oauth.models  # noqa: F401
import jorgex_social.publishing.models  # noqa: F401
import jorgex_social.remote_mcp.models  # noqa: F401
import jorgex_social.replies.models  # noqa: F401
import jorgex_social.stats.models  # noqa: F401
from jorgex_social.db import Base

config = context.config
target_metadata = Base.metadata


def run_migrations_online() -> None:
    # Each migration is one transaction, its revision included: killed or failed at any point, the
    # database is still at the previous revision and `migrate` can run again. Left to itself,
    # pysqlite only begins before the first row written, and the DDL until then commits as it goes;
    # so BEGIN is ours, as in db.py.
    # Foreign keys stay off, SQLite's default: batch mode drops tables that others reference.
    engine = create_engine(
        config.get_main_option("sqlalchemy.url"),
        poolclass=pool.NullPool,
        connect_args={"timeout": 30, "isolation_level": None},
    )

    @event.listens_for(engine, "begin")
    def _on_begin(connection) -> None:
        connection.exec_driver_sql("BEGIN IMMEDIATE")

    with engine.connect() as connection:
        # SQLite cannot alter most columns in place; batch mode recreates the table instead.
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            render_as_batch=True,
            transactional_ddl=True,
            transaction_per_migration=True,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    raise SystemExit("offline migrations are not supported")
run_migrations_online()
