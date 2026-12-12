"""track when a source last listed each market

Revision ID: 7b3e5d2c9a41
Revises: 12c0a110fad2
Create Date: 2026-12-12 01:30:00

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "7b3e5d2c9a41"
down_revision: str | None = "12c0a110fad2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Databases stamped at the baseline may already have been created from the
    # current models (create_all), so add only what is missing.
    inspector = sa.inspect(op.get_bind())
    columns = {column["name"] for column in inspector.get_columns("market")}
    indexes = {index["name"] for index in inspector.get_indexes("market")}
    with op.batch_alter_table("market") as batch:
        if "last_seen_at" not in columns:
            batch.add_column(sa.Column("last_seen_at", sa.DateTime(), nullable=True))
        if "withdrawn" not in columns:
            batch.add_column(
                sa.Column("withdrawn", sa.Boolean(), nullable=False, server_default=sa.false())
            )
        if "ix_market_withdrawn" not in indexes:
            batch.create_index("ix_market_withdrawn", ["withdrawn"])


def downgrade() -> None:
    with op.batch_alter_table("market") as batch:
        batch.drop_index("ix_market_withdrawn")
        batch.drop_column("withdrawn")
        batch.drop_column("last_seen_at")
