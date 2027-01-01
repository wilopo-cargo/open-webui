"""Scheduled Company Brain review, with owner-only evidence and explicit approval."""

import asyncio
import logging
from datetime import datetime
from time import time

from fastapi import HTTPException
from open_webui.internal.db import get_async_db
from open_webui.models.access_grants import AccessGrant
from open_webui.models.groups import Groups
from open_webui.models.knowledge import Knowledge
from open_webui.models.teams import JOINED, TeamMember
from open_webui.models.wilo import WiloTip
from open_webui.models.wilo_knowledge import WiloPolicyReview as Review
from open_webui.utils import wilo_knowledge as knowledge, wilo_tips as tips
from open_webui.utils.json_codec import JSONCodec
from open_webui.utils.misc import calculate_sha256_string
from open_webui.utils.wilo import WIB
from open_webui.utils.wilo_policy_model import OVERLAP, WINDOW, Window, compare, dates
from open_webui.utils.wilo_push import send_native_push
from sqlalchemy import and_, case, func, literal, or_, select, update
from sqlalchemy.orm import defer

log = logging.getLogger(__name__)
Revision, Source = knowledge.Revision, knowledge.Source
_running = asyncio.Lock()
_LEASE = 300
_RECHECK = 86400
_NO_REVIEW = 'Tinjauan SOP tidak ditemukan.'
_NO_TIP = 'Tips yang dibagikan tidak ditemukan.'
_WIDER = 'Pembaca koleksi SOP lebih luas daripada pembaca bukti ini.'
_NO_PATCH = 'Belum ada pengganti yang bisa disetujui.'
_PUBLIC = ('user', '*')


def _today(now):
    return datetime.fromtimestamp(now, WIB).date()


def _review_id(*parts):
    return calculate_sha256_string(JSONCodec.dumps(parts))


def _tip_teams(shelf, user_id):
    return [team for team in shelf.company.teams if shelf.reads(user_id, team)] if shelf else []


def _shared_tip():
    return (WiloTip.team_id.is_not(None), WiloTip.shared_at.is_not(None), WiloTip.chat_id.is_(None))


def _verified_tip():
    return (*_shared_tip(), WiloTip.checked_by.is_not(None), WiloTip.wrong_by.is_(None), WiloTip.wrong_why.is_(None))


def _tip_matches_review():
    return (WiloTip.id == Review.tip_id, WiloTip.team_id == Review.tip_team_id, WiloTip.text == Review.tip_text)


async def _tip(db, tip_id, shelf, user_id, *, verified=True):
    return await db.scalar(select(WiloTip).where(
        WiloTip.id == tip_id, WiloTip.team_id.in_(_tip_teams(shelf, user_id)),
        *(_verified_tip() if verified else _shared_tip()),
    ).execution_options(populate_existing=True))


async def get_shared_tip(user_id, tip_id):
    async with get_async_db() as db:
        shelf = await tips._load(db)
        if not (tip := await _tip(db, tip_id, shelf, user_id, verified=False)):
            raise HTTPException(404, _NO_TIP)
        names = await tips.names_of(db, {tip.author_id, tip.checked_by, tip.wrong_by})
        return {
            **tips._told(tip, names), 'mine': tip.author_id == user_id, 'team': shelf.company.teams[tip.team_id].name,
            'shared_at': tip.shared_at, 'checked_by': names.get(tip.checked_by),
            'wrong_by': names.get(tip.wrong_by, 'Karyawan') if tip.wrong_by else None, 'wrong_why': tip.wrong_why,
            'may_check': shelf.corrects(user_id, tip) and user_id != tip.author_id,
            'may_change': shelf.corrects(user_id, tip) or user_id == tip.author_id,
            'can_propose': bool(tip.checked_by and not tip.wrong_by and not tip.wrong_why),
        }


def _official(*columns):
    return knowledge._revisions().with_only_columns(*columns).where(*knowledge._current())


def _reviewable_policy():
    return and_(
        Revision.status.in_(('pending', 'approved')), Revision.observed.is_(True),
        Source.enabled.is_(True), knowledge._live_revision(),
    )


async def _visible_evidence(db, user_id, shelf):
    readable = await knowledge._readable_collection(db, user_id)
    official = _official(Revision.id).where(Revision.id == Review.evidence_revision_id, readable).correlate(Review)
    shared = select(WiloTip.id).where(
        *_tip_matches_review(), *_verified_tip(), WiloTip.team_id.in_(_tip_teams(shelf, user_id)),
    ).correlate(Review)
    return and_(or_(Review.evidence_revision_id.is_(None), official.exists()), or_(Review.tip_id.is_(None), shared.exists()))


def _owner_reviews(user_id):
    return knowledge._revisions().join(Review, Review.revision_id == Revision.id).with_only_columns(
        Review, Revision, Knowledge.name,
    ).where(Knowledge.user_id == user_id)


def _review_rows(user_id, evidence):
    access = _owner_reviews(user_id).with_only_columns(
        Review.id, _reviewable_policy().label('live'), evidence.label('visible'),
    ).subquery()
    query = (
        select(Review, Revision, Knowledge.name, access.c.live, access.c.visible).select_from(Review)
        .join(access, access.c.id == Review.id)
        .join(Revision, Revision.id == Review.revision_id).join(Knowledge, Knowledge.id == Revision.collection_id)
        .options(defer(Revision.text), defer(Review.tip_text))
        .where(or_(access.c.visible, Review.decided_by == user_id))
    )
    return query, and_(Review.status == 'pending', access.c.live)


def _tip_window(tip, shelf, quote=None):
    return Window(
        tip.id, 'Tips tim', shelf.company.teams[tip.team_id].name, tip.shared_at,
        quote if quote is not None else tip.text, tip.text.index(quote) if quote is not None else 0,
    )


def _window_query(offset, *, staged=False):
    return knowledge._revisions().with_only_columns(
        Revision.id, Revision.title, Knowledge.name.label('collection'), Revision.updated_at, Revision.version,
        Revision.content_hash, func.length(Revision.text).label('size'), offset.label('start'),
        func.substr(Revision.text, offset + 1, WINDOW + OVERLAP).label('text'),
        case((offset > 0, func.substr(Revision.text, 1, OVERLAP))).label('context'),
    ).where(_reviewable_policy() if staged else and_(*knowledge._current()))


def _window(row):
    return Window(row.id, row.title, row.collection, row.updated_at, row.text, row.start, row.context, row.version)


async def _grant_pairs(db, collection_id):
    return set((await db.execute(select(AccessGrant.principal_type, AccessGrant.principal_id).where(
        AccessGrant.resource_type == 'knowledge', AccessGrant.resource_id == collection_id, AccessGrant.permission == 'read',
    ))).all())


async def _grant_readers(db, grants):
    users = {id for kind, id in grants if kind == 'user'}
    if groups := [id for kind, id in grants if kind == 'group']:
        members = await Groups.get_group_user_ids_by_ids(groups, db=db, include_inherited=True)
        users.update(user for ids in members.values() for user in ids)
    if teams := [id for kind, id in grants if kind == 'team']:
        users.update(await db.scalars(select(TeamMember.user_id).where(TeamMember.team_id.in_(teams), JOINED)))
    return users


async def _audience_fits(db, review, collection_id, shelf):
    grants = await _grant_pairs(db, collection_id)
    if review.tip_id:
        return _PUBLIC not in grants and all(
            shelf.reads(user, review.tip_team_id) for user in await _grant_readers(db, grants)
        )
    evidence_collection = await db.scalar(select(Revision.collection_id).where(Revision.id == review.evidence_revision_id))
    if evidence_collection == collection_id:
        return True
    evidence_grants = await _grant_pairs(db, evidence_collection)
    if _PUBLIC in evidence_grants:
        return True
    if _PUBLIC in grants:
        return False
    for user_id in await _grant_readers(db, grants - evidence_grants):
        if not await db.scalar(select(Knowledge.id).where(
            Knowledge.id == evidence_collection, await knowledge._readable_collection(db, user_id),
        )):
            return False
    return True


async def _approval_problem(db, review, revision, shelf, today):
    if not review.after or revision.status != 'approved':
        return _NO_PATCH
    if review.effective_date and review.effective_date > today.isoformat():
        return 'Tunggu sampai tanggal perubahan mulai berlaku.'
    if review.expires_on and review.expires_on < today.isoformat():
        return 'Bukti perubahan ini sudah habis masa berlakunya.'
    if not await _audience_fits(db, review, revision.collection_id, shelf):
        return _WIDER
    # Check that the patch changes exactly one occurrence in the whole immutable revision.
    width = len(review.before)
    occurrences = (func.length(Revision.text) - func.length(func.replace(Revision.text, review.before, ''))) // width
    if await db.scalar(select(occurrences).where(Revision.id == revision.id)) != 1:
        return 'Kutipan ada di lebih dari satu bagian. Ubah revisi dari sumber aslinya.'
    return None


def _policy_ref(revision, collection):
    return {
        'id': revision.id, 'title': revision.title, 'collection': collection, 'collection_id': revision.collection_id,
        'version': revision.version, 'updated_at': revision.updated_at,
    }


async def _view(db, row, shelf, today):
    review, revision, collection, current, evidence = row
    pending = review.status == 'pending' and current and evidence
    problem = await _approval_problem(db, review, revision, shelf, today) if pending else None
    return {
        'id': review.id, 'kind': review.kind,
        'status': 'stale' if review.status == 'pending' and not current else review.status,
        'policy': _policy_ref(revision, collection),
        'citations': review.citations if evidence else [],
        'summary': review.summary if evidence else 'Bukti untuk tinjauan ini sudah tidak tersedia.',
        'effective_date': review.effective_date if evidence else None, 'expires_on': review.expires_on if evidence else None,
        'before': review.before if evidence else None, 'after': review.after if evidence else None,
        'can_approve': bool(pending and not problem), 'can_reject': bool(pending), 'approval_blocked_reason': problem,
        'created_at': review.created_at, 'decided_at': review.decided_at, 'decided_by': review.decided_by,
        'reason': review.reason, 'replacement_revision_id': review.replacement_revision_id,
    }


async def list_reviews(user_id, status, limit, offset):
    async with get_async_db() as db:
        shelf = await tips._load(db)
        evidence = await _visible_evidence(db, user_id, shelf)
        query, pending = _review_rows(user_id, evidence)
        query = query.where(pending if status == 'pending' else ~pending)
        total = await db.scalar(query.with_only_columns(func.count()))
        rows = (await db.execute(query.order_by(
            Review.created_at.desc(), Review.id,
        ).offset(offset).limit(limit))).all()
        today = _today(time())
        return {'items': [await _view(db, row, shelf, today) for row in rows], 'total': total, 'limit': limit, 'offset': offset}


async def review_detail(user_id, review_id):
    async with get_async_db() as db:
        shelf = await tips._load(db)
        evidence = await _visible_evidence(db, user_id, shelf)
        query, _ = _review_rows(user_id, evidence)
        row = (await db.execute(query.where(Review.id == review_id))).one_or_none()
        if not row:
            raise HTTPException(404, _NO_REVIEW)
        return await _view(db, row, shelf, _today(time()))


async def propose(user_id, revision_id, tip_id, quote):
    async with get_async_db() as db:
        target = (await db.execute(_official(Revision.collection_id, Revision.owner_id).where(
            Revision.id == revision_id, await knowledge._readable_collection(db, user_id),
        ))).one_or_none()
    if not target:
        raise HTTPException(404, knowledge._NOT_FOUND)
    async with get_async_db() as db:
        if not await knowledge._lock_owner(db, target.collection_id, target.owner_id):
            raise HTTPException(404, knowledge._NOT_FOUND)
        row = (await db.execute(_official(Revision, Knowledge.name).options(defer(Revision.text)).where(
            Revision.id == revision_id, await knowledge._readable_collection(db, user_id),
        ))).one_or_none()
        if not row:
            raise HTTPException(404, knowledge._NOT_FOUND)
        shelf = await tips._load(db)
        tip = await _tip(db, tip_id, shelf, user_id)
        if not tip or not shelf.reads(target.owner_id, tip.team_id):
            raise HTTPException(404, _NO_TIP)
        if not quote.strip():
            raise HTTPException(422, 'Kutip kata-kata dari tips ini.')
        if quote not in tip.text:
            raise HTTPException(409, 'Tips ini sudah berubah. Baca lagi sebelum mengusulkan perubahan.')
        now = int(time())
        id = _review_id('proposal', revision_id, tip.id, tip.team_id, tip.text)
        review = await db.get(Review, id)
        if review is None:
            review = Review(
                id=id, revision_id=revision_id, tip_id=tip.id, tip_team_id=tip.team_id, tip_text=tip.text,
                requested_by=user_id, kind='proposal', status='pending',
                summary='Aku sedang mencocokkan kutipan tips dengan SOP. Tips ini belum menjadi aturan resmi.',
                citations=[_tip_window(tip, shelf).cite(quote)], created_at=now, next_check_at=now,
            )
            db.add(review)
        if user_id == target.owner_id:
            result = await _view(db, (review, *row, True, True), shelf, _today(now))
        else:
            # A repeated request must not disclose the owner's work or decision.
            result = {
                'id': id, 'kind': 'proposal', 'status': 'pending', 'created_at': review.created_at,
                'summary': 'Usulan tips sudah dikirim ke pemilik SOP.',
                'policy': _policy_ref(*row), 'citations': [_tip_window(tip, shelf).cite(quote)],
                'can_approve': False, 'can_reject': False, 'approval_blocked_reason': None,
                'before': None, 'after': None, 'effective_date': None, 'expires_on': None,
                'reason': None, 'decided_by': None, 'decided_at': None, 'replacement_revision_id': None,
            }
        await db.commit()
        return result


async def decide_review(user_id, review_id, decision, reason):
    async with get_async_db() as db:
        collection_id = await db.scalar(_owner_reviews(user_id).with_only_columns(Revision.collection_id).where(
            Review.id == review_id,
        ))
    if not collection_id:
        raise HTTPException(404, _NO_REVIEW)
    async with get_async_db() as db:
        if not await knowledge._lock_owner(db, collection_id, user_id):
            raise HTTPException(404, _NO_REVIEW)
        owned = _owner_reviews(user_id).where(Review.id == review_id)
        review = (await db.execute(owned.with_only_columns(Review).options(defer(Review.tip_text)))).scalar_one_or_none()
        if not review:
            raise HTTPException(404, _NO_REVIEW)
        await knowledge._lock_revision_files(db, [id for id in (review.revision_id, review.evidence_revision_id) if id])
        if review.tip_id:
            await db.execute(select(WiloTip.id).where(WiloTip.id == review.tip_id).with_for_update())
        shelf = await tips._load(db)
        evidence = await _visible_evidence(db, user_id, shelf)
        row = (await db.execute(owned.options(defer(Review.tip_text)).where(
            evidence, Review.status == 'pending', _reviewable_policy(),
        ))).one_or_none()
        if not row:
            raise HTTPException(409, knowledge._CHANGED)
        _, revision, collection = row
        now = int(time())
        if decision == 'approve':
            if problem := await _approval_problem(db, review, revision, shelf, _today(now)):
                raise HTTPException(409, problem)
            await db.refresh(revision, ['text'])
            review.replacement_revision_id = await knowledge._approve_amendment(db, revision, review.before, review.after, user_id, reason)
        review.status = 'approved' if decision == 'approve' else 'rejected'
        review.reason, review.decided_by, review.decided_at, review.next_check_at = reason, user_id, now, None
        result = await _view(db, (review, revision, collection, True, True), shelf, _today(now))
        await db.commit()
        return result


async def _notify(owner_id, kind, id):
    await send_native_push(owner_id, f'wilo.knowledge.{kind}:{id}', route='knowledge', target={'kind': kind, 'id': id})


async def _notify_pending(now):
    async with get_async_db() as db:
        pending = knowledge._revisions().with_only_columns(Revision.id).where(
            _reviewable_policy(), Revision.status == 'pending', Revision.policy_notified_at.is_(None),
        ).order_by(Revision.created_at, Revision.id).limit(10)
        rows = (await db.execute(update(Revision).where(Revision.id.in_(pending), Revision.policy_notified_at.is_(None))
                                 .values(policy_notified_at=now).returning(Revision.id, Revision.owner_id))).all()
        await db.commit()
    for id, owner_id in rows:
        await _notify(owner_id, 'revision', id)


async def _claim_proposal(now):
    async with get_async_db() as db:
        due = (await db.execute(select(Review.id, Revision.owner_id).join(Revision, Revision.id == Review.revision_id)
                                .where(Review.next_check_at <= now).order_by(Review.next_check_at, Review.id).limit(1))).first()
        if due and await db.scalar(update(Review).where(Review.id == due.id, Review.next_check_at <= now)
                                   .values(next_check_at=now + _LEASE).returning(Review.id)):
            await db.commit()
            return due
    return None


async def _prepare_proposal(app, due, now):
    id, owner = due
    lease, today = now + _LEASE, _today(now)
    async with get_async_db() as db:
        review = await db.get(Review, id)
        if not review or review.next_check_at != lease:
            return
        shelf = await tips._load(db)
        queue = _owner_reviews(owner).where(Review.id == id, *knowledge._current(), await _visible_evidence(db, owner, shelf))
        row = (await db.execute(queue.with_only_columns(Revision.collection_id))).one_or_none()
        if not row:
            await db.execute(update(Review).where(Review.id == id, Review.next_check_at == lease)
                             .values(status='stale', next_check_at=None))
            await db.commit()
            return
        target = (await db.execute(_window_query(literal(review.scan_offset)).where(Revision.id == review.revision_id))).one_or_none()
        if not target:
            return
        tip = await _tip(db, review.tip_id, shelf, owner)
        if not tip or tip.text != review.tip_text or tip.team_id != review.tip_team_id:
            return
        quote = review.citations[0]['quote']
        evidence = _tip_window(tip, shelf, quote)
        collection_id = row.collection_id
    proposed = await compare(app, owner, _window(target), evidence, today, explicit=True)
    more = target.size > target.start + len(target.text)
    if proposed is None and more:
        values = {'scan_offset': target.start + WINDOW, 'next_check_at': now}
    elif proposed is not None and proposed['after']:
        values = {**proposed, 'kind': 'proposal', 'next_check_at': None}
    else:
        values = {
            'next_check_at': None, 'summary': 'Aku belum menemukan perubahan SOP yang didukung kutipan ini. Tips ini belum menjadi aturan resmi.',
        }
    async with get_async_db() as db:
        if not await knowledge._lock_owner(db, collection_id, owner):
            return
        shelf = await tips._load(db)
        current = _owner_reviews(owner).with_only_columns(Review.id).where(
            Review.id == id, *knowledge._current(), await _visible_evidence(db, owner, shelf),
        )
        saved = await db.scalar(update(Review).where(Review.id.in_(current), Review.next_check_at == lease)
                                .values(**values).returning(Review.id))
        await db.commit()
    if saved and values['next_check_at'] is None:
        await _notify(owner, 'proposal', id)


async def _claim_policy(now):
    async with get_async_db() as db:
        row = (await db.execute(knowledge._revisions().with_only_columns(
                                    Revision.id, Revision.owner_id, Revision.collection_id, Revision.policy_review_cursor,
                                ).where(_reviewable_policy(), Revision.next_policy_review_at <= now)
                                .order_by(Revision.next_policy_review_at, Revision.id).limit(1))).first()
        if row and await db.scalar(update(Revision).where(Revision.id == row.id, Revision.next_policy_review_at <= now)
                                   .values(next_policy_review_at=now + _LEASE).returning(Revision.id)):
            await db.commit()
            return row
    return None


async def _invalidated_evidence(db, revision_id, user_id):
    # Only amendments based on the current file carry the earlier proposed edits forward.
    lineage = select(Revision.id, Revision.anchor_revision_id, Revision.replaces_revision_id).where(
        Revision.id == revision_id, Revision.anchor_revision_id.is_not(None),
    ).cte('amendment_lineage', recursive=True)
    lineage = lineage.union_all(select(Revision.id, Revision.anchor_revision_id, Revision.replaces_revision_id).join(
        lineage, and_(Revision.id == lineage.c.replaces_revision_id, Revision.anchor_revision_id == lineage.c.anchor_revision_id),
    ))
    published = select(Review.id).where(Review.replacement_revision_id.in_(select(lineage.c.id)))
    if not await db.scalar(published.limit(1)):
        return False
    return bool(await db.scalar(published.where(~(await _visible_evidence(db, user_id, await tips._load(db)))).limit(1)))


async def _report_evidence_change(due, now):
    id = _review_id('evidence_changed', due.id)
    async with get_async_db() as db:
        if await db.get(Review, id) or not await _invalidated_evidence(db, due.id, due.owner_id):
            return
    async with get_async_db() as db:
        if not await knowledge._lock_owner(db, due.collection_id, due.owner_id) or await db.get(Review, id):
            return
        if not await db.scalar(_official(Revision.id).where(Revision.id == due.id)):
            return
        if not await _invalidated_evidence(db, due.id, due.owner_id):
            return
        db.add(Review(
            id=id, revision_id=due.id, kind='stale', status='pending', created_at=now, citations=[],
            summary='Bukti untuk perubahan ini sudah tidak tersedia atau berubah. SOP ini masih resmi. Tinjau kembali perubahannya.',
        ))
        await db.commit()
    await _notify(due.owner_id, 'policy', id)


async def _scan_policy(app, due, now):
    # ponytail: one pair per tick, all readable pairs over time. Use semantic candidate retrieval if the corpus grows.
    today = _today(now)
    offset, stage, last_id, last_offset = due.policy_review_cursor or (0, 'date', '', 0)
    if stage == 'date' and offset == 0:
        await _report_evidence_change(due, now)
    candidate = tip = tip_window = None
    async with get_async_db() as db:
        target = (await db.execute(_window_query(literal(offset), staged=True).where(Revision.id == due.id))).one_or_none()
        if not target:
            return
        policy = _window(target)
        if stage == 'date' and not any(day < today for day in dates(target.text)):
            stage = 'tip'
        if stage == 'policy':
            start = case((Revision.id == last_id, last_offset), else_=0)
            candidate = (await db.execute(_window_query(start).where(
                await knowledge._readable_collection(db, due.owner_id), Revision.id != due.id,
                Revision.content_hash != target.content_hash,
                Revision.id >= last_id if last_offset else Revision.id > last_id,
            ).order_by(Revision.id).limit(1))).first()
            if not candidate:
                stage = 'done'
        if stage == 'tip':
            shelf = await tips._load(db)
            tip = await db.scalar(select(WiloTip).where(
                *_verified_tip(), WiloTip.team_id.in_(_tip_teams(shelf, due.owner_id)), WiloTip.id > last_id,
            ).order_by(WiloTip.id).limit(1))
            if tip:
                tip_window = _tip_window(tip, shelf)
    result = None
    if stage == 'date':
        result = await compare(app, due.owner_id, policy, None, today)
        cursor = [offset, 'tip', '', 0]
    elif candidate:
        result = await compare(app, due.owner_id, policy, _window(candidate), today)
        more = candidate.size > candidate.start + len(candidate.text)
        cursor = [offset, 'policy', candidate.id, candidate.start + WINDOW if more else 0]
    elif tip:
        result = await compare(app, due.owner_id, policy, tip_window, today)
        cursor = [offset, 'tip', tip.id, 0]
    else:
        if stage == 'tip':
            cursor = [offset, 'policy', '', 0]
        else:
            cursor = [offset + WINDOW, 'date', '', 0] if target.size > offset + len(target.text) else None
    await _save_scan(due, now, cursor, result, candidate.id if candidate else None, tip)


async def _save_scan(due, now, cursor, result, evidence_id, tip):
    notify = None
    async with get_async_db() as db:
        if not await knowledge._lock_owner(db, due.collection_id, due.owner_id):
            return
        saved = await db.scalar(update(Revision).where(
            Revision.id.in_(knowledge._revisions().with_only_columns(Revision.id).where(
                Revision.id == due.id, _reviewable_policy(),
            )), Revision.next_policy_review_at == now + _LEASE,
        ).values(policy_review_cursor=cursor, next_policy_review_at=now if cursor else now + _RECHECK).returning(Revision.id))
        if not saved:
            return
        evidence = None
        if result and evidence_id:
            evidence = (await db.execute(_official(Revision.id, Revision.owner_id).where(
                Revision.id == evidence_id, await knowledge._readable_collection(db, due.owner_id),
            ))).one_or_none()
            if not evidence:
                result = None
        if result and tip:
            live = await _tip(db, tip.id, await tips._load(db), due.owner_id)
            if not live or live.text != tip.text or live.team_id != tip.team_id:
                result = None
        if result:
            kind = result['kind']
            stamp = evidence_id if evidence_id else (tip.id, tip.team_id, tip.text) if tip else result['expires_on']
            id = _review_id(kind, *sorted((due.id, evidence.id))) if (
                kind == 'conflict' and evidence and evidence.owner_id == due.owner_id
            ) else _review_id(kind, due.id, stamp)
            if not await db.get(Review, id):
                db.add(Review(
                    id=id, revision_id=due.id, evidence_revision_id=evidence_id, tip_id=tip.id if tip else None,
                    tip_team_id=tip.team_id if tip else None, tip_text=tip.text if tip else None,
                    status='pending', created_at=now, **result,
                ))
                notify = id
        await db.commit()
    if notify:
        await _notify(due.owner_id, 'policy', notify)


async def review_due_policies(app):
    """Notify owners and review at most one queued proposal and one source pair each run."""
    if not knowledge.knowledge_configured() or _running.locked():
        return
    async with _running:
        now = int(time())
        await _notify_pending(now)
        for claim, process in ((_claim_proposal, _prepare_proposal), (_claim_policy, _scan_policy)):
            if due := await claim(now):
                try:
                    await process(app, due, now)
                except Exception as error:
                    # A failed review leaves its lease for retry. Do not log model responses or document text.
                    log.warning('Wilo policy review failed: %s', type(error).__name__)
