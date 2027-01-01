"""Keep native notification destinations on the server, not on lock screens or at FCM."""

import sqlalchemy as sa
from alembic import op

revision = 'b1e4f79901cc'
down_revision = 'e4a9d3c12f86'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('wilo_push_event', sa.Column('occurrence', sa.String(32)))
    op.add_column('wilo_push_event', sa.Column('destination', sa.JSON()))
    op.create_index('idx_wilo_push_occurrence', 'wilo_push_event', ['occurrence'], unique=True)


def downgrade():
    op.drop_index('idx_wilo_push_occurrence', table_name='wilo_push_event')
    op.drop_column('wilo_push_event', 'destination')
    op.drop_column('wilo_push_event', 'occurrence')
