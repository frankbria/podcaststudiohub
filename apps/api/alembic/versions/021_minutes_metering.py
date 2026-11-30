"""Meter generation in audio minutes (pricing review, 2026-11-30)

Plans are now sold in audio minutes rather than episodes, because what an
episode costs scales with its length and voice provider:

- billing_usage.minutes_used: allowance minutes billed in the period. A
  premium-voice minute counts as several (src/utils/pricing.py).
- episodes.reserved_minutes: the estimate held while a generation runs. The
  quota check counts it for episodes still in flight, so concurrent starts
  cannot overrun a plan; the worker clears it when it bills the real length,
  and a failed run simply stops counting.

Both columns are additive with defaults, so the upgrade is safe on a live
table and a rerun is a no-op.

Revision ID: 021
Revises: 020
Create Date: 2026-11-30 00:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '021'
down_revision: Union[str, None] = '020'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'billing_usage',
        sa.Column('minutes_used', sa.Integer(), nullable=False, server_default='0'),
    )
    op.add_column(
        'episodes',
        sa.Column('reserved_minutes', sa.Integer(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column('episodes', 'reserved_minutes')
    op.drop_column('billing_usage', 'minutes_used')
