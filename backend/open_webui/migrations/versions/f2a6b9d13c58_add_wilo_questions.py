"""Questions between two colleagues.

Revision ID: f2a6b9d13c58
Revises: a5d2c7e94b13
"""

import sqlalchemy as sa
from alembic import op

revision = 'f2a6b9d13c58'
down_revision = 'a5d2c7e94b13'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'wilo_question',
        sa.Column('id', sa.Text(), primary_key=True),
        sa.Column('author_id', sa.Text(), nullable=False),
        sa.Column('to_user_id', sa.Text(), nullable=False),
        sa.Column('text', sa.Text(), nullable=False),
        sa.Column('asked_at', sa.BigInteger(), nullable=False),
        sa.Column('answer', sa.Text(), nullable=True),
        sa.Column('answered_at', sa.BigInteger(), nullable=True),
    )
    op.create_index('ix_wilo_question_author_id', 'wilo_question', ['author_id'])
    op.create_index('ix_wilo_question_to_user_id', 'wilo_question', ['to_user_id'])


def downgrade():
    op.drop_table('wilo_question')
