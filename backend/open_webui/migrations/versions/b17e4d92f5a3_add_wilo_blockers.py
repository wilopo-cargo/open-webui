"""Keep the blockers people share with their leader in Wilo, and which requests a leader takes out of the score.

Revision ID: b17e4d92f5a3
Revises: a93f6c1e8d47
"""

import sqlalchemy as sa
from alembic import op

revision = 'b17e4d92f5a3'
down_revision = 'a93f6c1e8d47'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'wilo_blocker',
        sa.Column('id', sa.Text(), primary_key=True),
        sa.Column('author_id', sa.Text(), nullable=False),
        sa.Column('item_id', sa.Text(), nullable=True),
        sa.Column('reason', sa.Text(), nullable=False),
        sa.Column('text', sa.Text(), nullable=False),
        sa.Column('status', sa.Text(), nullable=False),
        sa.Column('shared_at', sa.BigInteger(), nullable=False),
        sa.Column('answered_by', sa.Text(), nullable=True),
        sa.Column('answered_at', sa.BigInteger(), nullable=True),
        sa.Column('why', sa.Text(), nullable=True),
        sa.Column('ended_at', sa.BigInteger(), nullable=True),
    )
    op.create_index(
        'uq_wilo_blocker_open',
        'wilo_blocker',
        ['item_id'],
        unique=True,
        sqlite_where=sa.text('ended_at IS NULL'),
        postgresql_where=sa.text('ended_at IS NULL'),
    )
    op.add_column('wilo_item', sa.Column('excluded_by', sa.Text(), nullable=True))
    op.add_column('wilo_item', sa.Column('excluded_why', sa.Text(), nullable=True))


def downgrade():
    op.drop_column('wilo_item', 'excluded_why')
    op.drop_column('wilo_item', 'excluded_by')
    op.drop_table('wilo_blocker')
