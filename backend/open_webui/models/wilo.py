"""Employees' own V3 requests, as Wilo last saw them, and the targets their leaders set. Times are Unix seconds."""

from open_webui.internal.db import Base
from sqlalchemy import JSON, BigInteger, Column, Integer, Text, UniqueConstraint, delete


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


class WiloTarget(Base):
    """One saved version of a team's target. Rows never change, so an old score keeps the target it had."""

    __tablename__ = 'wilo_target'

    id = Column(Text, primary_key=True)
    team_id = Column(Text, nullable=False)
    source = Column(Text, nullable=False)  # Which items it counts: the part of source_key before the colon.
    due_days = Column(Integer, nullable=False)  # Working days, counted from the day after V3 assigned it.
    goal = Column(Integer, nullable=True)  # Percent on time. NULL ends the team's own target.
    period = Column(Text, nullable=False)  # week or month
    starts_on = Column(Text, nullable=False)  # 2027-01-04. Requests assigned before it keep the version before.
    confirmed_by = Column(Text, nullable=False)
    confirmed_at = Column(BigInteger, nullable=False)


async def delete_wilo_work(user_id, db):
    # The employee first: a check that is saving right now holds that row, and must not add items after this.
    await db.execute(delete(WiloEmployee).where(WiloEmployee.user_id == user_id))
    await db.execute(delete(WiloItem).where(WiloItem.user_id == user_id))
