"""Schedule the owner's Wilo brief only after explicit opt-in."""

import sqlalchemy as sa
from alembic import op

revision = 'c73a4d6b915e'
down_revision = 'b62f5c704d91'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('chat', sa.Column('wilo_next_brief_at', sa.BigInteger(), nullable=True))
    positive = sa.text('wilo_next_brief_at > 0')
    op.create_index(
        'ix_chat_wilo_next_brief_at', 'chat', ['wilo_next_brief_at'], sqlite_where=positive, postgresql_where=positive
    )


def downgrade():
    op.drop_index('ix_chat_wilo_next_brief_at', table_name='chat')
    op.drop_column('chat', 'wilo_next_brief_at')
