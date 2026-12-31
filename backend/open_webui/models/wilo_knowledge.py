"""Official Wilo knowledge from explicitly bound, locally ingested Knowledge collections."""

from open_webui.internal.db import Base
from sqlalchemy import BigInteger, Boolean, Column, ForeignKey, Index, Integer, Text, UniqueConstraint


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

    __table_args__ = (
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
