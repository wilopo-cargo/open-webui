"""Remember which Wilo thread jobs still need a reply or a push."""

from open_webui.internal.db import Base
from sqlalchemy import BigInteger, Column, ForeignKey, Index, String, Text


class WiloThreadDelivery(Base):
    __tablename__ = 'wilo_thread_delivery'

    thread_id = Column(String, ForeignKey('chat.id', ondelete='CASCADE'), primary_key=True)
    after = Column(Text, primary_key=True)
    user_id = Column(String, nullable=False)
    started_at = Column(BigInteger, nullable=False)
    reply_id = Column(Text, nullable=True)
    posted_status = Column(Text, nullable=True)  # waiting, waiting:<last pushed call id>, done, or failed
    push_message_id = Column(Text, nullable=True)
    next_check_at = Column(BigInteger, nullable=True)  # ns, or NULL when no delivery remains

    __table_args__ = (Index('idx_wilo_thread_delivery_due', 'next_check_at'),)
