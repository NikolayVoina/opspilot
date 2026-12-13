"""Finished incidents"""

import sqlalchemy as sa
from alembic import op

revision = "0001"
down_revision = None


def upgrade() -> None:
    op.create_table(
        "incidents",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("description", sa.Text, nullable=False),
        sa.Column("report", sa.JSON, nullable=False),
        sa.Column("archived", sa.Boolean, nullable=False, server_default=sa.false()),
    )
    op.create_index(
        "incidents_newest", "incidents", [sa.text("created_at DESC"), sa.text("id DESC")]
    )
    op.create_index(
        "incidents_not_archived",
        "incidents",
        ["created_at"],
        postgresql_where=sa.text("NOT archived"),
        sqlite_where=sa.text("NOT archived"),
    )


def downgrade() -> None:
    op.drop_table("incidents")
