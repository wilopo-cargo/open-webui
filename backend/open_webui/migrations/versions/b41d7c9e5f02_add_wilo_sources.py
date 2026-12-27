"""Remember which work items Wilo already mentioned, and whether people said they are right.

Revision ID: b41d7c9e5f02
Revises: c6e19f4b2a83
"""

import sqlalchemy as sa
from alembic import op

revision = 'b41d7c9e5f02'
down_revision = 'c6e19f4b2a83'
branch_labels = None
depends_on = None

COLUMNS = (('told_at', sa.BigInteger), ('verdict', sa.Text), ('verdict_why', sa.Text), ('verdict_at', sa.BigInteger))


def upgrade():
    for name, kind in COLUMNS:
        op.add_column('wilo_item', sa.Column(name, kind(), nullable=True))


def downgrade():
    for name, _ in reversed(COLUMNS):
        op.drop_column('wilo_item', name)
