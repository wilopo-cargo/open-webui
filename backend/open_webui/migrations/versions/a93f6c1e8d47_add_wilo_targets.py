"""Keep the targets that leaders set for their teams in Wilo.

Revision ID: a93f6c1e8d47
Revises: d84b5e7ca26f
"""

import sqlalchemy as sa
from alembic import op

revision = 'a93f6c1e8d47'
down_revision = 'd84b5e7ca26f'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'wilo_target',
        sa.Column('id', sa.Text(), primary_key=True),
        sa.Column('team_id', sa.Text(), nullable=False),
        sa.Column('source', sa.Text(), nullable=False),
        sa.Column('due_days', sa.Integer(), nullable=False),
        sa.Column('goal', sa.Integer(), nullable=True),
        sa.Column('period', sa.Text(), nullable=False),
        sa.Column('starts_on', sa.Text(), nullable=False),
        sa.Column('confirmed_by', sa.Text(), nullable=False),
        sa.Column('confirmed_at', sa.BigInteger(), nullable=False),
    )


def downgrade():
    op.drop_table('wilo_target')
