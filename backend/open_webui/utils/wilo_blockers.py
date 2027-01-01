"""Blockers: what keeps someone from finishing their work, for the leader who can help. Nothing is shared without a tap.

The head of a division can also ask another division for help. That goes to its head and follows the same rules.
"""

import asyncio
import logging
import re
from collections import Counter
from datetime import datetime, timedelta
from time import time
from typing import Literal
from uuid import uuid4

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError

from open_webui.internal.db import get_async_db
from open_webui.models.config import Config
from open_webui.models.users import Users
from open_webui.models.wilo import WiloBlocker, WiloItem, WiloTip
from open_webui.utils.json_codec import JSONCodec
from open_webui.utils.wilo import WIB, literal_text
from open_webui.utils.wilo_push import send_native_push
from open_webui.utils.wilo_targets import (
    TASK_URL, Company, age_text, confirm_card, day_text, load_company, names_of, tapped,
)

log = logging.getLogger(__name__)

BLOCKERS_KEY = 'wilo.blockers'
Reason = Literal['waiting_team', 'waiting_customer', 'missing_data', 'system', 'other']
Answer = Literal['confirmed', 'rejected', 'resolved']
REASONS: dict[Reason, str] = {
    'waiting_team': 'Menunggu tim lain',
    'waiting_customer': 'Menunggu pelanggan',
    'missing_data': 'Data atau dokumen belum lengkap',
    'system': 'V3 atau sistem lain bermasalah',
    'other': 'Lainnya',
}
_TEXT_LIMIT = 300
_BRIEF_LINES = 5
_VIEW_ROWS = 30  # Enough for the model to answer about one company.
_SHOWN_AFTER_END = timedelta(days=7)

# Money, phone numbers and long numbers such as bank accounts stay in V3, where access is checked.
# ponytail: the common ways to write them, not all. Add a pattern when something slips through.
_AMOUNT = r'(?!\s*(?:pcs|koli|kg|ton|unit|ctn|karton|dus|box|roll|set|lembar|sak|cbm|m3)\b)'  # 2 ribu pcs is no money.
_PRIVATE = re.compile(
    rf'''(?:\b(?:rp|idr|usd|sgd|hkd|eur|rmb|yuan|doll?ar)|\bcny(?!\s*20\d\d\b)|[$€¥￥])[\s.:=]*\d  # Rp 500, not CNY 2027
    |\d\s*(?:(?:rupiah|idr|usd|sgd|hkd|eur|rmb|cny|yuan|doll?ar)\b|[$€¥￥])
    |\d\s*(?:juta|jt)|\b(?:se)?(?:juta|miliar|milyar|triliun)(?:an)?\b|\b(?:ratus|seratus|puluh|sepuluh|belas)\s+ribu\b
    |\d\s*(?:ribu|rb|k)(?:an)?\b{_AMOUNT}
    |\b\d{{1,3}}(?:[.,]\d{{3}}){{2,}}\b{_AMOUNT}|\b\d{{2,3}}[.,]000\b{_AMOUNT}|\b[1-9]\d{{3,}}000\b{_AMOUNT}
    |(?<!\d)\(?(?:\+?62|0)\)?[\s–-]?8\d\d\)?[\s.–-]?\d{{3,4}}[\s.–-]?\d{{2,}}  # 0812-3456-7890
    |\+\d(?:[\s().–-]*\d){{8,}}|\(?\b0\d{{2,3}}\)?[\s–-]\d{{3}}[\s–-]?\d{{3,5}}\b  # +86 138 1234 5678, (021) 555-1234
    |\b(?:rek|rekening|norek|bca|bni|bri|bsi|cimb|mandiri|va)\W*\d{{6,}}''',
    re.IGNORECASE | re.VERBOSE,
)
_LONG_NUMBER = re.compile(r'(?<![\w/-])(?:\d(?:[.–-]?\d){8,}|\d{3,4}(?:\s\d{2,4}){2,})(?!\w)')
# Blockers are often about a document, so its number may follow its name.
_DOCUMENT = re.compile(
    r'\b(?:awb|b/?l|hbl|mbl|pib|peb|aju|resi|inv|invoice|faktur|po|so|do|sj|surat jalan|task|hs|sppb|nopen|npwp|tiket'
    r'|kontainer|container|marking|tracking|kurir|dokumen)\b\D{0,15}$',
    re.IGNORECASE,
)


class BlockerError(ValueError):
    """Something in their text that the person can change. They see this message."""


class BlockerChanged(BlockerError):
    """Something changed meanwhile, so they have to look again."""


def shareable(text: str, missing: str) -> str:
    """The text as others will read it, or a BlockerError that says what to change."""
    text = ' '.join(text.split())
    if not text:
        raise BlockerError(missing)
    if len(text) > _TEXT_LIMIT:
        raise BlockerError(f'Tulis paling banyak {_TEXT_LIMIT} karakter.')
    if _PRIVATE.search(text) or any(not _DOCUMENT.search(text[: at.start()]) for at in _LONG_NUMBER.finditer(text)):
        raise BlockerError('Jangan tulis nominal uang, nomor rekening atau nomor HP. Cukup sebut datanya di V3.')
    return text


async def _load(db) -> Company | None:
    """None while blockers or targets are switched off."""
    return await load_company(db) if await Config.get(BLOCKERS_KEY, db=db) else None


def _first_readers(company: Company, author_id: str, to_team: str | None = None) -> list[str]:
    """Someone's supervisors, or the heads of the division they ask. Without any, the heads of all divisions."""
    first = company.owners(to_team) if to_team else company.supervisors(author_id)
    return [id for id in first if id != author_id] or [id for id in company.heads() if id != author_id]


def _askable(company: Company, user_id: str) -> list[str]:
    """The other divisions that this person may ask for help. Only heads can, and never their own division."""
    if user_id not in company.heads():
        return []
    return [
        id for id in company.order()
        if len(company.chain(id)) == 2 and company.roles[user_id].get(id) != 'owner' and _first_readers(company, user_id, id)
    ]


def _unanswered(company: Company, row: WiloBlocker, now: datetime) -> bool:
    """Whether a blocker nobody answered has waited longer than one working day."""
    return now.date() > company.after(company.counts_from(datetime.fromtimestamp(row.shared_at, WIB)), 1)


def _readers(company: Company, row: WiloBlocker, now: datetime) -> set[str]:
    """Who may read it besides its author. Looked up each time, so someone who changes team loses it at once."""
    if row.answered_at is None and row.ended_at is not None:
        # Taken back, or its request closed. It goes no further.
        return set(company.owners(row.to_team) if row.to_team else company.supervisors(row.author_id)) - {row.author_id}
    first = set(_first_readers(company, row.author_id, row.to_team))
    if row.answered_at is None and not _unanswered(company, row, now):
        return first
    above = set() if row.to_team else company.leaders(row.author_id)
    return (first | above | set(company.heads())) - {row.author_id}


def _may_answer(company: Company, row: WiloBlocker, user_id: str, now: datetime) -> bool:
    """The author's leaders, or those of the division that is asked, from the day they may read it. Others only read."""
    leaders = (
        {id for id in company.roles if company.leads(id, row.to_team)} - {row.author_id}
        if row.to_team else company.leaders(row.author_id)
    )
    return user_id in _readers(company, row, now) and (user_id in leaders or not leaders)


def _listed(names: list[str]) -> str:
    return ' dan '.join(filter(None, (', '.join(names[:-1]), names[-1]))) if names else ''


def _audience(company: Company, user_id: str, names: dict, now: datetime, to_team: str | None = None) -> str | None:
    """Who will read what this person shares, as they see it before they tap Bagikan. None when nobody can."""
    first = _first_readers(company, user_id, to_team)
    if not first:
        return None
    others = 'pimpinan perusahaan dan semua kepala divisi' if to_team else 'pimpinan di atasnya dan semua kepala divisi'
    if to_team and not company.owners(to_team):
        return f'P{others[1:]} akan membacanya.'
    if not to_team and not company.supervisors(user_id):
        return 'Semua kepala divisi akan membacanya.'
    until = day_text(company.after(company.counts_from(now), 1), now.date())
    return (
        f'{_listed(sorted(names[id] for id in first if id in names))} membacanya dulu. '
        f'Setelah dijawab, atau kalau belum dijawab sampai {until}, {others} juga bisa membacanya.'
    )


async def blockers_view(user_id: str) -> dict | None:
    """What this person shared, and what others shared as far as this person may read it. None while switched off."""
    now = datetime.now(WIB)
    async with get_async_db() as db:
        company = await _load(db)
        if not company:
            return None
        recent = (now - _SHOWN_AFTER_END).timestamp()
        rows, unread = [], 0
        for row in await db.scalars(
            select(WiloBlocker)
            .where(or_(WiloBlocker.ended_at.is_(None), WiloBlocker.ended_at >= recent))
            .order_by(WiloBlocker.shared_at)
        ):
            if row.author_id == user_id or user_id in _readers(company, row, now):
                rows.append(row)
            elif row.ended_at is None and user_id in {*company.heads(), *company.leaders(row.author_id)}:
                unread += 1
        items = {
            item.id: item
            for item in await db.scalars(select(WiloItem).where(WiloItem.id.in_({row.item_id for row in rows})))
        }
        askable = _askable(company, user_id)
        names = await names_of(db, {
            *(id for team_id in (None, *askable) for id in _first_readers(company, user_id, team_id)),
            *(
                id for row in rows
                for id in (row.author_id, row.answered_by, *_first_readers(company, row.author_id, row.to_team))
            ),
        })

    shown = []
    for row in rows:
        waiting, item = row.status == 'shared', items.get(row.item_id)
        shown.append({
            'id': row.id,
            'item_id': row.item_id,
            'reason': _reason(company, row),
            'asked': row.to_team is not None,
            'text': row.text,
            'title': item.title if item else None,
            'url': TASK_URL.format(item.source_key.partition(':')[2]) if item else None,
            'mine': row.author_id == user_id,
            'author': names.get(row.author_id, 'Karyawan'),
            'shared_at': row.shared_at,
            'status': row.status,
            'open': row.ended_at is None,
            'late': waiting and _unanswered(company, row, now),
            'waits_for': _listed(sorted(
                names[id] for id in _first_readers(company, row.author_id, row.to_team)
                if id in names and _may_answer(company, row, id, now)
            )),
            'answered_by': names.get(row.answered_by),
            'why': row.why,
            'may_answer': row.ended_at is None and _may_answer(company, row, user_id, now),
        })
    # First what waits for this person's answer, then the other open ones, and what ended last.
    shown.sort(key=lambda row: (not row['open'], not (row['may_answer'] and row['status'] == 'shared')))
    return {
        'reasons': REASONS,
        'audience': _audience(company, user_id, names, now),
        # The divisions they may ask for help, each with who would read it.
        'divisions': [
            {'id': id, 'name': company.teams[id].name, 'audience': _audience(company, user_id, names, now, id)}
            for id in askable
        ],
        'rows': shown,
        # Open ones that this leader may read later. Only the number, so no news is not taken for good news.
        'unread': unread,
    }


def _reason(company: Company, row: WiloBlocker) -> str:
    if not row.to_team:
        return REASONS[row.reason]
    return f'Permintaan ke {company.teams[row.to_team].name if row.to_team in company.teams else "divisi lain"}'


async def share_blocker(
    user_id: str, reason: Reason, text: str, item_id: str | None, audience: str | None, *, to_team: str | None = None,
    draft_id: str | None = None,
) -> None:
    """Save what this person just confirmed, and tell whoever reads it first.

    audience is what they were told. to_team is the division they ask for help. draft_id is what Wilo had kept for them,
    which ends with this.
    """
    from open_webui.models.notifications import emit_changes, insert_notifications

    text = shareable(text, 'Tulis dulu apa yang macet.')
    row = WiloBlocker(
        id=str(uuid4()), author_id=user_id, item_id=item_id, to_team=to_team, reason=reason, text=text, status='shared',
        shared_at=int(time()),
    )
    async with get_async_db() as db:
        company = await _load(db)
        if company and to_team and to_team not in _askable(company, user_id):
            raise BlockerChanged('Kamu tidak bisa meminta bantuan divisi ini.')
        readers = _first_readers(company, user_id, to_team) if company else []
        if not readers:
            raise BlockerChanged('Belum ada pimpinan yang bisa membacanya.')
        names = await names_of(db, {user_id, *readers})
        if audience != _audience(company, user_id, names, datetime.now(WIB), to_team):
            raise BlockerChanged('Yang akan membacanya berubah. Periksa lagi sebelum membagikan.')
        if draft_id is not None:
            # Two taps can arrive together. Only one of them still finds the draft.
            taken = await db.execute(delete(WiloTip).where(
                WiloTip.id == draft_id, WiloTip.author_id == user_id, WiloTip.team_id.is_(None),
                WiloTip.reason.is_not(None),
            ))
            if not taken.rowcount:
                raise BlockerChanged('Draf ini sudah tidak ada.')
        db.add(row)
        try:
            await db.flush()
        except IntegrityError:
            raise BlockerChanged('Hambatan di permintaan ini sudah kamu bagikan.') from None
        author = names.get(user_id, 'Karyawan')
        # Without the text: a message stays in the inbox after the blocker is gone.
        told = await insert_notifications(
            recipients={id: 'system.announcement' for id in readers},
            event_key=f'wilo.blocker:{row.id}',
            data={'message': (
                f'{author} minta bantuan {company.teams[to_team].name}. Lihat di Aktivitas Wilo.' if to_team
                else f'Hambatan dari {author}: {REASONS[reason]}. Jawab di Aktivitas Wilo.'
            )},
            db=db,
        )
        await db.commit()
    await emit_changes(told)
    await asyncio.gather(*(
        send_native_push(reader, f'wilo.blocker:{row.id}', route='team', target={'kind': 'blocker', 'id': row.id})
        for reader in told
    ))


async def answer_blocker(user_id: str, blocker_id: str, answer: Answer, why: str) -> bool:
    """Save a leader's answer, or end it for the one who shared it. False when it is not theirs to answer."""
    from open_webui.models.notifications import emit_changes, insert_notifications

    why = shareable(why, 'Tulis alasannya dulu.') if answer == 'rejected' else None
    now, told = datetime.now(WIB), set()
    async with get_async_db() as db:
        company = await _load(db)
        row = await db.get(WiloBlocker, blocker_id) if company else None
        mine = bool(row) and row.author_id == user_id and answer == 'resolved'
        if not row or not (mine or _may_answer(company, row, user_id, now)):
            return False
        values = {'status': answer}
        if answer != 'confirmed':
            values['ended_at'] = int(now.timestamp())
        if not mine:
            values |= {
                'answered_by': user_id, 'why': why,
                'answered_at': func.coalesce(WiloBlocker.answered_at, int(now.timestamp())),
            }
        # Two leaders can answer at the same moment. The first answer counts, and only Selesai can follow it.
        still = WiloBlocker.ended_at.is_(None) if answer == 'resolved' else WiloBlocker.status == 'shared'
        changed = await db.execute(update(WiloBlocker).where(WiloBlocker.id == blocker_id, still).values(**values))
        if not changed.rowcount:
            raise BlockerChanged('Hambatan ini sudah dijawab.')
        if not mine:
            leader = (await names_of(db, [user_id])).get(user_id, 'Pimpinan')
            what, no = (
                ('permintaanmu', 'tidak bisa membantu permintaanmu') if row.to_team
                else ('hambatanmu', 'menilai ini bukan hambatan')
            )
            told = await insert_notifications(
                recipients={row.author_id: 'system.announcement'},
                event_key=f'wilo.blocker:{row.id}:{answer}',
                data={'message': {
                    'confirmed': f'{leader} mengurus {what}.',
                    'resolved': f'{leader} menandai {what} selesai.',
                    'rejected': f'{leader} {no}. Alasannya ada di Aktivitas Wilo.',
                }[answer]},
                db=db,
            )
        await db.commit()
    await emit_changes(told)
    if row.author_id in told:
        await send_native_push(
            row.author_id, f'wilo.blocker:{blocker_id}:{answer}', route='activity',
            target={'kind': 'blocker', 'id': blocker_id},
        )
    return True


async def brief_blockers(user_id: str, now: datetime) -> str | None:
    """Blockers that wait for this leader's answer. Without the text: a brief stays in the chat after they end."""
    view = await blockers_view(user_id)
    rows = [row for row in view['rows'] if row['may_answer'] and row['status'] == 'shared'] if view else []
    if not rows:
        return None
    lines = [
        f'- {literal_text(row["reason"])}, dari {literal_text(row["author"])}, {age_text(row["shared_at"], now)}'
        for row in rows[:_BRIEF_LINES]
    ]
    if len(rows) > _BRIEF_LINES:
        lines.append(f'- {len(rows) - _BRIEF_LINES} lainnya')
    kinds = sorted({'permintaan' if row['asked'] else 'hambatan' for row in rows})
    return f'Ada {len(rows)} {" atau ".join(kinds)} yang menunggu jawabanmu di Aktivitas:\n\n' + '\n'.join(lines)


async def manage_blocker(
    method: Literal['view', 'share'],
    reason: Reason | None = None,
    text: str = '',
    request: str = '',
    division: str = '',
    tips_read: bool = False,
    __request__=None,
    __user__: dict = None,
    __event_call__: callable = None,
) -> str:
    """
    See what is blocking the team, or help this person share a blocker (hambatan) with their leader.
    Use view for every question about blockers, also when you answered it before. It returns only what this person may
    read.
    Use share as soon as they say that something keeps them from finishing their work and their leader could help, such
    as a number that no longer works, a missing document or a colleague who does not answer. They don't have to ask for
    it, because the card asks them. Search team_tips before that, if you have it. When a colleague already found a way,
    tell them that instead. The head of a division can also use share to ask another division for help, which goes to
    that division's head. The card shows the exact text and who will read it, and nothing is shared until they tap
    Bagikan there. So do not ask for confirmation yourself.
    Write the text as they would, in one or two sentences that their leader understands without this chat: what is stuck
    and what they need. Use only facts they told you. Leave out money, bank accounts, phone numbers and remarks about
    people.

    :param method: view or share
    :param reason: For share. waiting_team, waiting_customer, missing_data, system or other. Not needed with division
    :param text: For share. 300 characters at most
    :param request: For share. The number, or words from the title, of their open V3 request if it is about one
    :param division: For share, only for the head of a division: the other division they ask, by name
    :param tips_read: For share. True after they read the tips from your call before and those did not help
    :return: JSON with the blockers and how many are open per reason, or what happened to the shared one
    """
    try:
        result = await _manage_blocker(
            method, reason, text, request, division, tips_read, __request__, __user__['id'], __event_call__
        )
    except BlockerError as error:
        result = {'shared': False, 'error': str(error)}
    except Exception as error:
        log.warning('Wilo blocker tool failed: %s', type(error).__name__)
        result = {'error': 'Something went wrong. Look at the blockers before trying again.'}
    return JSONCodec.dumps(result, ensure_ascii=False)


async def _manage_blocker(method, reason, text, request, division, tips_read, http_request, user_id, ask) -> dict:
    from open_webui.utils.models import get_available_wilo_model
    from open_webui.utils.wilo_tips import known_tips
    from open_webui.utils.wilo_work import requests_view

    view = await blockers_view(user_id)
    if not view:
        return {'error': 'Blockers are switched off.'}
    if method == 'view':
        return {
            'today': datetime.now(WIB).date().isoformat(),
            'open_per_reason': Counter(row['reason'] for row in view['rows'] if row['open']),
            'open_but_only_their_supervisor_reads_them_yet': view['unread'],
            'blockers': [
                {
                    **{key: row[key] for key in (
                        'reason', 'text', 'author', 'title', 'url', 'status', 'late', 'waits_for', 'answered_by', 'why',
                    )},
                    'since': datetime.fromtimestamp(row['shared_at'], WIB).date().isoformat(),
                }
                for row in view['rows'][:_VIEW_ROWS]
            ],
        }
    if method == 'share' and division.strip():
        return await _ask_division(view, division.strip().casefold(), text, user_id, ask)
    if method != 'share' or reason not in REASONS:
        return {'error': f'Use view, or share with one of these reasons: {", ".join(REASONS)}.'}

    async def open_requests() -> list[dict]:
        user = await Users.get_user_by_id(user_id)
        lists = await requests_view(user, await get_available_wilo_model(http_request, user))
        return lists['open'] if lists else []

    text, item = shareable(text, 'Tulis dulu apa yang macet.'), None
    if words := request.strip().removeprefix('#').casefold():
        opened = await open_requests()
        found = [row for row in opened if row['url'] == TASK_URL.format(words)]
        found = found or [row for row in opened if words in row['title'].casefold()]
        if len(found) != 1:
            why = 'Several open requests match' if found else 'No request matches in the V3 list Wilo can show them now'
            return {
                'shared': False,
                'error': f'{why}. Ask which one they mean, or share it without a request.',
                'found': [row['title'] for row in found],
            }
        [item] = found
    if ask is None:
        return {'shared': False, 'error': 'Sharing a blocker needs the chat to be open in a browser.'}
    if not view['audience']:
        return {'shared': False, 'error': 'Nobody above this person can read it yet. An admin has to add a leader.'}
    if tips_read is not True and (known := await known_tips(user_id, text)):
        return {
            'shared': False, 'known_tips': known,
            'next': 'A colleague may have solved this. Show these tips first, each with its author and date. '
                    'If they do not help, use share again with tips_read set to true.',
        }
    about = f'Permintaan: “{item["title"]}”, judulnya ikut terlihat. ' if item else ''
    if refusal := await _confirm(ask, 'Bagikan hambatan', f'{REASONS[reason]}: “{text}” {about}{view["audience"]}'):
        return refusal
    # The card can stay open for minutes. The request may be closed by now, or their ERP sign-in over.
    if item and not any(row['id'] == item['id'] for row in await open_requests()):
        raise BlockerChanged('Permintaan ini sudah tidak ada di daftarmu.')
    await share_blocker(user_id, reason, text, item['id'] if item else None, view['audience'])
    return {'shared': True, 'readers': view['audience']}


async def _confirm(ask, header: str, question: str) -> dict | None:
    """Show the exact text and who will read it. None when they tapped Bagikan, or else what the model hears."""
    # The card cuts off the text next to a button, so who will read it is part of the question.
    choice = await tapped(ask, confirm_card(
        header, question, ('Bagikan', 'Langsung dikirim.'), ('Ubah', 'Tulis apa yang perlu diubah.'),
        ('Jangan', 'Tidak ada yang dibagikan.'),
    ))
    if choice == 'Ubah':
        return {'shared': False, 'next': 'They want other words. Ask what to change, then use share again.'}
    if choice != 'Bagikan':
        return {'shared': False, 'reason': 'They did not tap Bagikan. Nothing was shared, and the card is closed.'}


async def _ask_division(view: dict, name: str, text: str, user_id: str, ask) -> dict:
    text = shareable(text, 'Tulis dulu apa yang kamu minta.')
    if not view['divisions']:
        return {'shared': False, 'error': 'Only the head of a division can ask another division. Suggest asking their own head.'}
    found = [row for row in view['divisions'] if row['name'].casefold() == name]
    if len(found) > 1:
        return {'shared': False, 'error': 'Two divisions have this name. They can choose the right one in Aktivitas.'}
    if not found:
        names = ', '.join(row['name'] for row in view['divisions'])
        return {'shared': False, 'error': f'Ask which division they mean: {names}.'}
    [chosen] = found
    if ask is None:
        return {'shared': False, 'error': 'Sharing this needs the chat to be open in a browser.'}
    if refusal := await _confirm(ask, f'Minta bantuan {chosen["name"]}', f'“{text}” {chosen["audience"]}'):
        return refusal
    await share_blocker(user_id, 'waiting_team', text, None, chosen['audience'], to_team=chosen['id'])
    return {'shared': True, 'readers': chosen['audience']}
