"""Let the head of one division ask another division for help in Wilo.

Revision ID: f2a91d6c4e08
Revises: e5c08a7b36d1
"""

import sqlalchemy as sa
from alembic import op

revision = 'f2a91d6c4e08'
down_revision = 'e5c08a7b36d1'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('wilo_blocker', sa.Column('to_team', sa.Text(), nullable=True))


def downgrade():
    # Without this column they would look like blockers for the author's own leader.
    op.execute('DELETE FROM wilo_blocker WHERE to_team IS NOT NULL')
    op.drop_column('wilo_blocker', 'to_team')
