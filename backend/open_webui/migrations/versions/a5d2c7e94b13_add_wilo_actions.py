"""Remember what people let a chat do in V3.

Revision ID: a5d2c7e94b13
Revises: d8f30b6a17c4
"""

import sqlalchemy as sa
from alembic import op

revision = 'a5d2c7e94b13'
down_revision = 'd8f30b6a17c4'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'wilo_action',
        sa.Column('id', sa.Text(), primary_key=True),
        sa.Column('user_id', sa.Text(), nullable=False),
        sa.Column('tool', sa.Text(), nullable=False),
        sa.Column('arguments', sa.JSON(), nullable=False),
        sa.Column('status', sa.Text(), nullable=False),
        sa.Column('at', sa.BigInteger(), nullable=False),
    )
    op.create_index('ix_wilo_action_user_id', 'wilo_action', ['user_id'])


def downgrade():
    op.drop_table('wilo_action')
