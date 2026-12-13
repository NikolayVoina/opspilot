"""Incidents belong to the API-key client that asked"""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"


def upgrade() -> None:
    op.add_column(
        "incidents",
        sa.Column("client", sa.Text(), nullable=False, server_default=""),
    )
    op.create_index(
        "incidents_by_client",
        "incidents",
        ["client", sa.text("created_at DESC"), sa.text("id DESC")],
    )


def downgrade() -> None:
    op.drop_index("incidents_by_client", table_name="incidents")
    op.drop_column("incidents", "client")
