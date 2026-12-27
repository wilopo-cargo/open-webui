"""Remember who waits for an answer in each WhatsApp connection.

Revision ID: c2f7a90d5e61
Revises: b7c3e1f58a26
"""

import sqlalchemy as sa
from alembic import op

revision = 'c2f7a90d5e61'
down_revision = 'b7c3e1f58a26'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'wilo_channel',
        sa.Column('id', sa.Text(), primary_key=True),
        sa.Column('next_read_at', sa.BigInteger(), nullable=False),
        sa.Column('state', sa.JSON(), nullable=False),
    )


def downgrade():
    op.drop_table('wilo_channel')
