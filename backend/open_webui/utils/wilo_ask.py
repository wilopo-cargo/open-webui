"""Questions between colleagues: one person asks another through Wilo, and only those two read it."""

import logging
from datetime import datetime, timedelta
from time import time
from typing import Literal
from uuid import uuid4

from sqlalchemy import delete, or_, select, update

from open_webui.internal.db import get_async_db
from open_webui.models.chats import Chat
from open_webui.models.config import Config
from open_webui.models.users import User
from open_webui.models.wilo import WiloQuestion
from open_webui.utils.json_codec import JSONCodec
from open_webui.utils.wilo import WIB, literal_text
from open_webui.utils.wilo_blockers import BlockerChanged, BlockerError, shareable
from open_webui.utils.wilo_push import send_native_push
from open_webui.utils.wilo_targets import age_text, confirm_card, names_of, tapped

log = logging.getLogger(__name__)

QUESTIONS_KEY = 'wilo.questions'
_BRIEF_LINES = 5
_SHOWN_AFTER_ANSWER = timedelta(days=7)
_GONE = 'Mantan karyawan'


async def questions_view(user_id: str) -> list[dict] | None:
    """What waits for this person's answer, what they asked, and what was answered lately. None while switched off."""
    if not await Config.get(QUESTIONS_KEY):
        return None
    recent = (datetime.now(WIB) - _SHOWN_AFTER_ANSWER).timestamp()
    async with get_async_db() as db:
        rows = list(await db.scalars(
            select(WiloQuestion)
            .where(
                or_(WiloQuestion.author_id == user_id, WiloQuestion.to_user_id == user_id),
                or_(WiloQuestion.answered_at.is_(None), WiloQuestion.answered_at >= recent),
            )
            .order_by(WiloQuestion.asked_at, WiloQuestion.id)
        ))
        names = await names_of(db, {id for row in rows for id in (row.author_id, row.to_user_id)})
    # What they can do something about comes first, and what was answered comes last with the newest on top.
    rows.sort(key=lambda row: (row.answered_at is not None, row.to_user_id != user_id, -(row.answered_at or 0)))
    return [
        {
            'id': row.id, 'text': row.text, 'mine': row.author_id == user_id,
            'person': names.get(row.to_user_id if row.author_id == user_id else row.author_id, _GONE),
            'asked_at': row.asked_at, 'answer': row.answer, 'answered_at': row.answered_at,
        }
        for row in rows
    ]


async def _colleagues(db, user_id: str, name: str) -> list[tuple[str, str, str]]:
    """Who can be meant by this name: ID, full name and email of people who use Wilo. An exact name wins."""
    rows = [tuple(row) for row in await db.execute(
        select(User.id, User.name, User.email).join(Chat, Chat.user_id == User.id)
        .where(Chat.wilo_next_brief_at.is_not(None), User.role.in_(['user', 'admin']), User.id != user_id)
        .order_by(User.name, User.email)
    )]
    words = name.casefold().split()
    exact = [row for row in rows if name.casefold() in (row[1].casefold(), row[2].casefold())]
    return exact or [row for row in rows if words and all(word in row[1].casefold().split() for word in words)]


async def ask(user_id: str, to_user_id: str, text: str) -> None:
    """Send what this person just confirmed."""
    from open_webui.models.notifications import emit_changes, insert_notifications

    row = WiloQuestion(
        id=str(uuid4()), author_id=user_id, to_user_id=to_user_id, text=shareable(text, 'Tulis dulu pertanyaannya.'),
        asked_at=int(time()),
    )
    async with get_async_db() as db:
        db.add(row)
        author = (await names_of(db, [user_id])).get(user_id, _GONE)
        # Without the text: a message stays in the inbox after the question is gone.
        told = await insert_notifications(
            recipients={to_user_id: 'system.announcement'}, event_key=f'wilo.question:{row.id}',
            data={'message': f'{author} bertanya lewat Wilo. Jawab di Aktivitas Wilo.'}, db=db,
        )
        await db.commit()
    await emit_changes(told)
    if to_user_id in told:
        await send_native_push(
            to_user_id, f'wilo.question:{row.id}', route='decisions', target={'kind': 'question', 'id': row.id},
        )


async def answer(user_id: str, question_id: str, text: str) -> bool:
    """Send an answer back to whoever asked. False when the question is not theirs to answer, or gone."""
    from open_webui.models.notifications import emit_changes, insert_notifications

    text = shareable(text, 'Tulis dulu jawabannya.')
    async with get_async_db() as db:
        row = await db.get(WiloQuestion, question_id)
        if not row or row.to_user_id != user_id or not await Config.get(QUESTIONS_KEY, db=db):
            return False
        changed = await db.execute(
            update(WiloQuestion).where(WiloQuestion.id == question_id, WiloQuestion.answered_at.is_(None))
            .values(answer=text, answered_at=int(time()))
        )
        if not changed.rowcount:
            raise BlockerChanged('Pertanyaan ini sudah kamu jawab.')
        name = (await names_of(db, [user_id])).get(user_id, _GONE)
        told = await insert_notifications(
            recipients={row.author_id: 'system.announcement'}, event_key=f'wilo.question:{row.id}:answer',
            data={'message': f'{name} menjawab pertanyaanmu. Lihat di Aktivitas Wilo.'}, db=db,
        )
        await db.commit()
    await emit_changes(told)
    if row.author_id in told:
        await send_native_push(
            row.author_id, f'wilo.question:{question_id}:answer', route='decisions',
            target={'kind': 'question', 'id': question_id},
        )
    return True


async def take_back(user_id: str, question_id: str) -> bool:
    """Remove a question that nobody answered yet. False when it is not theirs, or answered meanwhile."""
    async with get_async_db() as db:
        removed = await db.execute(delete(WiloQuestion).where(
            WiloQuestion.id == question_id, WiloQuestion.author_id == user_id, WiloQuestion.answered_at.is_(None)
        ))
        await db.commit()
    return bool(removed.rowcount)


async def brief_questions(user_id: str, now: datetime) -> str | None:
    """Colleagues who wait for this person. Without the questions, because a brief stays in the chat."""
    rows = [row for row in await questions_view(user_id) or () if not row['mine'] and not row['answered_at']]
    if not rows:
        return None
    lines = [f'- dari {literal_text(row["person"])}, {age_text(row["asked_at"], now)}' for row in rows[:_BRIEF_LINES]]
    if len(rows) > _BRIEF_LINES:
        lines.append(f'- {len(rows) - _BRIEF_LINES} lainnya')
    return f'Ada {len(rows)} pertanyaan dari teman yang menunggu jawabanmu di Aktivitas:\n\n' + '\n'.join(lines)


async def ask_colleague(
    method: Literal['view', 'ask', 'answer'],
    person: str = '',
    text: str = '',
    question_id: str = '',
    __user__: dict = None,
    __event_call__: callable = None,
) -> str:
    """
    Ask a colleague something for this person, or answer what a colleague asked them. Both go through Wilo.
    Use ask when they need to know something from one colleague. Use answer after view gave you the question's ID.
    Both show a card with the exact text and who gets it, and nothing is sent until they tap Kirim there. So do not ask
    for confirmation yourself. Write the text as they would, in one or two sentences, with only facts they told you.
    Leave out money, bank accounts, phone numbers and remarks about people.
    It is not for work that has to be done, such as a revision. That is a request in V3.

    :param method: view, ask or answer
    :param person: For ask. The colleague's name or email address
    :param text: For ask and answer. 300 characters at most
    :param question_id: For answer. The ID from view
    :return: JSON with the questions, or what happened
    """
    try:
        result = await _ask_colleague(method, person.strip(), text, question_id, __user__['id'], __event_call__)
    except BlockerError as error:
        result = {'sent': False, 'error': str(error)}
    except Exception as error:
        log.warning('Wilo question tool failed: %s', type(error).__name__)
        result = {'error': 'Something went wrong. Look at the questions before trying again.'}
    return JSONCodec.dumps(result, ensure_ascii=False)


async def _ask_colleague(method: str, person: str, text: str, question_id: str, user_id: str, call) -> dict:
    rows = await questions_view(user_id)
    if rows is None:
        return {'error': 'Questions between colleagues are switched off.'}
    if method == 'view':
        return {'questions': [
            {
                'id': row['id'], 'from': 'this person' if row['mine'] else row['person'],
                'to': row['person'] if row['mine'] else 'this person', 'text': row['text'], 'answer': row['answer'],
                'since': datetime.fromtimestamp(row['asked_at'], WIB).date().isoformat(),
            }
            for row in rows
        ]}
    if method == 'answer':
        row = next((row for row in rows if row['id'] == question_id and not row['mine'] and not row['answered_at']), None)
        if not row:
            return {'sent': False, 'error': 'No open question has this ID. Use view first.'}
        text = shareable(text, 'Tulis dulu jawabannya.')
        header, who = f'Jawab {row["person"]}', row['person']
        about = f'Pertanyaannya: “{row["text"]}” Jawabanmu: '
    elif method == 'ask':
        async with get_async_db() as db:
            found = await _colleagues(db, user_id, person)
        if len(found) != 1:
            return {
                'sent': False,
                'error': 'Several people have this name. Ask which one they mean, and use the email address.' if found
                else 'Nobody who uses Wilo has this name. They can ask this colleague in another way.',
                'found': [f'{name} ({email})' for _, name, email in found[:10]],
            }
        [(to_user_id, name, email)] = found
        text = shareable(text, 'Tulis dulu pertanyaannya.')
        header, who, about = f'Tanya {name}', f'{name} ({email})', ''
    else:
        return {'error': 'Use view, ask or answer.'}
    if call is None:
        return {'sent': False, 'error': 'This needs the chat to be open in a browser.'}
    choice = await tapped(call, confirm_card(
        header, f'{about}“{text}” Hanya {who} yang bisa membacanya, di Wilo.', ('Kirim', 'Langsung dikirim.'),
        ('Ubah', 'Tulis apa yang perlu diubah.'), ('Jangan', 'Tidak ada yang dikirim.'),
    ))
    if choice == 'Ubah':
        return {'sent': False, 'next': 'They want other words. Ask what to change, then try again.'}
    if choice != 'Kirim':
        return {'sent': False, 'reason': 'They did not tap Kirim. Nothing was sent, and the card is closed.'}
    if method == 'ask':
        await ask(user_id, to_user_id, text)
    elif not await answer(user_id, question_id, text):
        raise BlockerChanged('Pertanyaan ini sudah tidak ada.')
    return {'sent': True, 'to': who}
