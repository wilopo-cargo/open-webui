"""Employees' own V3 requests, as Wilo last saw them, and the targets their leaders set. Times are Unix seconds."""

from open_webui.internal.db import Base
from open_webui.models.wilo_push import delete_wilo_push
from sqlalchemy import JSON, BigInteger, Boolean, Column, Index, Integer, Text, UniqueConstraint, delete, text


class WiloEmployee(Base):
    __tablename__ = 'wilo_employee'

    user_id = Column(Text, primary_key=True)
    # Comes only from this employee's own ERP answer. Unique, so one V3 login serves one account.
    erp_employee_id = Column(Text, nullable=True, unique=True)
    started_at = Column(BigInteger, nullable=True)  # Requests assigned before this are not tracked. NULL: V3 shows them none.
    checked_at = Column(BigInteger, nullable=True)  # The last complete check.
    refused_at = Column(BigInteger, nullable=True)  # Since when ERP refuses them. Hides the list until it stops.
    next_check_at = Column(BigInteger, nullable=False)  # Moving this forward is also the claim.


class WiloItem(Base):
    __tablename__ = 'wilo_item'
    __table_args__ = (UniqueConstraint('user_id', 'source_key', name='uq_wilo_item_source'),)

    id = Column(Text, primary_key=True)
    user_id = Column(Text, nullable=False)
    # v3_task:29124 was given to them. v3_made:29124 is one they gave away. invoice_overdue:812:31-60 is from another
    # source, and holds its state: when that changes, it is a new item.
    source_key = Column(Text, nullable=False)
    title = Column(Text, nullable=False)
    data = Column(JSON, nullable=False)  # Who asked or who has it, and V3's kind of task. Or what the source says.
    status = Column(Text, nullable=False)  # open, done or removed
    started_at = Column(BigInteger, nullable=False)  # When V3 assigned it, or when they made it.
    done_at = Column(BigInteger, nullable=True)  # When V3 closed it.
    first_seen_at = Column(BigInteger, nullable=False)  # In the future for one that comes back later.
    last_seen_at = Column(BigInteger, nullable=False)
    excluded_by = Column(Text, nullable=True)  # The leader who took it out of the score,
    excluded_why = Column(Text, nullable=True)  # and the reason its owner reads.
    told_at = Column(BigInteger, nullable=True)  # When Wilo mentioned an item of another source.
    verdict = Column(Text, nullable=True)  # What its owner said about it: right or wrong,
    verdict_why = Column(Text, nullable=True)  # why it is wrong, for the admin,
    verdict_at = Column(BigInteger, nullable=True)  # and when.


class WiloTarget(Base):
    """One saved version of a team's target. What it asks never changes, so an old score keeps the target it had."""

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
    helps = Column(Text, nullable=True)  # The name of the company target it helps.


class WiloNumber(Base):
    """A number that a team wants to reach. It is read as the person who set it up, so it shows what they may see."""

    __tablename__ = 'wilo_number'

    id = Column(Text, primary_key=True)
    team_id = Column(Text, nullable=False)  # The company's own team for a company target.
    name = Column(Text, nullable=False)
    source = Column(JSON, nullable=False)  # The V3 data set, measure and filters, or the sheet and cell.
    unit = Column(Text, nullable=False)
    at_least = Column(Boolean, nullable=False)  # False: the goal is the most it may be.
    goal = Column(Text, nullable=False)  # Decimal text, because a float cannot hold every amount.
    period = Column(Text, nullable=False)  # week or month
    helps = Column(Text, nullable=True)  # The name of the company target it helps.
    starts_on = Column(Text, nullable=False)
    ends_on = Column(Text, nullable=True)  # The last day.
    set_by = Column(Text, nullable=False)  # Whose access reads it.
    set_at = Column(BigInteger, nullable=False)
    confirmed_by = Column(Text, nullable=True)  # NULL: a proposal that waits for a leader of the company.
    confirmed_at = Column(BigInteger, nullable=True)
    readings = Column(JSON, nullable=False)  # The first day of a week or month → the last number read for it.
    partial = Column(Boolean, nullable=False)  # V3 counted only the customers assigned to that person.
    read_at = Column(BigInteger, nullable=True)
    next_read_at = Column(BigInteger, nullable=False)  # Moving this forward is also the claim.
    problem = Column(Text, nullable=True)  # Why the last try failed.


class WiloBlocker(Base):
    """What keeps someone from finishing their work, or what a division head asks another division to do.

    A row exists only after they tapped Bagikan.
    """

    __tablename__ = 'wilo_blocker'
    # One open blocker per request, also when two taps arrive together.
    __table_args__ = (
        Index(
            'uq_wilo_blocker_open', 'item_id', unique=True,
            sqlite_where=text('ended_at IS NULL'), postgresql_where=text('ended_at IS NULL'),
        ),
    )

    id = Column(Text, primary_key=True)
    author_id = Column(Text, nullable=False)
    item_id = Column(Text, nullable=True)  # The request it is about. None when it is about something else.
    to_team = Column(Text, nullable=True)  # The division that is asked. None goes to the author's own supervisor.
    reason = Column(Text, nullable=False)
    text = Column(Text, nullable=False)
    status = Column(Text, nullable=False)  # shared, confirmed, rejected or resolved
    shared_at = Column(BigInteger, nullable=False)
    answered_by = Column(Text, nullable=True)  # The last leader who answered.
    answered_at = Column(BigInteger, nullable=True)  # Their first answer.
    why = Column(Text, nullable=True)  # Why a leader rejected it.
    ended_at = Column(BigInteger, nullable=True)


class WiloTip(Base):
    """What a colleague would want to know. Without a team it is a draft, which only its author sees."""

    __tablename__ = 'wilo_tip'

    id = Column(Text, primary_key=True)
    author_id = Column(Text, nullable=False)
    team_id = Column(Text, nullable=True)  # The division that reads it, from the tap on Bagikan on.
    text = Column(Text, nullable=False)
    reason = Column(Text, nullable=True)  # Only for a draft that is no tip but a blocker: why they are stuck.
    blocker_id = Column(Text, nullable=True, unique=True)  # The blocker it solved.
    chat_id = Column(Text, nullable=True)  # Where Wilo heard it. Emptied when it is shared.
    created_at = Column(BigInteger, nullable=False)
    shared_at = Column(BigInteger, nullable=True)
    checked_by = Column(Text, nullable=True)  # The leader who said it is right.
    wrong_by = Column(Text, nullable=True)  # Who said it is wrong. Wilo does not use it until it is corrected.
    wrong_why = Column(Text, nullable=True)
    suggested_at = Column(BigInteger, nullable=True)  # When Wilo first showed it to someone else who was stuck.


class WiloDevice(Base):
    """A browser in which someone wants a notification when Wilo posts something urgent."""

    __tablename__ = 'wilo_device'

    id = Column(Text, primary_key=True)
    user_id = Column(Text, nullable=False)
    endpoint = Column(Text, nullable=False, unique=True)  # Its address at Google, Apple, Mozilla or Microsoft.
    created_at = Column(BigInteger, nullable=False)


class WiloChannel(Base):
    """Who waits for an answer in one WhatsApp connection, as Wilo last read it. Never what they wrote."""

    __tablename__ = 'wilo_channel'

    id = Column(Text, primary_key=True)  # The MCP connection.
    next_read_at = Column(BigInteger, nullable=False)  # Moving this forward is also the claim.
    # By number: when it was read, who waits since when, by phone number or by the group's name, and where to go on.
    state = Column(JSON, nullable=False)


class WiloAction(Base):
    """Something that a chat did in V3, after this person approved exactly these values."""

    __tablename__ = 'wilo_action'
    __table_args__ = (Index('wilo_action_call', 'call', unique=True),)

    id = Column(Text, primary_key=True)  # The approval's ID. ERP accepts it once.
    user_id = Column(Text, nullable=False, index=True)
    tool = Column(Text, nullable=False)
    arguments = Column(JSON, nullable=False)  # What they saw when they approved it.
    status = Column(Text, nullable=False)  # unknown until ERP answers, then done or refused.
    at = Column(BigInteger, nullable=False)
    rule_id = Column(Text, nullable=True)  # Set when a rule allowed it, so nobody was asked.
    call = Column(Text, nullable=True)  # Message and call it came from. A chat can be written back, this cannot.


class WiloRule(Base):
    """A kind of action that someone lets Wilo do without asking each time, until this day."""

    __tablename__ = 'wilo_rule'

    id = Column(Text, primary_key=True)  # ERP counts by it. Changing a rule makes a new one.
    user_id = Column(Text, nullable=False)
    tool = Column(Text, nullable=False)
    daily_max = Column(Integer, nullable=False)
    until = Column(Text, nullable=False)  # The last day in WIB, 2027-03-20.

    __table_args__ = (UniqueConstraint('user_id', 'tool', name='wilo_rule_user_tool'),)


class WiloQuestion(Base):
    """What one person asks a colleague, and the answer. Only those two may read it."""

    __tablename__ = 'wilo_question'

    id = Column(Text, primary_key=True)
    author_id = Column(Text, nullable=False, index=True)
    to_user_id = Column(Text, nullable=False, index=True)
    text = Column(Text, nullable=False)
    asked_at = Column(BigInteger, nullable=False)
    answer = Column(Text, nullable=True)
    answered_at = Column(BigInteger, nullable=True)


async def delete_wilo_private_data(user_id, db):
    from open_webui.models.wilo_signals import erase_policy_checks
    from open_webui.utils.wilo_impact import erase_impact

    await delete_wilo_push(user_id, db)
    await erase_impact(user_id, db)
    await erase_policy_checks(user_id, db)


async def delete_wilo_work(user_id, db):
    # The employee first: a check that is saving right now holds that row, and must not add items after this.
    await db.execute(delete(WiloEmployee).where(WiloEmployee.user_id == user_id))
    await db.execute(delete(WiloItem).where(WiloItem.user_id == user_id))
    await db.execute(delete(WiloBlocker).where(WiloBlocker.author_id == user_id))
    await db.execute(delete(WiloDevice).where(WiloDevice.user_id == user_id))
    await delete_wilo_private_data(user_id, db)
    await db.execute(delete(WiloAction).where(WiloAction.user_id == user_id))
    await db.execute(delete(WiloRule).where(WiloRule.user_id == user_id))
    # A question without the one who asked it, or without the one who could answer it, helps nobody.
    await db.execute(
        delete(WiloQuestion).where((WiloQuestion.author_id == user_id) | (WiloQuestion.to_user_id == user_id))
    )
    # What they shared stays with their team.
    await db.execute(delete(WiloTip).where(WiloTip.author_id == user_id, WiloTip.team_id.is_(None)))
