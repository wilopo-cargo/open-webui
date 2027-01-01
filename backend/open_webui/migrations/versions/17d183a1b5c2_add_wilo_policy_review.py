"""Store Wilo policy findings and owner-reviewed amendments.

Revision ID: 17d183a1b5c2
Revises: f5ba6ac03e91
"""

import sqlalchemy as sa
from alembic import op

revision = '17d183a1b5c2'
down_revision = 'f5ba6ac03e91'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('wilo_knowledge_revision', sa.Column('anchor_revision_id', sa.Text()))
    op.add_column('wilo_knowledge_revision', sa.Column('next_policy_review_at', sa.BigInteger(), server_default='0', nullable=False))
    op.add_column('wilo_knowledge_revision', sa.Column('policy_review_cursor', sa.JSON()))
    op.add_column('wilo_knowledge_revision', sa.Column('policy_notified_at', sa.BigInteger()))
    op.create_index('ix_wilo_knowledge_revision_due', 'wilo_knowledge_revision', ['status', 'next_policy_review_at'])
    op.create_table(
        'wilo_policy_review',
        sa.Column('id', sa.Text(), primary_key=True),
        sa.Column('revision_id', sa.Text(), sa.ForeignKey('wilo_knowledge_revision.id', ondelete='CASCADE'), nullable=False),
        sa.Column('evidence_revision_id', sa.Text()),
        sa.Column('tip_id', sa.Text()),
        sa.Column('tip_team_id', sa.Text()),
        sa.Column('tip_text', sa.Text()),
        sa.Column('requested_by', sa.Text()),
        sa.Column('kind', sa.Text(), nullable=False),
        sa.Column('status', sa.Text(), nullable=False),
        sa.Column('summary', sa.Text(), nullable=False),
        sa.Column('citations', sa.JSON(), nullable=False),
        sa.Column('effective_date', sa.Text()),
        sa.Column('expires_on', sa.Text()),
        sa.Column('before', sa.Text()),
        sa.Column('after', sa.Text()),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
        sa.Column('next_check_at', sa.BigInteger()),
        sa.Column('scan_offset', sa.Integer(), server_default='0', nullable=False),
        sa.Column('decided_at', sa.BigInteger()),
        sa.Column('decided_by', sa.Text()),
        sa.Column('reason', sa.Text()),
        sa.Column('replacement_revision_id', sa.Text()),
    )
    op.create_index('ix_wilo_policy_review_revision', 'wilo_policy_review', ['revision_id', 'status', 'created_at'])
    op.create_index('ix_wilo_policy_review_due', 'wilo_policy_review', ['next_check_at'])
    op.create_index('ix_wilo_policy_review_replacement', 'wilo_policy_review', ['replacement_revision_id'])


def downgrade():
    # The older retrieval code must not re-approve an amendment as an ingested file.
    op.execute(sa.text('DELETE FROM wilo_knowledge_term WHERE revision_id IN ('
                       'SELECT id FROM wilo_knowledge_revision WHERE anchor_revision_id IS NOT NULL)'))
    op.drop_table('wilo_policy_review')
    op.execute(sa.text('DELETE FROM wilo_knowledge_revision WHERE anchor_revision_id IS NOT NULL'))
    op.drop_index('ix_wilo_knowledge_revision_due', table_name='wilo_knowledge_revision')
    op.drop_column('wilo_knowledge_revision', 'policy_notified_at')
    op.drop_column('wilo_knowledge_revision', 'policy_review_cursor')
    op.drop_column('wilo_knowledge_revision', 'next_policy_review_at')
    op.drop_column('wilo_knowledge_revision', 'anchor_revision_id')
