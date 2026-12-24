"""An employee's own V3 requests, as Wilo last saw them. Times are Unix seconds."""

from open_webui.internal.db import Base
from sqlalchemy import JSON, BigInteger, Column, Text, UniqueConstraint, delete


class WiloEmployee(Base):
    __tablename__ = 'wilo_employee'

    user_id = Column(Text, primary_key=True)
    # Comes only from this employee's own ERP answer. Unique, so one V3 login serves one account.
    erp_employee_id = Column(Text, nullable=True, unique=True)
    started_at = Column(BigInteger, nullable=True)  # Requests assigned before this are not tracked.
    checked_at = Column(BigInteger, nullable=True)  # The last complete check.
    refused_at = Column(BigInteger, nullable=True)  # Since when ERP refuses them. Hides the list until it stops.
    next_check_at = Column(BigInteger, nullable=False)  # Moving this forward is also the claim.


class WiloItem(Base):
    __tablename__ = 'wilo_item'
    __table_args__ = (UniqueConstraint('user_id', 'source_key', name='uq_wilo_item_source'),)

    id = Column(Text, primary_key=True)
    user_id = Column(Text, nullable=False)
    source_key = Column(Text, nullable=False)  # v3_task:29124 was given to them. v3_made:29124 is one they gave away.
    title = Column(Text, nullable=False)
    data = Column(JSON, nullable=False)  # Who asked or who has it, and V3's kind of task.
    status = Column(Text, nullable=False)  # open, done or removed
    started_at = Column(BigInteger, nullable=False)  # When V3 assigned it, or when they made it.
    done_at = Column(BigInteger, nullable=True)  # When V3 closed it.
    first_seen_at = Column(BigInteger, nullable=False)
    last_seen_at = Column(BigInteger, nullable=False)


async def delete_wilo_work(user_id, db):
    # The employee first: a check that is saving right now holds that row, and must not add items after this.
    await db.execute(delete(WiloEmployee).where(WiloEmployee.user_id == user_id))
    await db.execute(delete(WiloItem).where(WiloItem.user_id == user_id))
