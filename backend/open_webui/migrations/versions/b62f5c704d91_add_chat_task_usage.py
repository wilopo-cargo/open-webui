"""Record background model usage for saved chats.

Revision ID: b62f5c704d91
Revises: 3b7e1c9a5f20
"""

import sqlalchemy as sa
from alembic import op

revision = 'b62f5c704d91'
down_revision = '3b7e1c9a5f20'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Existing chats have no record of earlier tasks. Do not backfill zeros.
    op.add_column('chat', sa.Column('tracks_task_usage', sa.Boolean(), nullable=True))
    op.create_table(
        'chat_task_usage',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('chat_id', sa.Text(), sa.ForeignKey('chat.id', ondelete='CASCADE'), nullable=False),
        sa.Column('model_id', sa.Text(), nullable=True),
        sa.Column('task', sa.Text(), nullable=False),
        sa.Column('usage', sa.JSON(), nullable=True),
    )
    op.create_index('ix_chat_task_usage_chat_id', 'chat_task_usage', ['chat_id'])


def downgrade() -> None:
    op.drop_table('chat_task_usage')
    op.drop_column('chat', 'tracks_task_usage')
