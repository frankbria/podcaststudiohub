"""Record what a generation billed, so a run that fails afterwards is refunded

The worker bills a generation's audio minutes as soon as the audio exists,
before it is uploaded. When the upload (or the composition before it) then
fails for good, the episode ends ``failed`` with nothing to play, and the
customer should not pay for it. Refunding needs to know what was billed and
in which period:

- episodes.billed_minutes: allowance minutes the current run billed; cleared
  when it is refunded and when a new run starts.
- episodes.billed_period_start: the billing_usage period they were added to.
- episodes.billed_run_id: the generation task that billed them. A failure
  callback refunds only its own run, so a late or redelivered callback from
  an earlier run can never refund a newer one.

All three are nullable and additive, so the upgrade is safe on a live table.

Revision ID: 023
Revises: 022
Create Date: 2026-12-07 00:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '023'
down_revision: Union[str, None] = '022'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('episodes', sa.Column('billed_minutes', sa.Integer(), nullable=True))
    op.add_column('episodes', sa.Column('billed_period_start', sa.Date(), nullable=True))
    op.add_column('episodes', sa.Column('billed_run_id', sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column('episodes', 'billed_run_id')
    op.drop_column('episodes', 'billed_period_start')
    op.drop_column('episodes', 'billed_minutes')
