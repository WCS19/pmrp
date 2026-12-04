"""Add storage for verified position carrying cost under ADR-0005.

Revision ID: 0023_position_carrying_cost
Revises: 0022_risk_input_snapshots

This additive migration leaves legacy cost unknown. It performs no backfill.
Downgrading drops the column and is safe only before verified costs are stored.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0023_position_carrying_cost"
down_revision: str | None = "0022_risk_input_snapshots"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMA = "pmrp_portfolio"
TABLE = "positions"
COLUMN = "carrying_cost_amount"
CHECK = "ck_positions__carrying_cost_state"


def upgrade() -> None:
    op.add_column(TABLE, sa.Column(COLUMN, sa.Numeric(38, 18), nullable=True), schema=SCHEMA)
    op.create_check_constraint(
        op.f(CHECK),
        TABLE,
        "carrying_cost_amount IS NULL OR ("
        "carrying_cost_amount >= 0 AND carrying_cost_amount <> 'NaN'::numeric AND ("
        "(quantity = 0 AND carrying_cost_amount = 0 AND average_entry_price IS NULL) OR "
        "(quantity <> 0 AND average_entry_price IS NOT NULL)))",
        schema=SCHEMA,
    )


def downgrade() -> None:
    op.drop_constraint(op.f(CHECK), TABLE, type_="check", schema=SCHEMA)
    op.drop_column(TABLE, COLUMN, schema=SCHEMA)
