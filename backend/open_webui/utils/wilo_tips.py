"""Tips: what a colleague would want to know. A private draft until its author taps Bagikan, then for their division."""

import asyncio
import logging
import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from time import time
from typing import Literal
from uuid import uuid4

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError

from open_webui.internal.db import get_async_db
from open_webui.models.access_grants import AccessGrant, AccessGrants
from open_webui.models.chats import Chat, _wilo_chat_id
from open_webui.models.config import Config
from open_webui.models.wilo import WiloBlocker, WiloTip
from open_webui.utils.json_codec import JSONCodec
from open_webui.utils.wilo import WIB, literal_text
from open_webui.utils.wilo_blockers import (
    REASONS, BlockerChanged, BlockerError, Reason, _listed, shareable,
)
from open_webui.utils.wilo_push import send_native_push
from open_webui.utils.wilo_targets import DAY, Company, confirm_card, load_company, names_of, tapped

log = logging.getLogger(__name__)

TIPS_KEY = 'wilo.tips'
READERS = 'wilo_tips'  # The access grants with other teams that may read a division's tips.
Change = Literal['right', 'wrong', 'edit', 'remove']
DRAFT_SECONDS = 30 * 86400
_MAX_DRAFTS = 20
_ASK_FOR = timedelta(days=7)
_GONE = 'Mantan karyawan'
_TOOL_ROWS = 10
_VIEW_ROWS = 100  # The newest. They can search for older ones.
_ALIKE = 0.32  # From labelled examples: found 14 of 15 matching tips and showed no wrong one.
_COMMON = frozenset(
    'yang dan atau dari untuk dengan pada kalau tidak bisa sudah belum karena setelah sebelum lewat juga akan harus minta '
    'tunggu menunggu saya kamu dulu masih baru tapi buat waktu terus lagi soal ada satu biasanya'.split()
)

# One rule for everything the AI keeps by itself: the memory tool, the tips tool and the review of quiet chats.
SORTING = """Sort what you learn from this person like this:
- Memory is how they like you to work for them, and their standing instructions to you. Nothing else.
- A tip is a fact about the work that would still help a colleague next month: how a customer, vendor, system or process
  works, or how a problem was solved.
- A blocker is something that keeps them from finishing their work right now, and that their leader could help with.
- Everything else is not kept: one-off tasks, plans for today, what V3 already shows, guesses, private matters, and
  remarks about people."""
MEMORY_RULE = f"""Save, change or remove what you remember about how this person likes you to work.

{SORTING}
Never save tips and blockers here. Use team_tips for those, if you have that tool. Only the type "user" is accepted.

Operation shapes:
- {{"action": "add", "content": "...", "type": "user", "path": "..."}}
- {{"action": "replace", "id": "...", "content": "...", "type": "user", "path": "..."}}
- {{"action": "move", "id": "...", "path": "..."}}
- {{"action": "remove", "id": "..."}}"""


@dataclass(frozen=True)
class Shelf:
    """The company, and which other teams may read each division's tips."""

    company: Company
    open_to: dict[str, set[str]]

    def reads(self, user_id: str, team_id: str) -> bool:
        """Everyone in the division and in the teams its leader allows, and all division heads."""
        roles = self.company.roles.get(user_id, {})
        return team_id in self.company.teams and (
            not {team_id, *self.open_to[team_id]}.isdisjoint(roles) or user_id in self.company.heads()
        )

    def corrects(self, user_id: str, row: WiloTip) -> bool:
        """The leaders of the division, and the author's own leaders while the author works there."""
        return self.company.leads(user_id, row.team_id) or (
            user_id in self.company.leaders(row.author_id) and self.company.division(row.author_id) == row.team_id
        )

    def audience(self, user_id: str) -> str | None:
        """Who will read what this person shares, as they see it before they tap Bagikan. None when Wilo cannot tell."""
        team_id = self.company.division(user_id)
        if not team_id:
            return None
        names = [self.company.teams[id].name for id in (team_id, *self.open_to[team_id]) if id in self.company.teams]
        everyone = f'Semua orang di {_listed([names[0], *sorted(names[1:])])}'
        if len(self.company.chain(team_id)) == 1:
            return f'{everyone} bisa membacanya.'
        return (
            f'{everyone}, serta semua kepala divisi, bisa membacanya. '
            f'Pimpinan {names[0]} bisa membukanya untuk tim lain.'
        )


async def _load(db) -> Shelf | None:
    """None while tips or targets are switched off."""
    company = await load_company(db) if await Config.get(TIPS_KEY, db=db) else None
    if not company:
        return None
    open_to = defaultdict(set)
    for team_id, reader in await db.execute(
        select(AccessGrant.resource_id, AccessGrant.principal_id).where(
            AccessGrant.resource_type == READERS, AccessGrant.principal_type == 'team', AccessGrant.permission == 'read'
        )
    ):
        open_to[team_id].add(reader)
    return Shelf(company, open_to)


async def load_tips_company(db) -> Company | None:
    shelf = await _load(db)
    return shelf and shelf.company


async def offers_tips(user_id: str) -> bool:
    """Whether this person works in the company and started Wilo, because that is where they find their drafts."""
    async with get_async_db() as db:
        shelf = await _load(db)
        started = await db.scalar(select(Chat.wilo_next_brief_at).where(Chat.id == _wilo_chat_id(user_id)))
    return bool(shelf) and user_id in shelf.company.roles and started is not None


async def _shared(db, shelf: Shelf, user_id: str) -> list[WiloTip]:
    """The tips this person may read, the newest first."""
    teams = [id for id in shelf.company.teams if shelf.reads(user_id, id)]
    return list(await db.scalars(
        select(WiloTip).where(WiloTip.team_id.in_(teams)).order_by(WiloTip.shared_at.desc(), WiloTip.id)
    ))


async def _solved(db, user_id: str, since: float) -> list[WiloBlocker]:
    """Their own blockers that ended since then, were no mistake, and have no tip yet about how."""
    explained = select(WiloTip.blocker_id).where(WiloTip.blocker_id.is_not(None))
    return list(await db.scalars(
        select(WiloBlocker).where(
            WiloBlocker.author_id == user_id, WiloBlocker.ended_at >= since, WiloBlocker.status == 'resolved',
            WiloBlocker.to_team.is_(None), WiloBlocker.id.not_in(explained),
        )
    ))


async def tips_view(user_id: str, find: str = '') -> dict | None:
    """This person's drafts, and the tips they may read, or only those with these words. None while switched off."""
    now = datetime.now(WIB)
    async with get_async_db() as db:
        shelf = await _load(db)
        if not shelf:
            return None
        drafts = await db.scalars(
            select(WiloTip).where(WiloTip.author_id == user_id, WiloTip.team_id.is_(None)).order_by(WiloTip.created_at)
        )
        readable = await _shared(db, shelf, user_id)
        words = find.casefold().split()
        rows = [row for row in readable if all(word in row.text.casefold() for word in words)][:_VIEW_ROWS]
        solved = await _solved(db, user_id, (now - _ASK_FOR).timestamp())
        names = await names_of(db, {id for row in rows for id in (row.author_id, row.checked_by, row.wrong_by)})
    company = shelf.company
    return {
        'audience': shelf.audience(user_id),
        'drafts': [
            {'id': row.id, 'text': row.text, 'reason': row.reason, 'created_at': row.created_at} for row in drafts
        ],
        'solved': [row.id for row in solved],
        'total': len(readable),
        'tips': [
            {
                'id': row.id,
                'text': row.text,
                'author': names.get(row.author_id, _GONE),
                'mine': row.author_id == user_id,
                'team': company.teams[row.team_id].name,
                'shared_at': row.shared_at,
                'checked_by': names.get(row.checked_by),
                'wrong_by': names.get(row.wrong_by, 'Karyawan') if row.wrong_by else None,
                'wrong_why': row.wrong_why,
                'may_check': shelf.corrects(user_id, row) and row.author_id != user_id,
                'may_change': shelf.corrects(user_id, row) or row.author_id == user_id,
            }
            for row in rows
        ],
        # For the leaders of a division: which other teams read its tips too.
        'open_to': [
            {
                'id': id,
                'name': company.teams[id].name,
                'teams': [
                    {'id': other, 'name': company.teams[other].name, 'reads': other in shelf.open_to[id]}
                    for other in _others(company, id)
                ],
            }
            for id in company.order()
            if len(company.chain(id)) == 2 and company.leads(user_id, id)
        ],
    }


def _others(company: Company, team_id: str) -> list[str]:
    """The teams outside a division. Everyone inside already reads it."""
    return [id for id in company.order() if company.teams[id].parent_id in company.teams and team_id not in company.chain(id)]


async def set_tip_reader(user_id: str, team_id: str, reader: str, reads: bool) -> bool:
    """Whether one other team reads a division's tips. False when this is not theirs to decide."""
    async with get_async_db() as db:
        shelf = await _load(db)
        if not shelf or len(shelf.company.chain(team_id)) != 2 or not shelf.company.leads(user_id, team_id):
            return False
        if reader not in _others(shelf.company, team_id):
            return False
        change = AccessGrants.grant_access if reads else AccessGrants.revoke_access
        await change(READERS, team_id, 'team', reader, 'read', db=db)
    return True


async def save_draft(user_id: str, text: str, reason: Reason | None, chat_id: str | None) -> None:
    """Keep what Wilo noticed until its author decides. The same words are kept once."""
    text = shareable(text, 'Tulis dulu isinya.')
    async with get_async_db() as db:
        if await db.scalar(select(WiloTip.id).where(WiloTip.author_id == user_id, WiloTip.text == text)):
            return
        waiting = select(func.count()).where(WiloTip.author_id == user_id, WiloTip.team_id.is_(None))
        if await db.scalar(waiting) >= _MAX_DRAFTS:
            raise BlockerError(f'Sudah ada {_MAX_DRAFTS} draf. Bagikan atau hapus dulu yang ada di Aktivitas.')
        db.add(WiloTip(
            id=str(uuid4()), author_id=user_id, text=text, reason=reason, chat_id=chat_id, created_at=int(time())
        ))
        await db.commit()


async def share_tip(
    user_id: str, text: str, audience: str | None, draft_id: str | None = None, blocker_id: str | None = None
) -> None:
    """Save what this person just confirmed. audience is what they were told about who reads it."""
    text, now = shareable(text, 'Tulis dulu tipsnya.'), int(time())
    async with get_async_db() as db:
        shelf = await _load(db)
        if not shelf or not (current := shelf.audience(user_id)):
            raise BlockerChanged('Wilo belum tahu tim mana yang bisa membacanya. Hubungi admin.')
        if audience != current:
            raise BlockerChanged('Yang akan membacanya berubah. Periksa lagi sebelum membagikan.')
        if blocker_id and blocker_id not in {
            row.id for row in await _solved(db, user_id, now - _ASK_FOR.total_seconds())
        }:
            raise BlockerChanged('Tips untuk hambatan ini sudah kamu bagikan.')
        if draft_id:
            # Two taps can arrive together. Only one of them still finds the draft.
            taken = await db.execute(
                delete(WiloTip).where(
                    WiloTip.id == draft_id, WiloTip.author_id == user_id, WiloTip.team_id.is_(None), WiloTip.reason.is_(None)
                )
            )
            if not taken.rowcount:
                raise BlockerChanged('Draf ini sudah tidak ada.')
        # They can also share in the chat what Wilo had kept as a draft.
        await db.execute(delete(WiloTip).where(
            WiloTip.author_id == user_id, WiloTip.team_id.is_(None), WiloTip.reason.is_(None), WiloTip.text == text
        ))
        team_id = shelf.company.division(user_id)
        db.add(WiloTip(
            id=str(uuid4()), author_id=user_id, team_id=team_id, text=text, blocker_id=blocker_id,
            created_at=now, shared_at=now, checked_by=user_id if shelf.company.leads(user_id, team_id) else None,
        ))
        try:
            await db.commit()
        except IntegrityError:
            raise BlockerChanged('Tips untuk hambatan ini sudah kamu bagikan.') from None


async def drop_draft(user_id: str, draft_id: str) -> bool:
    async with get_async_db() as db:
        dropped = await db.execute(
            delete(WiloTip).where(WiloTip.id == draft_id, WiloTip.author_id == user_id, WiloTip.team_id.is_(None))
        )
        await db.commit()
    return bool(dropped.rowcount)


async def change_tip(
    user_id: str, tip_id: str, change: Change, seen: str, seen_why: str | None = None, text: str = ''
) -> bool:
    """Say that a shared tip is right or wrong, correct it, or remove it. False when that is not theirs to do.

    seen is the text this person read, and seen_why what was said to be wrong with it. When either changed meanwhile,
    they have to read it again first.
    """
    from open_webui.models.notifications import emit_changes, insert_notifications

    if change in ('wrong', 'edit'):
        text = shareable(text, 'Tulis dulu apa yang salah.' if change == 'wrong' else 'Tulis dulu tipsnya.')
    told = set()
    async with get_async_db() as db:
        shelf = await _load(db)
        row = await db.get(WiloTip, tip_id) if shelf else None
        if not row or not row.team_id or not shelf.reads(user_id, row.team_id):
            return False
        mine, leads = row.author_id == user_id, shelf.corrects(user_id, row)
        if change == 'wrong':
            values = {'wrong_by': user_id, 'wrong_why': text, 'checked_by': None}
        elif change == 'right' and leads and not mine:
            values = {'wrong_by': None, 'wrong_why': None, 'checked_by': user_id}
        elif change == 'edit' and (mine or leads):
            if text == row.text:
                raise BlockerError('Belum ada yang diubah.')
            # Whoever wrote the words is their author, so nobody is quoted with someone else's.
            values = {
                'text': text, 'author_id': user_id, 'shared_at': int(time()), 'wrong_by': None, 'wrong_why': None,
                'checked_by': user_id if leads else None,
            }
        elif change == 'remove' and (mine or leads):
            values = None
        else:
            return False
        # Only the first one who calls it wrong is heard, until it is corrected.
        unchanged = (
            WiloTip.id == tip_id, WiloTip.text == seen,
            WiloTip.wrong_why.is_not_distinct_from(None if change == 'wrong' else seen_why),
        )
        changed = await db.execute(
            delete(WiloTip).where(*unchanged) if values is None else update(WiloTip).where(*unchanged).values(**values)
        )
        if not changed.rowcount:
            raise BlockerChanged('Tips ini baru saja berubah. Baca lagi dulu.')
        if change == 'wrong':
            reader = (await names_of(db, [user_id])).get(user_id, 'Seorang karyawan')
            event_key = f'wilo.tip:{row.id}:{uuid4()}'
            told = await insert_notifications(
                recipients={
                    id: 'system.announcement'
                    for id in {row.author_id, *shelf.company.supervisors(row.author_id)} - {user_id}
                    if shelf.reads(id, row.team_id)
                },
                event_key=event_key,
                data={'message': f'{reader} menandai sebuah tips salah. Wilo tidak memakainya sampai diperbaiki di Aktivitas.'},
                db=db,
            )
        await db.commit()
    await emit_changes(told)
    if change == 'wrong':
        await asyncio.gather(*(
            send_native_push(reader_id, event_key, route='knowledge', target={'kind': 'tip', 'id': tip_id})
            for reader_id in told
        ))
    return True


def _pieces(text: str) -> set[str]:
    """Four letters at a time, so mengirim and kirim still look alike."""
    words = [word for word in re.findall(r'\w+', text.casefold()) if len(word) > 2 and word not in _COMMON]
    return {word[at: at + 4] for word in words for at in range(max(1, len(word) - 3))}


def rank(text: str, rows: list[WiloTip]) -> list[tuple[float, WiloTip]]:
    """How much of this text each tip covers, the best first. Rare pieces weigh more.

    ponytail: reads every tip each time, which is fine for thousands. Use the vector database beyond that.
    """
    wanted, pieces = _pieces(text), [_pieces(row.text) for row in rows]
    seen = Counter(piece for found in pieces for piece in found)
    weight = {piece: math.log(1 + len(rows) / max(1, seen[piece])) for piece in wanted}
    total = sum(weight.values()) or 1
    scored = [(sum(weight[piece] for piece in wanted & found) / total, row) for row, found in zip(rows, pieces)]
    return sorted(scored, key=lambda pair: -pair[0])


def _told(row: WiloTip, names: dict) -> dict:
    return {
        'id': row.id, 'text': row.text, 'author': names.get(row.author_id, _GONE),
        'date': datetime.fromtimestamp(row.shared_at, WIB).date().isoformat(),
    }


async def known_tips(user_id: str, text: str) -> list[dict]:
    """At most two tips from colleagues that may already solve this, to read before a blocker is sent."""
    async with get_async_db() as db:
        if not (shelf := await _load(db)):
            return []
        rows = [row for row in await _shared(db, shelf, user_id) if not row.wrong_by and row.author_id != user_id]
        found = rank(text, rows)[:2]
        # The second one only when it fits almost as well.
        found = [row for score, row in found if score >= max(_ALIKE, 0.75 * found[0][0])]
        if found:
            await db.execute(
                update(WiloTip)
                .where(WiloTip.id.in_([row.id for row in found]), WiloTip.suggested_at.is_(None))
                .values(suggested_at=int(time()))
            )
            await db.commit()
        names = await names_of(db, {row.author_id for row in found})
    return [_told(row, names) for row in found]


async def brief_tips(user_id: str, now: datetime, activity: dict) -> str | None:
    """What waits for this person since the brief before. Without the texts, because a brief stays in the chat."""
    since = (activity.get('tips_at') or (now - DAY).timestamp()) + 1
    async with get_async_db() as db:
        if not (shelf := await _load(db)):
            return None
        shares = bool(shelf.audience(user_id))
        waiting = [WiloTip.author_id == user_id, WiloTip.team_id.is_(None), WiloTip.created_at >= since]
        if not shares:
            waiting.append(WiloTip.reason.is_not(None))  # A blocker still goes to their leader.
        drafts = await db.scalar(select(func.count()).where(*waiting))
        solved = await _solved(db, user_id, since) if shares else []
        unchecked = Counter(
            row.team_id for row in await _shared(db, shelf, user_id)
            if row.shared_at >= since and not row.checked_by and not row.wrong_by
            and row.author_id != user_id and shelf.corrects(user_id, row)
        )
    activity['tips_at'] = int(now.timestamp())
    lines = []
    if drafts:
        lines.append(f'Ada {drafts} draf dari obrolanmu yang bisa kamu bagikan ke tim. Baru kamu yang bisa melihatnya.')
    if solved:
        lines.append(
            f'{len(solved)} hambatanmu sudah selesai. Tulis solusinya supaya temanmu tidak macet di hal yang sama.'
        )
    lines += [
        f'Ada {count} tips baru di {literal_text(shelf.company.teams[id].name)} yang belum kamu cek.'
        for id, count in unchecked.items()
    ]
    return ' '.join((*lines, 'Semuanya ada di Aktivitas.')) if lines else None


async def team_tips(
    method: Literal['search', 'save', 'share'],
    text: str = '',
    blocked_by: Reason | None = None,
    __user__: dict = None,
    __event_call__: callable = None,
    __metadata__: dict = None,
) -> str:
    try:
        result = await _team_tips(method, text, blocked_by, __user__['id'], __event_call__, __metadata__ or {})
    except BlockerError as error:
        result = {'done': False, 'error': str(error)}
    except Exception as error:
        log.warning('Wilo tips tool failed: %s', type(error).__name__)
        result = {'error': 'Something went wrong. Nothing was shared.'}
    return JSONCodec.dumps(result, ensure_ascii=False)


team_tips.__doc__ = f"""
Find what colleagues shared about how the work is done, and keep what this person could add to it.

{SORTING}

search: use it before you explain how something is done at the company, and when they are stuck. Name the author and the
date of a tip you use. When a tip disagrees with V3 or an official document, follow those and say so.
save: use it as soon as they mention a tip, also when they did not ask. It keeps a private draft that only they see. Tell
them in one short sentence that the draft is in Aktivitas in Wilo's chat, and carry on. Do not ask first. Save a blocker
here only when you don't have manage_blocker, because that one offers it to their leader right away.
share: use it only when they ask to share a tip with their team, and don't save it as well. Use the exact words of the draft
if you saved one before. They see a card with the text and who will read it, and nothing is shared until they tap Bagikan
there. So do not ask for confirmation yourself. Once done is true it is shared, and no draft is left.
Write a tip so that a colleague understands it without this chat, in one to three sentences, in their language. Use only
facts they told you. Leave out money, bank accounts, phone numbers and names of people.

:param method: search, save or share
:param text: For search, a few words about the problem. For save and share, the tip or the blocker, 300 characters at most
:param blocked_by: Only to save a blocker: waiting_team, waiting_customer, missing_data, system or other
:return: JSON with the tips found, or what happened to theirs
"""


async def _team_tips(method, text, blocked_by, user_id, ask, metadata) -> dict:
    if method == 'search':
        async with get_async_db() as db:
            if not (shelf := await _load(db)):
                return {'error': 'Tips are switched off.'}
            rows = [row for row in await _shared(db, shelf, user_id) if not row.wrong_by]
            names = await names_of(db, {row.author_id for row in rows})
        found = [row for score, row in rank(text, rows) if score] if text.strip() else rows
        return {'tips': [
            {key: value for key, value in _told(row, names).items() if key != 'id'} for row in found[:_TOOL_ROWS]
        ]}
    if method == 'save':
        if blocked_by is not None and blocked_by not in REASONS:
            return {'done': False, 'error': f'Use one of these for blocked_by: {", ".join(REASONS)}.'}
        await save_draft(user_id, text, blocked_by, metadata.get('chat_id'))
        return {'done': True}
    if method != 'share':
        return {'error': 'Use search, save or share.'}

    text, view = shareable(text, 'Tulis dulu tipsnya.'), await tips_view(user_id)
    if not view:
        return {'error': 'Tips are switched off.'}
    if not view['audience']:
        return {'done': False, 'error': 'Wilo cannot tell which division this person works in. An admin has to fix their teams.'}
    if ask is None:
        return {'done': False, 'error': 'Sharing needs the chat to be open in a browser.'}
    # The card cuts off the text next to a button, so who will read it is part of the question.
    choice = await tapped(ask, confirm_card(
        'Bagikan tips',
        f'“{text}” {view["audience"]}',
        ('Bagikan', 'Langsung bisa dibaca.'),
        ('Ubah', 'Tulis apa yang perlu diubah.'),
        ('Jangan', 'Tidak ada yang dibagikan.'),
    ))
    if choice == 'Ubah':
        return {'done': False, 'next': 'They want other words. Ask what to change, then use share again.'}
    if choice != 'Bagikan':
        return {'done': False, 'reason': 'They did not tap Bagikan. Nothing was shared, and the card is closed.'}
    await share_tip(user_id, text, view['audience'])
    return {'done': True, 'readers': view['audience']}
