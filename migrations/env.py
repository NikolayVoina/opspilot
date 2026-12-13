from alembic import context
from sqlalchemy import create_engine

import app.approvals  # noqa: F401 - adds its table to `metadata`
from app.incidents import database_url, metadata

engine = create_engine(database_url().replace("+aiosqlite", ""))
with engine.connect() as connection:
    context.configure(
        connection=connection,
        target_metadata=metadata,
        # LangGraph keeps its own tables in the same database.
        include_name=lambda name, kind, parents: kind != "table" or name in metadata.tables,
    )
    with context.begin_transaction():
        context.run_migrations()
