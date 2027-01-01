"""Private, voluntary measurements. Never store chat text, tip text, or names here."""

from open_webui.internal.db import Base
from sqlalchemy import BigInteger, Column, ForeignKey, Index, Integer, String, Text, UniqueConstraint


class WiloImpactFeedback(Base):
    __tablename__ = 'wilo_impact_feedback'

    id = Column(String(36), primary_key=True)
    user_id = Column(Text, nullable=False, index=True)
    kind = Column(Text, nullable=False)
    source_key = Column(Text, nullable=False)
    source_id = Column(Text, nullable=False)
    chat_id = Column(String, ForeignKey('chat.id', ondelete='CASCADE'), nullable=True, index=True)
    tip_version = Column(Text, nullable=True)
    team_id = Column(Text, nullable=True)
    division_id = Column(Text, nullable=True)
    without_minutes = Column(Integer, nullable=True)
    with_minutes = Column(Integer, nullable=True)
    verification_minutes = Column(Integer, nullable=True)
    outcome = Column(Text, nullable=True)
    recorded_at = Column(BigInteger, nullable=False, index=True)
    revision = Column(Text, nullable=False)

    __table_args__ = (
        UniqueConstraint('user_id', 'kind', 'source_key'),
        Index('wilo_impact_team_recorded_idx', 'team_id', 'recorded_at'),
    )
