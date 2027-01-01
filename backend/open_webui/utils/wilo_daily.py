"""Private priorities for this workday, and one evidence-based recap at its end."""

import asyncio
import logging
import re
from collections import OrderedDict
from dataclasses import dataclass, replace
from datetime import date, datetime
from email.utils import parsedate_to_datetime

from sqlalchemy import or_, select

from open_webui.internal.db import get_async_db
from open_webui.models.chats import Chat, Chats, _wilo_chat_id, is_owner_wilo_chat
from open_webui.models.config import Config
from open_webui.models.oauth_sessions import OAuthSessions
from open_webui.models.teams import JOINED, Team, TeamMember, ancestor_teams, descendant_teams
from open_webui.models.wilo import WiloEmployee, WiloItem
from open_webui.runs import has_active_runs
from open_webui.utils import wilo
from open_webui.utils.wilo import (
    NS, WIB, _eligible_servers, _owner_model, _resolve_grant, google_grant_owner, google_grant_version, idle_wilo_leaf,
    literal_text, reads_chats, reload_wilo_chat,
)
from open_webui.utils.wilo_sources import SOURCES, source_modes
from open_webui.utils.wilo_summary import (
    _MEETING, _SOON, _SOURCE_NAMES, _asks_for_money_or_access, _event_title, _evidence_key, _explicit_deadline,
    _id_digest, _source_previews, gmail_thread_url, owned_follow_up, previous_google_snapshot,
    recent_talk,
)
from open_webui.utils.wilo_targets import COMPANY_KEY, DAY, HOLIDAYS_KEY, SOURCE, day_text

log = logging.getLogger(__name__)
_GOOGLE_FRESH = 10 * 60
_GOOGLE_RETRY = 90
_GOOGLE_TIMEOUT = 6
_GOOGLE_IN_FLIGHT = 8
_V3_FRESH = 60 * 60  # The existing worker checks every 30 minutes.
_VISIBLE = {'ready', 'partial'}

_REQUEST = re.compile(
    r'\b(?:tolong|mohon|harap|diminta|please|could you|can you|perlu (?:kamu|anda)|butuh (?:jawaban|persetujuan))\b', re.I
)
_ROUTINE = re.compile(r'^(?:(?:re|fw|fwd):\s*)*(?:undangan|invitation|updated invitation|buletin|newsletter|digest)\b', re.I)
_IMPACT = re.compile(r'\b(?:tertahan|gangguan|diblokir|berhenti|customer menunggu|pelanggan menunggu|blocked|outage)\b', re.I)
_MAIL_DUE = re.compile(
    r'\b(?:tenggat|batas waktu|deadline|due(?: date)?|paling lambat|sebelum|by)\s*[: ]\s*'
    r'(?:(\d{4}-\d{2}-\d{2}|hari ini|besok|today|tomorrow)\b(?:\s+(?:jam|pukul|at)\s+(\d{1,2}[:.][0-5]\d)\b)?'
    r'|(?:jam|pukul|at)\s+(\d{1,2}[:.][0-5]\d)\b)',
    re.I,
)
_CHAT_OPEN = re.compile(r'\b(?:(?:aku|saya) (?:belum|masih perlu|perlu|harus)|ingatkan aku|mau aku tindak lanjuti)\b', re.I)
_CHAT_WORK = re.compile(
    r'\b(?:invoice|tagihan|pembayaran|vendor|customer|pelanggan|rapat|pengiriman|kontainer|permintaan|v3|proposal|revisi)\b',
    re.I,
)
_TOPICS = set('agenda email perlu harus sudah belum untuk dengan tanpa rapat meeting acara undangan jadwal team tim '
              'kamu bisa dari yang akan mohon tolong tindak terkait siap siapkan customer pelanggan work'.split())


@dataclass(frozen=True, slots=True)
class _Check:
    status: str
    checked_at: int | None = None
    at: int = 0  # Includes failed attempts, to bound retries on a polled route.
    binding: tuple[str, str, str] | None = None
    rows: tuple[dict, ...] = ()
    busy: bool = False
    full_at: int | None = None
    attempt_at: int | None = None


# Keep only bounded, actionable projections, not email snippets, sender names, or event details.
_google_cache: OrderedDict[tuple[str, str, date], _Check] = OrderedDict()
_refreshing = set()
_delivering = asyncio.Lock()


def _now():
    return datetime.fromtimestamp(wilo.time_ns() // NS, WIB)


def _midnight(day):
    return int(datetime.combine(day, datetime.min.time(), WIB).timestamp())


def _date_due(day):
    if day:
        return int(datetime.combine(date.fromisoformat(day), datetime.max.time().replace(microsecond=0), WIB).timestamp())
    return None


def _mail_due(preview, text):
    values = set(_MAIL_DUE.findall(text))
    if not values:
        return _date_due(_explicit_deadline(text))
    if len(values) > 1:
        return None  # Several dates without enough context are not one deadline.
    day_text_value, hour_on_day, hour_only = values.pop()
    clock = hour_on_day or hour_only
    try:
        if day_text_value[:1].isdigit():
            day = date.fromisoformat(day_text_value)
        else:
            # An email's "besok" belongs to its sending date, not the day we happen to look.
            sent = preview.get('date', '')
            try:
                moment = datetime.fromisoformat(sent)
            except ValueError:
                moment = parsedate_to_datetime(sent)
            if moment.tzinfo is None:
                return None
            day = moment.astimezone(WIB).date()
            if day_text_value.lower() in ('besok', 'tomorrow'):
                day += DAY
        if not clock:
            return _date_due(day.isoformat())
        hour, minute = map(int, clock.replace('.', ':').split(':'))
        return _midnight(day) + hour * 3600 + minute * 60 if hour < 24 else None
    except (TypeError, ValueError, OverflowError):
        return None


def _mail_row(thread_id, preview, email, owner):
    url = gmail_thread_url(email, thread_id)
    subject, snippet = preview.get('subject', ''), preview.get('snippet', '')
    if not url or preview.get('cc_only') or _ROUTINE.search(subject):
        return None
    due = _mail_due(preview, snippet) or _mail_due(preview, subject)
    if due is None and not _REQUEST.search(snippet) and not _REQUEST.search(subject):
        return None
    key = _id_digest(thread_id)
    return {
        'id': key, 'title': _event_title(subject) or 'Email yang perlu dicek', 'due_at': due, 'url': url,
        'impact': bool(_IMPACT.search(snippet)), 'caution': _asks_for_money_or_access(preview),
        'evidence': _evidence_key(key, snippet, owner),
    }


def remember_google(email, chat_id, toolkit, source, now, page, previous=None, *, day=None, incremental=False):
    """Share authorized, bounded preview results between the brief, alert worker and daily view."""
    owner = source.get('owner')
    if not owner or not source.get('version'):
        return None
    key = (chat_id, toolkit, day or now.date())
    binding = (source['client_id'], owner, source['version'])
    at = int(now.timestamp())
    former = _google_cache.get(key)
    if former and former.binding == binding and former.at > at:
        return former
    prior = former if former and former.binding == binding else None
    if page is None:
        checked_at = prior.checked_at if prior else (previous or {}).get('checked_at')
        check = _Check('unavailable', checked_at, at, binding)
    else:
        rows, truncated, busy = page
        if toolkit == 'gmail':
            window = {
                row['id']: row for row in prior.rows if at - row['checked_at'] < _GOOGLE_FRESH
            } if incremental and prior else {}
            for id, _, preview in rows:
                if row := _mail_row(id, preview, email, owner):
                    window[row['id']] = {**row, 'checked_at': at}
                elif incremental:
                    window.pop(_id_digest(id), None)
            result = tuple(window.values())[-50:]
        else:
            before = dict((previous or {}).get('entries', ()))
            known = {row['id']: row for row in prior.rows} if prior else {}
            result = []
            for id, _, preview in rows:
                if not (id := _id_digest(id)):
                    truncated = True
                    continue
                start = preview['start']
                old = known.get(id)
                prior_start = old['start'] if old else before.get(id, {}).get('start')
                moved = prior_start if prior_start != start else (old or {}).get('previous_start')
                result.append({'id': id, **preview, **({'previous_start': moved} if moved else {})})
            result = tuple(result)
        full_at = (prior.full_at if prior else None) if incremental else at
        partial = truncated or incremental and (full_at is None or at - full_at >= _GOOGLE_FRESH or prior.status == 'partial')
        check = _Check('partial' if partial else 'ready', at, at, binding, result, busy, full_at,
                       prior.attempt_at if incremental and prior else None)
    _cache(key, check)
    return check


def _cache(key, check):
    _google_cache[key] = check
    _google_cache.move_to_end(key)
    while len(_google_cache) > 256 or next(iter(_google_cache.values())).at < check.at - 3600:
        _google_cache.popitem(last=False)


async def _session_binding(user, toolkit, client_id, *, db=None):
    session = await OAuthSessions.get_session_by_provider_and_user_id(client_id, user.id, db=db)
    if session and (version := google_grant_version(session.token, toolkit)):
        owner = google_grant_owner(user.email, session.id, session.token)
        return (client_id, owner, version), session.expires_at
    return None, 0


async def _google_one(request, user, chat, toolkit, connection, now, day):
    key = (chat.id, toolkit, day or now.date())
    if not connection:
        _google_cache.pop(key, None)
        return _Check('off')
    client_id = f'mcp:{connection["info"]["id"]}'
    binding, expires = await _session_binding(user, toolkit, client_id)
    if not binding:
        _google_cache.pop(key, None)
        return _Check('not_connected')
    at = int(now.timestamp())
    prior = _google_cache.get(key)
    if prior and prior.binding != binding:
        _google_cache.pop(key, None)
        prior = None
    recent = prior and 0 <= at - prior.at < (_GOOGLE_FRESH if prior.status in _VISIBLE else _GOOGLE_RETRY)
    usable = recent and prior.status in _VISIBLE and expires > at
    if recent and (prior.status not in _VISIBLE or usable and (
        not request or prior.full_at is not None and 0 <= at - prior.full_at < _GOOGLE_FRESH
    )):
        return prior
    snapshots = chat.meta.get('wilo_activity', {})
    previous = previous_google_snapshot(snapshots, toolkit, binding[1])
    last_check = prior.checked_at if prior else previous.get('checked_at')
    waiting = prior if usable else _Check(
        'stale' if last_check is not None and (not prior or prior.status in _VISIBLE) else 'unavailable', last_check,
    )
    if not request or key in _refreshing or len(_refreshing) >= _GOOGLE_IN_FLIGHT or (
        usable and prior.attempt_at is not None and 0 <= at - prior.attempt_at < _GOOGLE_RETRY
    ):
        return waiting
    _refreshing.add(key)
    try:
        async with asyncio.timeout(_GOOGLE_TIMEOUT):
            source = await _resolve_grant(request, user, toolkit, connection) or {}
            if source.get('version'):
                email = user.email.casefold()
                previous = previous_google_snapshot(snapshots, toolkit, source['owner'])
                page = await _source_previews(source, toolkit, now, email=email, day=day)
                current, expiry = await _session_binding(user, toolkit, client_id)
                expected = (client_id, source['owner'], source['version'])
                if current != expected or expiry <= at:
                    return _Check('not_connected')
                if page is not None:
                    return remember_google(email, chat.id, toolkit, source, now, page, previous, day=day)
                check = _Check('unavailable', last_check, at, expected)
            elif source.get('action'):
                check = _Check('not_connected', at=at, binding=binding)
            else:
                check = _Check('unavailable', last_check, at, binding)
    except TimeoutError:
        check = _Check('unavailable', waiting.checked_at, at, binding)
    finally:
        _refreshing.discard(key)
    if usable and check.status == 'unavailable' and check.binding == prior.binding:
        check = replace(prior, status='partial', attempt_at=at)
    _cache(key, check)
    return check


async def _google(request, user, model, chat, now, day=None):
    names = ('googlecalendar',) if day else _SOURCE_NAMES
    if not (chat.wilo_next_brief_at or 0) > 0:
        return dict.fromkeys(names, _Check('paused'))
    connections = await _eligible_servers(user, model, names)
    checks = await asyncio.gather(*(
        _google_one(request, user, chat, name, connections.get(name), now, day) for name in names
    ))
    # The route may have loaded this chat before someone paused it from another device.
    async with get_async_db() as db:
        enabled = await db.scalar(select(Chat.wilo_next_brief_at).where(Chat.id == chat.id, Chat.user_id == user.id))
    return dict(zip(names, checks, strict=True)) if enabled and enabled > 0 else dict.fromkeys(names, _Check('paused'))


async def _teams(user_id):
    active = (Team.archived_at.is_(None), Team.deleted_at.is_(None))
    async with get_async_db() as db:
        company_id = await Config.get(COMPANY_KEY, db=db)
        scope = ()
        if company_id:
            tree = descendant_teams([company_id])
            scope = (Team.id.in_(select(tree.c.team_id)),)
        joined = (
            select(Team.id.label('team_id'), TeamMember.role)
            .join(TeamMember)
            .where(TeamMember.user_id == user_id, JOINED, *active, *scope)
            .cte()
        )
        chain = ancestor_teams(select(joined.c.team_id))
        rows = (await db.execute(
            select(Team.id, Team.name, Team.parent_id, joined.c.role)
            .outerjoin(joined, joined.c.team_id == Team.id)
            .where(Team.id.in_(select(chain.c.team_id)), *active, *scope)
            .order_by(Team.name, Team.id)
        )).all()

    by_id = {row.id: row for row in rows}
    parents, names, memberships = set(), set(), []
    for row in rows:
        if row.role is None:
            continue
        leader = row.role == 'owner'
        seen = {row.id}
        if row.id != company_id:
            names.add(row.name)
        parent = by_id.get(row.parent_id)
        while parent is not None and parent.id not in seen:
            seen.add(parent.id)
            parents.add(parent.id)
            leader |= parent.role == 'owner'
            if parent.id != company_id:
                names.add(parent.name)
            parent = by_id.get(parent.parent_id)
        memberships.append((row, leader))
    return [
        {'id': row.id, 'name': row.name, 'role': 'leader' if leader else 'member'}
        for row, leader in memberships if row.role == 'owner' or row.id not in parents
    ], names


def _status(name, label, status, checked_at=None):
    return {'id': name, 'label': label, 'status': status, 'checked_at': checked_at}


def _v3_state(requests, now, paused=False):
    if requests is None:
        return 'off', None
    if not requests['signed_in']:
        return 'not_connected', None
    at = requests.get('checked_at') if requests['listed'] else None
    if paused:
        return 'paused', at
    if at is None:
        return 'unavailable', None
    return ('ready' if 0 <= now.timestamp() - at <= _V3_FRESH else 'stale'), at


def _operational_state(source, rows, state, at):
    if state not in _VISIBLE:
        return state, source.get('checked_at') if state == 'stale' and source else None
    if not source:
        # A pre-upgrade database has no coverage for empty sources.
        return ('partial', at) if any(row['checked_at'] == at for row in rows) else ('unavailable', None)
    checked = source.get('checked_at')
    if source['at'] != at:  # V3 was checked, but the operational read was missing or failed as a whole.
        return 'unavailable', checked
    return source['status'], checked


def _prompt(label, prompt):
    return {'kind': 'prompt', 'label': label, 'prompt': prompt}


def _url(label, url):
    return {'kind': 'url', 'label': label, 'url': url}


def _target(kind, id, label):
    return {'kind': kind, 'id': id, 'label': label}


def _urgency(due, now):
    if due is None:
        return 0
    if due < now.timestamp():
        return 41
    if due - now.timestamp() <= 2 * 3600:
        return 47
    if due < _midnight(now.date() + DAY):
        return 32
    if due < _midnight(now.date() + 2 * DAY):
        return 20
    return 7


def _topics(text):
    return {word for word in re.findall(r'\w+', text.casefold()) if len(word) >= 4 and word not in _TOPICS}


def _when(start):
    clock = start[11:16].replace(':', '.')
    return f'jam {clock} WIB' if clock else 'sepanjang hari'


def _mail_due_text(at, now):
    due = datetime.fromtimestamp(at, WIB)
    day = 'hari ini' if due.date() == now.date() else day_text(due.date(), now.date())
    return day if due.second == 59 else f'{day} jam {due:%H.%M} WIB'


def _calendar_rows(check, now):
    if check.status not in _VISIBLE:
        return []
    return [row for row in check.rows if len(row['start']) == 10 or datetime.fromisoformat(row['start']) >= now]


def _mail_owner(mail):
    return mail.binding[1] if mail.binding and mail.status in _VISIBLE else None


def _owned_items(chat, items, owner):
    saved = chat.meta.get('wilo_activity', {}).get('items', ())
    return [item for item in saved if owned_follow_up(item, owner)] if saved else [
        item for item in items if item.get('source') != 'gmail'
    ]


def _visible_items(items, owned):
    ids = {item['id'] for item in owned}
    return [
        item for item in items
        if (item.get('source') != 'gmail' and 'evidence_key' not in item) or item['id'] in ids
    ]


async def google_follow_up_owner(user, model, *, db=None):
    """Return the current verified Gmail grant for saved follow-ups. No provider call."""
    if connection := (await _eligible_servers(user, model, ('gmail',))).get('gmail'):
        binding, expires = await _session_binding(user, 'gmail', f'mcp:{connection["info"]["id"]}', db=db)
        if binding and expires > _now().timestamp():
            return binding[1]
    return None


async def visible_follow_ups(user, model, chat, items):
    """Apply the same grant check to saved rows and their public activity projections."""
    if not any(item.get('source') == 'gmail' or 'evidence_key' in item for item in items):
        return items
    owner = await google_follow_up_owner(user, model) if (chat.wilo_next_brief_at or 0) > 0 else None
    owned = _owned_items(chat, items, owner)
    return _visible_items(items, owned)


def _rank(now, activity, items, mail, calendar, v3_ready, ops, talk=(), *, carry=False):
    ranked = []

    def add(source, id, title, reason, action, base, due=None):
        row = {'source': source, 'id': f'{source}:{id}', 'title': title, 'reason': reason, 'action': action}
        if due is not None:
            row['due_at'] = due
        ranked.append((base + _urgency(due, now), row))
        return row

    if mail.status in _VISIBLE:
        skipped = set(activity.get('dismissed', ())) | {item.get('evidence_key') for item in items if item['done']}
        age_at = mail.checked_at if carry else now.timestamp()
        messages = [row for row in mail.rows if row['evidence'] not in skipped
                    and 0 <= age_at - row['checked_at'] < _GOOGLE_FRESH]
    else:
        messages = []
    meetings = []
    for event in _calendar_rows(calendar, now):
        start, title = event['start'], event.get('title') or 'Agenda tanpa judul'
        due = int(datetime.fromisoformat(start).timestamp()) if len(start) > 10 else None
        previous = event.get('previous_start')
        reason = f'Jadwal berubah dari {_when(previous)} ke {_when(start)}.' if previous else f'Ada agenda {_when(start)}.'
        card = add('googlecalendar', event['id'], title, reason, _prompt(
            'Siapkan agenda', f'Bantu aku siapkan agenda kalender «{title}» ({_when(start)}). Cek jadwal yang terbaru dulu.'
        ), 30 + (10 if previous else 0), due)
        meetings.append((card, _topics(title), previous))

    email_items = {item.get('evidence_key'): item for item in items if not item['done'] and item.get('evidence_key')}
    for row in messages:
        due = row['due_at']
        reason = 'Cuplikan email memuat permintaan kerja.'
        if due is not None:
            reason = f'Tenggat di cuplikan email: {_mail_due_text(due, now)}. Cek apakah permintaannya masih terbuka.'
        if row['caution']:
            reason += ' Cek lewat kontak yang sudah kamu kenal sebelum membayar atau memberi data.'
        title = row['title']
        topics = _topics(title)
        related = next(((card, moved) for card, words, moved in meetings if topics & words), None)
        if related:
            meeting, moved = related
            reason += ' Topiknya mirip dengan agenda yang jadwalnya berubah.' if moved else ' Topiknya mirip dengan agenda di kalender.'
            if 'email' not in meeting['reason']:
                meeting['reason'] += ' Topiknya mirip dengan permintaan di email.'
        # Keep the employee's saved follow-up and its reminder when this email already represents it.
        linked = email_items.pop(row['evidence'], None)
        action = _target('reminder', linked['id'], 'Lihat tindak lanjut') if linked else _url('Buka Gmail', row['url'])
        reminder = linked.get('remind_at') if linked else None
        next_due = min(filter(lambda value: value is not None, (due, reminder)), default=None)
        if reminder and next_due == reminder:
            reason += f' Pengingat kamu: {_mail_due_text(reminder, now)}.'
        add('gmail', row['id'], linked['text'] if linked else title, reason, action,
            34 + 13 * row['impact'] + (12 if related else 0), next_due)

    requests = activity.get('requests') or {}
    blockers = (activity.get('blockers') or {}).get('rows', ())
    blocked = {item['item_id'] for item in blockers if item['open'] and item.get('item_id')}
    if v3_ready and requests.get('since') is not None:
        for row in requests['open']:
            due = _date_due(row.get('due'))
            reason = 'V3 masih mencatat permintaan ini untuk kamu.'
            if row.get('late'):
                reason = 'Tenggatnya sudah lewat dan permintaan masih terbuka di V3.'
            elif due:
                reason = f'Tenggat V3: {day_text(date.fromisoformat(row["due"]), now.date())}.'
            related = next((card for card, words, _ in meetings if _topics(row['title']) & words), None)
            if related:
                reason += ' Topiknya mirip dengan agenda di kalender.'
            stuck = row['id'] in blocked
            if stuck:
                reason += ' Ada hambatan yang dibagikan untuk permintaan ini.'
            add('v3', row['id'], row['title'], reason, _target('request', row['id'], 'Lihat permintaan'),
                39 + 8 * bool(related) + 10 * stuck, due)
        for row in requests['made']:
            if row.get('done_at') is None:
                add('v3', row['id'], row['title'], 'Permintaan yang kamu buat masih terbuka di V3.',
                    _url('Lihat di V3', row['url']), 24)

    for name, rows in ops.items():
        for row in rows:
            base = 55 if SOURCES[name].when == 'urgent' else 35 if name == 'invoice_overdue' else 22
            add(name, row['id'], row['title'], f'{SOURCES[name].title}: {row["note"]}.',
                _url('Lihat di V3', row['url']), base + min(12, 3 * row.get('affected', 0)), _date_due(row.get('due')))

    for item in items:
        if not item['done'] and (not item.get('evidence_key') or item['evidence_key'] in email_items):
            due = item.get('remind_at')
            add('follow_ups', item['id'], item['text'],
                'Waktu pengingat sudah lewat.' if due and due <= now.timestamp() else
                'Ada pengingat yang kamu simpan.' if due else 'Tindak lanjut ini masih terbuka di Wilo.',
                _target('reminder', item['id'], 'Lihat tindak lanjut'), 31, due)

    for item in activity.get('questions') or ():
        if item['answered_at'] is None:
            label = 'Lihat pertanyaan' if item['mine'] else 'Lihat dan jawab'
            reason = 'Pertanyaan kamu masih menunggu jawaban.' if item['mine'] else 'Rekan kamu menunggu jawaban.'
            add('questions', item['id'], item['text'], reason, _target('question', item['id'], label),
                (25 if item['mine'] else 48) + (5 if now.timestamp() - item['asked_at'] >= 86400 else 0))

    for item in blockers:
        if not item['open'] or not (item['mine'] or item['may_answer']):
            continue
        answer = item['may_answer'] and item['status'] == 'shared'
        reason = 'Rekan kamu menunggu tanggapan atas hambatan ini.' if answer else 'Hambatan ini masih terbuka.'
        if item['late']:
            reason += ' Waktu untuk menanggapi sudah lewat.'
        add('blockers', item['id'], item['title'] or item['text'], reason,
            _target('blocker', item['id'], 'Lihat hambatan'), 46 + 10 * answer + 21 * item['late'])

    for thread in talk:
        title = _event_title(thread['title'])
        last = thread['messages'][-1].get('employee', '')
        if title and _CHAT_OPEN.search(last) and _CHAT_WORK.search(last):
            add('chat', thread['id'], title, 'Kamu membahas tindak lanjut di chat. Cek apakah masih perlu diteruskan.',
                _prompt('Lanjutkan chat', f'Bantu aku cek tindak lanjut dari chat berjudul «{title}». Tanyakan kalau konteksnya kurang.'), 18)

    ranked.sort(key=lambda entry: (-entry[0], entry[1].get('due_at', float('inf')), entry[1]['id']))
    return [row for _, row in ranked]


def _quick_actions(teams, team_names, priorities):
    actions = [priorities[0]['action']] if priorities else []
    names = '\n'.join(name.casefold() for name in team_names)
    if any(team['role'] == 'leader' for team in teams):
        actions.append(_prompt('Cek hambatan tim', 'Bantu aku cek hambatan dan pertanyaan tim yang boleh aku lihat. Mana yang perlu aku tanggapi dulu?'))
    if re.search(r'\b(?:finance|keuangan)\b', names):
        actions.append(_prompt('Cek invoice', 'Bantu aku cek invoice yang perlu ditindaklanjuti. Urutkan dari yang paling mendesak.'))
    if re.search(r'\b(?:account management|am|sales)\b', names):
        actions.append(_prompt('Cek tindak lanjut customer', 'Bantu aku cek customer dan permintaan yang perlu aku tindak lanjuti. Jangan kirim pesan.'))
    if re.search(r'\baccount coordinator\b', names):
        actions.append(_prompt('Cek permintaan ke tim lain', 'Bantu aku cek permintaan yang aku buat di V3. Mana yang masih menunggu dan perlu aku cek lagi?'))
    if re.search(r'\b(?:operations?|ops|operasional|gudang)\b', names):
        actions.append(_prompt('Cek pengiriman', 'Bantu aku cek pengiriman dan permintaan V3. Apa yang bisa menahan pekerjaan hari ini?'))
    actions.extend((
        _prompt('Susun kerja hari ini', 'Bantu aku susun prioritas hari ini dari sumber yang boleh kamu cek.'),
        _prompt('Buat pengingat', 'Bantu aku buat pengingat. Tanyakan apa yang perlu kuingat dan kapan.'),
    ))
    return actions[:5]


async def _work_sources(user, chat, activity, now):
    paused = not (chat.wilo_next_brief_at or 0) > 0
    requests = activity.get('requests')
    state, at = _v3_state(requests, now, paused)
    task_state = 'off' if state in _VISIBLE and requests.get('since') is None else state
    sources = [_status('v3', 'Permintaan V3', task_state, at)]
    parts = {group['source']: group['rows'] for group in (requests or {}).get('sources', ()) if not group['testing']}
    checks = chat.meta.get('wilo_activity', {}).get('source_checks', {}).get('checks', {})
    ops = {}
    for name, mode in (await source_modes(user.id)).items():
        if mode != 'on':
            continue
        rows = parts.get(name, ())
        status, checked = _operational_state(checks.get(name), rows, state, at)
        sources.append(_status(name, SOURCES[name].title, status, checked))
        if status in _VISIBLE:
            ops[name] = [row for row in rows if row['checked_at'] == checked]
    return state in _VISIBLE, ops, sources


async def daily_view(user, model, chat, activity, *, request=None) -> dict:
    now = _now()
    now_at = int(now.timestamp())
    private = reads_chats(model) and (chat.wilo_next_brief_at or 0) > 0
    checked, (teams, team_names), work, (_, talk) = await asyncio.gather(
        _google(request, user, model, chat, now), _teams(user.id), _work_sources(user, chat, activity, now),
        recent_talk(user, chat.id, now, True, private_only=True) if private else asyncio.sleep(0, ([], [])),
    )
    sources = [_status(name, _SOURCE_NAMES[name], result.status, result.checked_at) for name, result in checked.items()]
    paused = any(result.status == 'paused' for result in checked.values())
    sources.append(_status('chat', 'Chat pribadi', 'paused' if paused else 'ready' if private else 'off', now_at if private and not paused else None))
    v3_ready, ops, local = work
    sources.extend(local)
    for name, label, available in (
        ('follow_ups', 'Tindak lanjut', True), ('questions', 'Pertanyaan', activity.get('questions') is not None),
        ('blockers', 'Hambatan', activity.get('blockers') is not None),
    ):
        sources.append(_status(name, label, 'ready' if available else 'off', now_at if available else None))
    mail, calendar = checked['gmail'], checked['googlecalendar']
    items = _owned_items(chat, activity.get('items', ()), _mail_owner(mail))
    if 'items' in activity:
        activity['items'] = _visible_items(activity['items'], items)
    raw = chat.meta.get('wilo_activity', {})
    rank_data = {**activity, 'dismissed': raw.get('dismissed', ())}
    priorities = _rank(now, rank_data, items, mail, calendar, v3_ready and not paused, ops if not paused else {}, talk if not paused else ())[:8]
    recap = chat.meta.get('wilo_evening_recap')
    return {
        'priorities': priorities, 'quick_actions': _quick_actions(teams, team_names, priorities), 'sources': sources,
        'teams': teams, 'recap': {key: recap[key] for key in ('message_id', 'posted_at')} if recap else None,
    }


def _working(day, holidays):
    return day.weekday() != 6 and day.isoformat() not in holidays


def _next_workday(day, holidays):
    day += DAY
    while not _working(day, holidays):
        day += DAY
    return day


def _evening(now, holidays):
    return now.hour == 17 and _working(now.date(), holidays)


def _eligible(chat, owner, today):
    return (
        is_owner_wilo_chat(chat, owner) and (chat.wilo_next_brief_at or 0) > 0
        and 'wilo_claim_id' not in chat.meta and (chat.meta.get('wilo_evening_recap') or {}).get('date') != today
    )


async def _finished_requests(db, user_id, first, now, checked_at):
    """A missing task, an older sync, or a poll time is not proof of completion."""
    rows = await db.scalars(select(WiloItem).where(
        WiloItem.user_id == user_id, WiloItem.status == 'done', WiloItem.done_at.between(first, now),
        or_(WiloItem.source_key.startswith(f'{SOURCE}:', autoescape=True), WiloItem.source_key.startswith('v3_made:', autoescape=True)),
        WiloItem.last_seen_at <= checked_at,
    ).order_by(WiloItem.done_at.desc(), WiloItem.id))
    return [row.title for row in rows if row.data.get('resolved_at') == row.done_at]


def _meeting_in_progress(check, now):
    if check.busy:
        return True
    return any(
        event.get('busy')
        and (start := datetime.fromisoformat(event['start'])) - _SOON <= now
        < min(datetime.fromisoformat(event['end']), start + _MEETING)
        for event in check.rows
    )


def _recap(finished, open_work, next_work, tomorrow, now, missing):
    def section(title, rows, empty):
        return f'{title}\n' + ('\n'.join(f'- {literal_text(" ".join(row.split())[:200])}' for row in rows[:4]) if rows else empty)

    return '\n\n'.join(filter(None, (
        'Ini ringkasan kerjamu hari ini.',
        section('Selesai hari ini', finished, 'Aku belum melihat pekerjaan yang tercatat selesai hari ini.'),
        section('Masih perlu dicek atau diteruskan', [row['title'] for row in open_work],
                'Aku belum melihat tindak lanjut yang masih terbuka.'),
        section(f'Prioritas hari kerja berikutnya ({day_text(tomorrow, now.date())})',
                [row['title'] for row in next_work], 'Aku belum melihat prioritas untuk hari kerja berikutnya.'),
        f'Aku tidak bisa cek lengkap: {", ".join(missing)}.' if missing else None,
    )))


async def _deliver(request, owner, holidays):
    from open_webui.utils.wilo_ask import questions_view
    from open_webui.utils.wilo_blockers import blockers_view
    from open_webui.utils.wilo_push import send_native_push
    from open_webui.utils.wilo_work import _erp_sign_in, requests_view

    chat_id = _wilo_chat_id(owner)
    redis = request.app.state.redis
    now = _now()
    today = now.date().isoformat()
    if not _evening(now, holidays) or await has_active_runs(redis, chat_id):
        return
    async with get_async_db() as db:
        chat = await db.get(Chat, chat_id)
        if not _eligible(chat, owner, today) or await idle_wilo_leaf(db, chat) is False:
            return
    user, model = await _owner_model(request, owner)
    if not model:
        return
    google, requests, questions, blockers = await asyncio.gather(
        _google(request, user, model, chat, now), requests_view(user, model), questions_view(owner), blockers_view(owner),
    )
    calendar = google['googlecalendar']
    if calendar.status == 'paused' or _meeting_in_progress(calendar, now):
        return
    next_day = _next_workday(now.date(), holidays)
    next_calendar = (await _google(request, user, model, chat, now, next_day))['googlecalendar'] if calendar.status in _VISIBLE else calendar
    meta = chat.meta.get('wilo_activity', {})
    activity = {'requests': requests, 'questions': questions, 'blockers': blockers, 'dismissed': meta.get('dismissed', ())}
    mail = google['gmail']
    items = _owned_items(chat, (), _mail_owner(mail))
    v3_ready, ops, sources = await _work_sources(user, chat, activity, now)
    open_work = _rank(now, activity, items, mail, _Check('off'), v3_ready, ops)
    next_start = datetime.combine(next_day, datetime.min.time(), WIB)
    next_work = _rank(next_start, activity, items, mail, next_calendar, v3_ready, ops, carry=True)
    missing = [label for name, label in _SOURCE_NAMES.items() if google[name].status not in ('off', 'ready')]
    missing.extend(row['label'] for row in sources if row['status'] not in ('off', 'ready'))
    if next_calendar is not calendar and next_calendar.status not in ('off', 'ready') and 'Google Calendar' not in missing:
        missing.append('Google Calendar')

    # Recheck the local authorization after the reads. A replaced grant cannot authorize the old result.
    current_user, preset = await _owner_model(request, owner)
    if not preset or current_user.email.casefold() != user.email.casefold() or preset.get('info') != model.get('info'):
        return
    connections = await _eligible_servers(current_user, preset)
    grants = {}
    for name, check in (*google.items(), ('googlecalendar', next_calendar)):
        if check.status in _VISIBLE:
            connection = connections.get(name)
            if not connection or f'mcp:{connection["info"]["id"]}' != check.binding[0]:
                return
            grants[name] = check.binding
    signed_in = await _erp_sign_in(current_user, preset) if v3_ready else None
    if v3_ready and (not signed_in or signed_in >= requests['checked_at']):
        return
    async with Chats._chat_transaction(chat_id) as (db, current):
        now = _now()
        if (
            now.date().isoformat() != today or not _evening(now, holidays) or not _eligible(current, owner, today)
            or current.current_message_id != chat.current_message_id or await has_active_runs(redis, chat_id)
            or current.meta.get('wilo_activity', {}).get('items', ()) != meta.get('items', ())
            or (leaf := await idle_wilo_leaf(db, current)) is False
        ):
            return
        at = int(now.timestamp())
        for name, binding in grants.items():
            verified, expires = await _session_binding(current_user, name, binding[0], db=db)
            if verified != binding or expires <= at:
                return
        first = _midnight(now.date())
        finished = [item['text'] for item in items if item['done'] and first <= (item.get('done_at') or 0) <= at]
        finished.extend(
            f'Jawab pertanyaan: {row["text"]}' for row in questions or ()
            if not row['mine'] and first <= (row.get('answered_at') or 0) <= at
        )
        if v3_ready:
            employee = await db.get(WiloEmployee, owner, with_for_update=True)
            if not employee or employee.refused_at is not None or employee.checked_at != requests['checked_at']:
                return
            if requests['since'] is not None:
                finished.extend(await _finished_requests(db, owner, first, at, employee.checked_at))
        content = _recap(list(dict.fromkeys(finished)), open_work, next_work, next_day, now, missing)
        message_id = await Chats.append_wilo_message(db, current, leaf, content, at)
        current.meta = {**current.meta, 'wilo_evening_recap': {'date': today, 'message_id': message_id, 'posted_at': at}}
    await reload_wilo_chat(owner, chat_id, message_id)
    await send_native_push(owner, f'wilo.recap:{message_id}', target={'kind': 'message', 'id': message_id})


async def deliver_evening_briefs(app):
    """Post the recap at 17.00 WIB. Retry busy chats in that hour, without posting twice."""
    from open_webui.utils.automations import _build_request

    now = _now()
    if _delivering.locked() or now.hour != 17 or now.weekday() == 6:
        return
    async with _delivering:
        holidays = frozenset(await Config.get(HOLIDAYS_KEY) or ())
        if not _evening(now, holidays):
            return
        posted = Chat.meta[('wilo_evening_recap', 'date')].as_string()
        async with get_async_db() as db:
            owners = list(await db.scalars(select(Chat.user_id).where(
                Chat.wilo_next_brief_at > 0, or_(posted.is_(None), posted != now.date().isoformat()),
            )))
        limit = asyncio.Semaphore(4)
        request = _build_request(app)

        async def one(owner):
            async with limit:
                try:
                    await _deliver(request, owner, holidays)
                except Exception as error:
                    log.warning('Wilo evening recap failed: %s', type(error).__name__)

        await asyncio.gather(*(one(owner) for owner in owners))
