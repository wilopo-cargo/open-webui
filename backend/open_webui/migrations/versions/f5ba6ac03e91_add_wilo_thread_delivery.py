"""Keep Wilo thread deliveries across server restarts."""

import sqlalchemy as sa
from alembic import op

revision = 'f5ba6ac03e91'
down_revision = 'b1e4f79901cc'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'wilo_thread_delivery',
        sa.Column('thread_id', sa.String(), sa.ForeignKey('chat.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('after', sa.Text(), primary_key=True),
        sa.Column('user_id', sa.String(), nullable=False),
        sa.Column('started_at', sa.BigInteger(), nullable=False),
        sa.Column('reply_id', sa.Text(), nullable=True),
        sa.Column('posted_status', sa.Text(), nullable=True),
        sa.Column('push_message_id', sa.Text(), nullable=True),
        sa.Column('next_check_at', sa.BigInteger(), nullable=True),
    )
    op.create_index('idx_wilo_thread_delivery_due', 'wilo_thread_delivery', ['next_check_at'])
    if op.get_bind().dialect.name == 'sqlite':
        # SQLite connections do not enable foreign keys in this application.
        op.execute(
            'CREATE TRIGGER wilo_thread_delivery_deleted AFTER DELETE ON chat '
            'BEGIN DELETE FROM wilo_thread_delivery WHERE thread_id = OLD.id; END'
        )


def downgrade():
    if op.get_bind().dialect.name == 'sqlite':
        op.execute('DROP TRIGGER wilo_thread_delivery_deleted')
    op.drop_table('wilo_thread_delivery')
