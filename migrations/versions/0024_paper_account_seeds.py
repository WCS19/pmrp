"""Add durable idempotency records for simulated-account opening funds.

Revision ID: 0024_paper_account_seeds
Revises: 0023_position_carrying_cost
Create Date: 2026-12-14

Lock risk: low; adds an empty table in pmrp_portfolio.
Expected runtime: under one second on PostgreSQL.
Rollback plan: drop only an empty claims table. Once funded, use a forward fix
or restore a consistent database backup; keeping the ledger but dropping the
claims would allow duplicate opening funds.
Backfill plan: not applicable; table starts empty.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0024_paper_account_seeds"
down_revision: str | None = "0023_position_carrying_cost"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMA_NAME = "pmrp_portfolio"
TABLE_NAME = "paper_account_seeds"


def upgrade() -> None:
    """Create the durable opening-funds claim table."""

    op.create_table(
        TABLE_NAME,
        sa.Column("account_id", sa.Text(), nullable=False),
        sa.Column("exchange", sa.Text(), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("opening_amount", sa.Numeric(38, 18), nullable=False),
        sa.Column("seed_hash", sa.String(length=71), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint("opening_amount > 0", name="ck_paper_account_seeds__opening_amount"),
        sa.CheckConstraint("currency ~ '^[A-Z]{3}$'", name="ck_paper_account_seeds__currency"),
        sa.CheckConstraint(
            "seed_hash ~ '^sha256:[0-9a-f]{64}$'", name="ck_paper_account_seeds__seed_hash"
        ),
        sa.PrimaryKeyConstraint("account_id", name="pk_paper_account_seeds"),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["pmrp_core.exchange_accounts.account_id"],
            name="fk_paper_account_seeds__account_id__exchange_accounts",
        ),
        schema=SCHEMA_NAME,
    )


def downgrade() -> None:
    """Drop the table only if no durable opening-funds claims would be lost."""

    op.execute("LOCK TABLE pmrp_portfolio.paper_account_seeds IN ACCESS EXCLUSIVE MODE")
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pmrp_portfolio.paper_account_seeds) THEN
                RAISE EXCEPTION 'cannot downgrade while paper opening-funds claims exist';
            END IF;
        END
        $$;
        """
    )
    op.drop_table(TABLE_NAME, schema=SCHEMA_NAME)
