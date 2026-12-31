"""Add native notification registrations and delivery deduplication."""

import sqlalchemy as sa
from alembic import op

revision = 'e4a9d3c12f86'
down_revision = 'd3a8c2b01f75'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'wilo_push_device',
        sa.Column('session_id', sa.Text(), sa.ForeignKey('auth_session.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('user_id', sa.String(), sa.ForeignKey('user.id', ondelete='CASCADE'), nullable=False),
        sa.Column('session_stamp', sa.Text(), nullable=True),
        sa.Column('token', sa.Text(), nullable=True, unique=True),
        sa.Column('binding_token', sa.Text(), nullable=False, unique=True),
        sa.Column('updated_at', sa.BigInteger(), nullable=False),
    )
    op.create_index('idx_wilo_push_device_user', 'wilo_push_device', ['user_id'])
    op.create_table(
        'wilo_push_event',
        sa.Column('user_id', sa.String(), sa.ForeignKey('user.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('event_hash', sa.Text(), primary_key=True),
        sa.Column('sent_at', sa.BigInteger(), nullable=False),
    )
    op.create_index('idx_wilo_push_event_sent', 'wilo_push_event', ['sent_at'])
    if op.get_bind().dialect.name == 'sqlite':
        # SQLite connections do not enable foreign_keys in this application.
        op.execute(
            'CREATE TRIGGER wilo_push_session_deleted AFTER DELETE ON auth_session '
            'BEGIN DELETE FROM wilo_push_device WHERE session_id = OLD.id; END'
        )


def downgrade():
    if op.get_bind().dialect.name == 'sqlite':
        op.execute('DROP TRIGGER wilo_push_session_deleted')
    op.drop_table('wilo_push_event')
    op.drop_table('wilo_push_device')
