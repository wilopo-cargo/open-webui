"""Keep voluntary Wilo impact feedback.

Revision ID: 4111b0058e14
Revises: 17d183a1b5c2
"""

import sqlalchemy as sa
from alembic import op

revision = '4111b0058e14'
down_revision = '17d183a1b5c2'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'wilo_impact_feedback',
        sa.Column('id', sa.String(length=36), primary_key=True),
        sa.Column('user_id', sa.Text(), nullable=False),
        sa.Column('kind', sa.Text(), nullable=False),
        sa.Column('source_key', sa.Text(), nullable=False),
        sa.Column('source_id', sa.Text(), nullable=False),
        sa.Column('chat_id', sa.String(), sa.ForeignKey('chat.id', ondelete='CASCADE'), nullable=True),
        sa.Column('tip_version', sa.Text(), nullable=True),
        sa.Column('team_id', sa.Text(), nullable=True),
        sa.Column('division_id', sa.Text(), nullable=True),
        sa.Column('without_minutes', sa.Integer(), nullable=True),
        sa.Column('with_minutes', sa.Integer(), nullable=True),
        sa.Column('verification_minutes', sa.Integer(), nullable=True),
        sa.Column('outcome', sa.Text(), nullable=True),
        sa.Column('recorded_at', sa.BigInteger(), nullable=False),
        sa.Column('revision', sa.Text(), nullable=False),
        sa.UniqueConstraint('user_id', 'kind', 'source_key'),
    )
    op.create_index('ix_wilo_impact_feedback_user_id', 'wilo_impact_feedback', ['user_id'])
    op.create_index('ix_wilo_impact_feedback_chat_id', 'wilo_impact_feedback', ['chat_id'])
    op.create_index('ix_wilo_impact_feedback_recorded_at', 'wilo_impact_feedback', ['recorded_at'])
    op.create_index('wilo_impact_team_recorded_idx', 'wilo_impact_feedback', ['team_id', 'recorded_at'])
    if op.get_bind().dialect.name == 'sqlite':
        # SQLite connections do not enable foreign keys in this application.
        op.execute(
            'CREATE TRIGGER wilo_impact_chat_deleted AFTER DELETE ON chat '
            'BEGIN DELETE FROM wilo_impact_feedback WHERE chat_id = OLD.id; END'
        )


def downgrade():
    if op.get_bind().dialect.name == 'sqlite':
        op.execute('DROP TRIGGER wilo_impact_chat_deleted')
    op.drop_table('wilo_impact_feedback')
