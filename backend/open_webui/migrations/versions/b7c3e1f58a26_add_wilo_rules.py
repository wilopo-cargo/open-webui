"""Let people allow a kind of action in advance.

Revision ID: b7c3e1f58a26
Revises: f2a6b9d13c58
"""

import sqlalchemy as sa
from alembic import op

revision = 'b7c3e1f58a26'
down_revision = 'f2a6b9d13c58'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'wilo_rule',
        sa.Column('id', sa.Text(), primary_key=True),
        sa.Column('user_id', sa.Text(), nullable=False),
        sa.Column('tool', sa.Text(), nullable=False),
        sa.Column('daily_max', sa.Integer(), nullable=False),
        sa.Column('until', sa.Text(), nullable=False),
        sa.UniqueConstraint('user_id', 'tool', name='wilo_rule_user_tool'),
    )
    op.add_column('wilo_action', sa.Column('rule_id', sa.Text(), nullable=True))
    op.add_column('wilo_action', sa.Column('call', sa.Text(), nullable=True))
    op.create_index('wilo_action_call', 'wilo_action', ['call'], unique=True)


def downgrade():
    op.drop_index('wilo_action_call', table_name='wilo_action')
    op.drop_column('wilo_action', 'call')
    op.drop_column('wilo_action', 'rule_id')
    op.drop_table('wilo_rule')
