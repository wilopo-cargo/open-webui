"""Private observations, not transcripts. Only shared_question can be released verbatim."""

from open_webui.internal.db import Base
from sqlalchemy import BigInteger, Boolean, Column, Index, Integer, Text, UniqueConstraint, delete


class WiloPolicyCheck(Base):
    __tablename__ = 'wilo_policy_check'
    __table_args__ = (
        UniqueConstraint('user_id', 'question_id', name='uq_wilo_policy_question'),
        Index('idx_wilo_policy_due', 'next_check_at'),
        Index('idx_wilo_policy_time', 'asked_at'),
        Index('idx_wilo_policy_owner', 'owner_id', 'collection_id', 'asked_at'),
        Index('idx_wilo_policy_gap', 'gap_id'),
    )

    id = Column(Text, primary_key=True)
    user_id = Column(Text, nullable=False)
    question_id = Column(Text, nullable=False)
    answer_id = Column(Text, nullable=False)
    asked_at = Column(BigInteger, nullable=False)
    next_check_at = Column(BigInteger)
    attempts = Column(Integer, nullable=False)
    question_key = Column(Text, nullable=False)
    scope_key = Column(Text, nullable=False)
    statistics = Column(Boolean, nullable=False)
    verdict = Column(Text)
    clause = Column(Integer)
    category = Column(Text)
    topic = Column(Text)
    gap_id = Column(Text)
    collection_id = Column(Text)
    owner_id = Column(Text)
    shared_question = Column(Text)
    shared_count = Column(Integer)


async def erase_policy_checks(user_id: str, db) -> None:
    await db.execute(delete(WiloPolicyCheck).where(WiloPolicyCheck.user_id == user_id))
