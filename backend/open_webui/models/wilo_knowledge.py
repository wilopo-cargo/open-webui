"""Official Wilo knowledge from explicitly bound, locally ingested Knowledge collections."""

from open_webui.internal.db import Base
from sqlalchemy import JSON, BigInteger, Boolean, Column, ForeignKey, Index, Integer, Text, UniqueConstraint


class WiloKnowledgeSource(Base):
    __tablename__ = 'wilo_knowledge_source'

    collection_id = Column(Text, ForeignKey('knowledge.id', ondelete='CASCADE'), primary_key=True)
    owner_id = Column(Text, nullable=False)
    enabled = Column(Boolean, nullable=False)
    next_scan_at = Column(BigInteger, nullable=False, index=True)


class WiloKnowledgeRevision(Base):
    __tablename__ = 'wilo_knowledge_revision'

    id = Column(Text, primary_key=True)
    collection_id = Column(Text, ForeignKey('wilo_knowledge_source.collection_id', ondelete='CASCADE'), nullable=False)
    owner_id = Column(Text, nullable=False)
    # Keep revision history when the original file or its collection membership is removed.
    membership_id = Column(Text, nullable=False)
    file_id = Column(Text, nullable=False)
    directory_id = Column(Text)
    title = Column(Text, nullable=False)
    policy_key = Column(Text, nullable=False)
    version = Column(Integer, nullable=False)
    content_hash = Column(Text, nullable=False)
    text = Column(Text, nullable=False)
    status = Column(Text, nullable=False)
    observed = Column(Boolean, nullable=False)
    created_at = Column(BigInteger, nullable=False)
    updated_at = Column(BigInteger, nullable=False)
    decided_by = Column(Text)
    decided_at = Column(BigInteger)
    reason = Column(Text)
    ended_at = Column(BigInteger)
    ended_by = Column(Text)
    end_kind = Column(Text)
    end_reason = Column(Text)
    replaces_revision_id = Column(Text)
    # An owner-approved amendment keeps the original ingested file as its immutable source anchor.
    anchor_revision_id = Column(Text)
    next_policy_review_at = Column(BigInteger, nullable=False, server_default='0')
    policy_review_cursor = Column(JSON)
    policy_notified_at = Column(BigInteger)

    __table_args__ = (
        Index('ix_wilo_knowledge_revision_due', 'status', 'next_policy_review_at'),
        UniqueConstraint('collection_id', 'owner_id', 'policy_key', 'version', name='uq_wilo_knowledge_policy_version'),
        Index('ix_wilo_knowledge_revision_review', 'collection_id', 'status', 'created_at'),
        Index('ix_wilo_knowledge_revision_observed', 'collection_id', 'membership_id', 'observed'),
        Index('ix_wilo_knowledge_revision_hash', 'collection_id', 'content_hash', 'status'),
    )


class WiloKnowledgeTerm(Base):
    __tablename__ = 'wilo_knowledge_term'

    term = Column(Text, primary_key=True)
    revision_id = Column(Text, ForeignKey('wilo_knowledge_revision.id', ondelete='CASCADE'), primary_key=True)
    in_title = Column(Boolean, nullable=False)
    position = Column(Integer)

    __table_args__ = (Index('ix_wilo_knowledge_term_revision', 'revision_id'),)


class WiloPolicyReview(Base):
    __tablename__ = 'wilo_policy_review'

    id = Column(Text, primary_key=True)
    revision_id = Column(Text, ForeignKey('wilo_knowledge_revision.id', ondelete='CASCADE'), nullable=False)
    evidence_revision_id = Column(Text)
    tip_id = Column(Text)
    tip_team_id = Column(Text)
    tip_text = Column(Text)
    requested_by = Column(Text)
    kind = Column(Text, nullable=False)
    status = Column(Text, nullable=False)
    summary = Column(Text, nullable=False)
    citations = Column(JSON, nullable=False)
    effective_date = Column(Text)
    expires_on = Column(Text)
    before = Column(Text)
    after = Column(Text)
    created_at = Column(BigInteger, nullable=False)
    next_check_at = Column(BigInteger)
    scan_offset = Column(Integer, nullable=False, server_default='0')
    decided_at = Column(BigInteger)
    decided_by = Column(Text)
    reason = Column(Text)
    replacement_revision_id = Column(Text)

    __table_args__ = (
        Index('ix_wilo_policy_review_revision', 'revision_id', 'status', 'created_at'),
        Index('ix_wilo_policy_review_due', 'next_check_at'),
        Index('ix_wilo_policy_review_replacement', 'replacement_revision_id'),
    )
