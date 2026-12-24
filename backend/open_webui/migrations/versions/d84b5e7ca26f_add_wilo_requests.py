"""Keep each employee's own V3 requests for Wilo.

Revision ID: d84b5e7ca26f
Revises: c73a4d6b915e
"""

import sqlalchemy as sa
from alembic import op

revision = 'd84b5e7ca26f'
down_revision = 'c73a4d6b915e'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'wilo_employee',
        sa.Column('user_id', sa.Text(), primary_key=True),
        sa.Column('erp_employee_id', sa.Text(), nullable=True, unique=True),
        sa.Column('started_at', sa.BigInteger(), nullable=True),
        sa.Column('checked_at', sa.BigInteger(), nullable=True),
        sa.Column('refused_at', sa.BigInteger(), nullable=True),
        sa.Column('next_check_at', sa.BigInteger(), nullable=False),
    )
    op.create_table(
        'wilo_item',
        sa.Column('id', sa.Text(), primary_key=True),
        sa.Column('user_id', sa.Text(), nullable=False),
        sa.Column('source_key', sa.Text(), nullable=False),
        sa.Column('title', sa.Text(), nullable=False),
        sa.Column('data', sa.JSON(), nullable=False),
        sa.Column('status', sa.Text(), nullable=False),
        sa.Column('started_at', sa.BigInteger(), nullable=False),
        sa.Column('done_at', sa.BigInteger(), nullable=True),
        sa.Column('first_seen_at', sa.BigInteger(), nullable=False),
        sa.Column('last_seen_at', sa.BigInteger(), nullable=False),
        sa.UniqueConstraint('user_id', 'source_key', name='uq_wilo_item_source'),
    )


def downgrade():
    op.drop_table('wilo_item')
    op.drop_table('wilo_employee')
