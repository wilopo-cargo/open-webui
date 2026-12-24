"""Keep targets for a number that V3 or a sheet holds, and which company target a team's target helps.

Revision ID: c6e19f4b2a83
Revises: f2a91d6c4e08
"""

import sqlalchemy as sa
from alembic import op

revision = 'c6e19f4b2a83'
down_revision = 'f2a91d6c4e08'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'wilo_number',
        sa.Column('id', sa.Text(), primary_key=True),
        sa.Column('team_id', sa.Text(), nullable=False),
        sa.Column('name', sa.Text(), nullable=False),
        sa.Column('source', sa.JSON(), nullable=False),
        sa.Column('unit', sa.Text(), nullable=False),
        sa.Column('at_least', sa.Boolean(), nullable=False),
        sa.Column('goal', sa.Text(), nullable=False),
        sa.Column('period', sa.Text(), nullable=False),
        sa.Column('helps', sa.Text(), nullable=True),
        sa.Column('starts_on', sa.Text(), nullable=False),
        sa.Column('ends_on', sa.Text(), nullable=True),
        sa.Column('set_by', sa.Text(), nullable=False),
        sa.Column('set_at', sa.BigInteger(), nullable=False),
        sa.Column('confirmed_by', sa.Text(), nullable=True),
        sa.Column('confirmed_at', sa.BigInteger(), nullable=True),
        sa.Column('readings', sa.JSON(), nullable=False),
        sa.Column('partial', sa.Boolean(), nullable=False),
        sa.Column('read_at', sa.BigInteger(), nullable=True),
        sa.Column('next_read_at', sa.BigInteger(), nullable=False),
        sa.Column('problem', sa.Text(), nullable=True),
    )
    op.add_column('wilo_target', sa.Column('helps', sa.Text(), nullable=True))


def downgrade():
    op.drop_column('wilo_target', 'helps')
    op.drop_table('wilo_number')
