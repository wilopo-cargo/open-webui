"""Bind Wilo Knowledge collections and keep reviewed policy revisions.

Revision ID: d3a8c2b01f75
Revises: c2f7a90d5e61
"""

import sqlalchemy as sa
from alembic import op

revision = 'd3a8c2b01f75'
down_revision = 'c2f7a90d5e61'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'wilo_knowledge_source',
        sa.Column('collection_id', sa.Text(), sa.ForeignKey('knowledge.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('owner_id', sa.Text(), nullable=False),
        sa.Column('enabled', sa.Boolean(), nullable=False),
        sa.Column('next_scan_at', sa.BigInteger(), nullable=False),
    )
    op.create_index('ix_wilo_knowledge_source_next_scan_at', 'wilo_knowledge_source', ['next_scan_at'])
    op.create_table(
        'wilo_knowledge_revision',
        sa.Column('id', sa.Text(), primary_key=True),
        sa.Column(
            'collection_id', sa.Text(), sa.ForeignKey('wilo_knowledge_source.collection_id', ondelete='CASCADE'),
            nullable=False,
        ),
        sa.Column('owner_id', sa.Text(), nullable=False),
        sa.Column('membership_id', sa.Text(), nullable=False),
        sa.Column('file_id', sa.Text(), nullable=False),
        sa.Column('directory_id', sa.Text()),
        sa.Column('title', sa.Text(), nullable=False),
        sa.Column('policy_key', sa.Text(), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('content_hash', sa.Text(), nullable=False),
        sa.Column('text', sa.Text(), nullable=False),
        sa.Column('status', sa.Text(), nullable=False),
        sa.Column('observed', sa.Boolean(), nullable=False),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
        sa.Column('updated_at', sa.BigInteger(), nullable=False),
        sa.Column('decided_by', sa.Text()),
        sa.Column('decided_at', sa.BigInteger()),
        sa.Column('reason', sa.Text()),
        sa.Column('ended_at', sa.BigInteger()),
        sa.Column('ended_by', sa.Text()),
        sa.Column('end_kind', sa.Text()),
        sa.Column('end_reason', sa.Text()),
        sa.Column('replaces_revision_id', sa.Text()),
        sa.UniqueConstraint('collection_id', 'owner_id', 'policy_key', 'version', name='uq_wilo_knowledge_policy_version'),
    )
    op.create_index('ix_wilo_knowledge_revision_review', 'wilo_knowledge_revision', ['collection_id', 'status', 'created_at'])
    op.create_index('ix_wilo_knowledge_revision_observed', 'wilo_knowledge_revision', ['collection_id', 'membership_id', 'observed'])
    op.create_index('ix_wilo_knowledge_revision_hash', 'wilo_knowledge_revision', ['collection_id', 'content_hash', 'status'])
    op.create_table(
        'wilo_knowledge_term',
        sa.Column('term', sa.Text(), primary_key=True),
        sa.Column('revision_id', sa.Text(), sa.ForeignKey('wilo_knowledge_revision.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('in_title', sa.Boolean(), nullable=False),
        sa.Column('position', sa.Integer()),
    )
    op.create_index('ix_wilo_knowledge_term_revision', 'wilo_knowledge_term', ['revision_id'])


def downgrade():
    op.drop_table('wilo_knowledge_term')
    op.drop_table('wilo_knowledge_revision')
    op.drop_table('wilo_knowledge_source')
