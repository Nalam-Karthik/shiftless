"""Shared body of migrations/env.py and migrations_unsafe/env.py."""

from alembic import context
from sqlalchemy import create_engine

from shiftless.settings import get_settings


def run() -> None:
    config = context.config
    url = config.get_main_option("sqlalchemy.url") or get_settings().database_url
    if context.is_offline_mode():
        context.configure(url=url, literal_binds=True)
        with context.begin_transaction():
            context.run_migrations()
        return
    engine = create_engine(url)
    with engine.connect() as connection:
        # Each revision commits on its own: a failure in revision 4 doesn't roll back 1-3, and a
        # lock taken by an early revision isn't held while later ones run.
        context.configure(connection=connection, transaction_per_migration=True)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()
