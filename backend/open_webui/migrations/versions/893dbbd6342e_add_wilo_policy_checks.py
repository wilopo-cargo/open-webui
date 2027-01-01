"""Record bounded Wilo policy checks and employee-approved questions for policy owners."""

import sqlalchemy as sa
from alembic import op

revision = '893dbbd6342e'
down_revision = '4111b0058e14'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'wilo_policy_check',
        sa.Column('id', sa.Text(), primary_key=True),
        sa.Column('user_id', sa.Text(), nullable=False),
        sa.Column('question_id', sa.Text(), nullable=False),
        sa.Column('answer_id', sa.Text(), nullable=False),
        sa.Column('asked_at', sa.BigInteger(), nullable=False),
        sa.Column('next_check_at', sa.BigInteger()),
        sa.Column('attempts', sa.Integer(), nullable=False),
        sa.Column('question_key', sa.Text(), nullable=False),
        sa.Column('scope_key', sa.Text(), nullable=False),
        sa.Column('statistics', sa.Boolean(), nullable=False),
        sa.Column('verdict', sa.Text()),
        sa.Column('clause', sa.Integer()),
        sa.Column('category', sa.Text()),
        sa.Column('topic', sa.Text()),
        sa.Column('gap_id', sa.Text()),
        sa.Column('collection_id', sa.Text()),
        sa.Column('owner_id', sa.Text()),
        sa.Column('shared_question', sa.Text()),
        sa.Column('shared_count', sa.Integer()),
        sa.UniqueConstraint('user_id', 'question_id', name='uq_wilo_policy_question'),
    )
    op.create_index('idx_wilo_policy_due', 'wilo_policy_check', ['next_check_at'])
    op.create_index('idx_wilo_policy_time', 'wilo_policy_check', ['asked_at'])
    op.create_index('idx_wilo_policy_owner', 'wilo_policy_check', ['owner_id', 'collection_id', 'asked_at'])
    op.create_index('idx_wilo_policy_gap', 'wilo_policy_check', ['gap_id'])


def downgrade():
    op.drop_table('wilo_policy_check')
