"""Keep the tips people share with their division in Wilo, and the private drafts before that.

Revision ID: e5c08a7b36d1
Revises: b17e4d92f5a3
"""

import sqlalchemy as sa
from alembic import op

revision = 'e5c08a7b36d1'
down_revision = 'b17e4d92f5a3'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'wilo_tip',
        sa.Column('id', sa.Text(), primary_key=True),
        sa.Column('author_id', sa.Text(), nullable=False),
        sa.Column('team_id', sa.Text(), nullable=True),
        sa.Column('text', sa.Text(), nullable=False),
        sa.Column('reason', sa.Text(), nullable=True),
        sa.Column('blocker_id', sa.Text(), nullable=True, unique=True),
        sa.Column('chat_id', sa.Text(), nullable=True),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
        sa.Column('shared_at', sa.BigInteger(), nullable=True),
        sa.Column('checked_by', sa.Text(), nullable=True),
        sa.Column('wrong_by', sa.Text(), nullable=True),
        sa.Column('wrong_why', sa.Text(), nullable=True),
        sa.Column('suggested_at', sa.BigInteger(), nullable=True),
    )


def downgrade():
    op.drop_table('wilo_tip')
