"""Create the catalog tables.

Revision ID: 0001
Revises:
Create Date: 2026-12-17
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Trigram indexes make LIKE '%word%' keyword search use an index.
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    op.create_table(
        "parts",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("position", sa.Integer, nullable=False),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("manufacturer", sa.Text, nullable=False),
        sa.Column("category", sa.Text, nullable=False),
        sa.Column("price_usd", sa.Float, nullable=False),
        sa.Column("logic_level", sa.Text, nullable=False),
        sa.Column("search_text", sa.Text, nullable=False),
        sa.Column("data", JSONB, nullable=False),
    )
    op.create_index("ix_parts_price", "parts", ["price_usd", "position"])
    op.create_index("ix_parts_category_price", "parts", ["category", "price_usd", "position"])
    op.create_index(
        "ix_parts_search_trgm",
        "parts",
        ["search_text"],
        postgresql_using="gin",
        postgresql_ops={"search_text": "gin_trgm_ops"},
    )
    op.create_table(
        "part_interfaces",
        sa.Column(
            "part_id",
            sa.Text,
            sa.ForeignKey("parts.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("direction", sa.Text, primary_key=True),
        sa.Column("type", sa.Text, primary_key=True),
        sa.Column("count", sa.Integer, nullable=False),
    )
    op.create_index(
        "ix_part_interfaces_lookup", "part_interfaces", ["direction", "type", "part_id"]
    )


def downgrade() -> None:
    op.drop_table("part_interfaces")
    op.drop_table("parts")
