"""Alembic environment: URL comes from RCP_DATABASE_URL (rcp.config)."""

import re
from logging.config import fileConfig

from sqlalchemy import engine_from_config, pool

import rcp.models  # noqa: F401  (registers tables)
from alembic import context
from rcp.config import get_settings
from rcp.db import Base

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)
config.set_main_option("sqlalchemy.url", get_settings().database_url)
target_metadata = Base.metadata

# Daily partitions of logs/spans are created and dropped at runtime by rcp/partitions.py, so they are
# not part of the declared schema and must not appear as drift in `alembic check` / autogenerate.
_RUNTIME_PARTITION = re.compile(r"^(logs|spans)_(p\d{8}|default)(_.*)?$")


def include_object(obj, name, type_, reflected, compare_to):
    if type_ == "table" and name and _RUNTIME_PARTITION.match(name):
        return False
    table = getattr(obj, "table", None)
    return not (type_ == "index" and table is not None and _RUNTIME_PARTITION.match(table.name))


def run_migrations_offline() -> None:
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        compare_type=True,
        include_object=include_object,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}), prefix="sqlalchemy.", poolclass=pool.NullPool
    )
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
            include_object=include_object,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
