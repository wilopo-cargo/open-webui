"""Remember the browsers in which someone wants a notification from Wilo.

Revision ID: d8f30b6a17c4
Revises: b41d7c9e5f02
"""

import sqlalchemy as sa
from alembic import op

revision = 'd8f30b6a17c4'
down_revision = 'b41d7c9e5f02'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'wilo_device',
        sa.Column('id', sa.Text(), primary_key=True),
        sa.Column('user_id', sa.Text(), nullable=False),
        sa.Column('endpoint', sa.Text(), nullable=False, unique=True),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
    )


def downgrade():
    op.drop_table('wilo_device')
