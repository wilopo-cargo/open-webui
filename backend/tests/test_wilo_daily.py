"""Daily priorities and the recap, with disposable work, clocks and Google grants."""

import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
from collections import OrderedDict
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_wilo_sources import Shop, row  # noqa: E402
from test_wilo_work import DAY, HOUR, START, World  # noqa: E402


def test_wilo_daily():
    subprocess.run([sys.executable, str(Path(__file__).resolve())], check=True)


def _source(activity, name):
    return next(row for row in activity['daily']['sources'] if row['id'] == name)


async def _activity(world, user='alice'):
    response = await world.request('GET', '/chats/wilo/activity', user)
    assert response.status_code == 200, response.text
    return response.json()


async def _priorities():
    from open_webui.models.chat_messages import ChatMessage
    from open_webui.models.chats import Chat, _wilo_chat_id
    from open_webui.models.config import Config
    from open_webui.models.oauth_sessions import OAuthSessions
    from open_webui.models.shared_chats import SharedChat
    from open_webui.models.teams import Team, TeamMember
    from open_webui.models.wilo import WiloQuestion
    from open_webui.utils import wilo, wilo_daily, wilo_summary

    async with Shop() as world:
        now = int(START.timestamp())
        await Config.upsert({'wilo.questions': True})
        async with world.db() as db:
            db.add(Team(id='finance', user_id='alice', name='Finance', created_at=now, updated_at=now))
            await db.flush()
            db.add(TeamMember(id='member', team_id='finance', user_id='alice', role='owner', created_at=now, updated_at=now))
            db.add_all((
                WiloQuestion(id='pending', author_id='bob', to_user_id='alice', text='Perlu konfirmasi biaya', asked_at=now),
                WiloQuestion(id='private', author_id='bob', to_user_id='carol', text='Bukan untuk Alice', asked_at=now),
            ))
            for chat_id, title, owner in (
                ('daily-private', 'Pemeriksaan vendor', 'alice'),
                ('daily-shared', 'Chat yang dibagikan', 'alice'),
                ('daily-foreign', 'Chat orang lain', 'bob'),
            ):
                db.add(Chat(id=chat_id, user_id=owner, title=title, chat={}, created_at=now - 3600, updated_at=now,
                            current_message_id='last', meta={}))
                db.add(ChatMessage(id=f'{chat_id}-last', chat_id=chat_id, user_id=owner, role='user',
                                   content='Aku belum menyiapkan invoice untuk vendor.', created_at=now, updated_at=now))
            await db.flush()
            db.add(SharedChat(id='daily-share', chat_id='daily-shared', user_id='alice', chat={}, created_at=now, updated_at=now))
            await db.commit()
        await world.switch(container_delayed='on', invoice_due='on')
        world.erp.give('101', 'container_delayed', row(22, label='Kontainer T22', state='Tertahan', count=4))
        world.erp.truncated.add('container_delayed')
        world.erp.give('101', 'invoice_due')  # An empty, complete read is still a successful check.
        world.erp.assign(23, '101', START - DAY, 'Cek jadwal kapal')
        await world.check()

        ready = {}
        for name, scope in (('gmail', 'gmail.readonly'), ('googlecalendar', 'calendar.events.readonly')):
            token = {'access_token': name, 'refresh_token': f'{name}-refresh', 'scope': f'openid email {scope}',
                     'expires_at': now + 4 * 3600}
            session = await OAuthSessions.create_session('alice', f'mcp:{name}', token)
            ready[name] = {
                'owner': wilo.google_grant_owner('alice@example.test', session.id, token),
                'version': wilo.google_grant_version(token, name), 'client_id': session.provider,
                'access_token': token['access_token'],
            }
        provider_id = ready['gmail']['client_id']
        gchat = _wilo_chat_id('alice')
        subject = 'Manifes Merapi untuk vendor'
        snippet = 'Tolong kirim manifes sebelum jam 10.30. Customer menunggu.'
        mail_id = 'fd00000000000021'
        mail = {'subject': subject, 'date': START.isoformat(), 'snippet': snippet,
                'sender': 'vendor@example.invalid', 'outside': True}
        event = {'start': (START + 4 * HOUR).isoformat(), 'end': (START + 5 * HOUR).isoformat(), 'title': 'Rapat manifes Merapi'}
        evidence = wilo_summary._evidence_key(wilo_summary._id_digest(mail_id), snippet, ready['gmail']['owner'])
        async with world.db() as db:
            chat = await db.get(Chat, gchat)
            activity = chat.meta.get('wilo_activity', {})
            items = [
                {'id': 'manual', 'text': 'Buat catatan vendor', 'done': False, 'created_at': now},
                {'id': 'from-mail', 'text': 'Kirim manifes Merapi', 'done': False, 'created_at': now,
                 'evidence_key': evidence, 'gmail_grant': ready['gmail']['owner']},
                {'id': 'other-grant', 'text': 'Email akun lama', 'done': False, 'created_at': now,
                 'evidence_key': 'old', 'gmail_grant': 'previous-owner'},
            ]
            chat.meta = {**chat.meta, 'wilo_activity': {**activity, 'items': items}}
            await db.commit()
        # The evening and daily view can reuse today's verified email without reading it again.
        wilo_daily.remember_google('alice@example.test', gchat, 'gmail', ready['gmail'], START, (
            [(mail_id, 'one', mail), ('fd00000000000022', 'two', {**mail, 'subject': 'Buletin vendor'}),
             ('fd00000000000023', 'three', {**mail, 'subject': 'Hanya tembusan', 'cc_only': True})], True, False,
        ))
        wilo_daily.remember_google('alice@example.test', gchat, 'googlecalendar', ready['googlecalendar'], START - HOUR,
                                   ([('event', None, event)], False, False))
        moved = {**event, 'start': (START + HOUR).isoformat(), 'end': (START + 2 * HOUR).isoformat()}
        wilo_daily.remember_google('alice@example.test', gchat, 'googlecalendar', ready['googlecalendar'], START,
                                   ([('event', None, moved)], False, False))

        async def eligible(user, _model, names=('gmail', 'googlecalendar')):
            return {name: {'info': {'id': name}} for name in names if name in ready} if user.id == 'alice' else {}

        resolve = AsyncMock(side_effect=lambda _req, _user, name, _connection: ready[name])
        failed_read = AsyncMock(return_value=None)
        with (
            patch.object(wilo_daily, '_eligible_servers', eligible),
            patch.object(wilo_daily, '_resolve_grant', resolve),
            patch.object(wilo_daily, '_source_previews', failed_read),
        ):
            view = await _activity(world)
            priorities = view['daily']['priorities']
            assert priorities[0]['source'] == 'gmail' and priorities[0]['due_at'] == now + 90 * 60
            assert priorities[0]['action']['id'] == 'from-mail' and 'jadwalnya berubah' in priorities[0]['reason']
            meeting = next(item for item in priorities if item['source'] == 'googlecalendar')
            assert '13.00' in meeting['reason'] and '10.00' in meeting['reason']
            assert {row['source'] for row in priorities} >= {
                'gmail', 'googlecalendar', 'v3', 'container_delayed', 'follow_ups', 'questions', 'chat',
            }, (priorities, view['requests'], view['daily']['sources'])
            assert {'Cek invoice', 'Cek hambatan tim'} <= {action['label'] for action in view['daily']['quick_actions']}
            assert {item['id'] for item in view['items']} == {'manual', 'from-mail'}
            assert all(text not in json.dumps(view) for text in (
                'Buletin vendor', 'Hanya tembusan', 'Bukan untuk Alice', snippet, 'Email akun lama',
                'Chat yang dibagikan', 'Chat orang lain', 'Aku belum menyiapkan invoice',
            ))
            assert _source(view, 'gmail')['status'] == _source(view, 'container_delayed')['status'] == 'partial'
            assert _source(view, 'invoice_due')['checked_at'] == now and _source(view, 'invoice_due')['status'] == 'ready'
            resolve.assert_not_awaited()
            assert subject not in json.dumps(await _activity(world, 'bob'))

            world.clock.set(START + timedelta(minutes=11))
            async with world.db() as db:
                chat = await db.get(Chat, gchat)
            without_network = {'items': view['items'], 'requests': view['requests']}
            user = SimpleNamespace(id='alice', email='alice@example.test', role='user')
            stale = await wilo_daily.daily_view(user, world.grants['alice'], chat, without_network)
            assert next(source for source in stale['sources'] if source['id'] == 'gmail')['status'] == 'stale'
            assert not any(item['source'] == 'gmail' for item in stale['priorities'])
            failed = await _activity(world)
            assert _source(failed, 'gmail')['status'] == 'unavailable' and _source(failed, 'gmail')['checked_at'] == now
            assert failed_read.await_count == 2
            await _activity(world)
            assert failed_read.await_count == 2  # Polling does not retry an outage immediately.

            # A new Google grant cannot display a preview or suggestion from an earlier account.
            await OAuthSessions.delete_sessions_by_user_id_and_provider('alice', provider_id)
            await OAuthSessions.create_session('alice', provider_id, {
                'access_token': 'different-account', 'refresh_token': 'different-refresh', 'scope': 'openid email gmail.readonly',
                'expires_at': now + 3600,
            })
            wilo_daily.remember_google('alice@example.test', gchat, 'gmail', ready['gmail'], world.clock.now,
                                      ([(mail_id, 'one', mail)], False, False))
            replaced = await _activity(world)
            assert not any(item['source'] == 'gmail' for item in replaced['daily']['priorities'])
            assert _source(replaced, 'gmail')['checked_at'] is None and [item['id'] for item in replaced['items']] == ['manual']
            await OAuthSessions.delete_sessions_by_user_id_and_provider('alice', provider_id)
            assert _source(await _activity(world), 'gmail')['status'] == 'not_connected'

            await world.request('POST', '/chats/wilo/brief', 'alice', json={'enabled': False})
            resolve.reset_mock()
            paused = await _activity(world)
            assert _source(paused, 'gmail')['status'] == 'paused' and [item['id'] for item in paused['items']] == ['manual']
            resolve.assert_not_awaited()


async def _team_shortcuts():
    from open_webui.models.config import Config
    from open_webui.models.teams import Team, TeamMember

    async with World() as world:
        now = int(START.timestamp())
        async with world.db() as db:
            for id, parent_id, name, archived_at in (
                ('outside', None, 'Sales', None),
                ('company', 'outside', 'Wilopo', None),
                ('finance', 'company', 'Finance', None),
                ('billing', 'finance', 'Tagihan', None),
                ('receivables', 'billing', 'Piutang', None),
                ('payables', 'finance', 'Utang', None),
                ('operations', 'company', 'Operations', None),
                ('archived', 'company', 'Account Coordinator', now),
            ):
                db.add(Team(id=id, parent_id=parent_id, user_id='admin', name=name, archived_at=archived_at,
                            created_at=now, updated_at=now))
                await db.flush()
            db.add_all(
                TeamMember(id=f'{team}-{user}', team_id=team, user_id=user, role=role, status=status,
                           created_at=now, updated_at=now)
                for team, user, role, status in (
                    ('finance', 'alice', 'owner', 'joined'),
                    ('receivables', 'alice', 'member', 'joined'),
                    ('receivables', 'bob', 'member', 'joined'),
                    ('finance', 'bob', 'owner', 'invited'),
                    ('outside', 'bob', 'owner', 'joined'),
                    ('archived', 'bob', 'owner', 'joined'),
                    ('company', 'carol', 'owner', 'joined'),
                )
            )
            await db.commit()
        await Config.upsert({'wilo.team': 'company'})
        assert (await world.request('POST', '/chats/wilo/start', 'carol')).status_code == 200

        member = (await _activity(world, 'bob'))['daily']
        assert member['teams'] == [{'id': 'receivables', 'name': 'Piutang', 'role': 'member'}]
        division_shortcuts = {'Cek invoice', 'Cek tindak lanjut customer', 'Cek permintaan ke tim lain', 'Cek pengiriman'}
        member_labels = {action['label'] for action in member['quick_actions']}
        assert member_labels & division_shortcuts == {'Cek invoice'}
        assert 'Cek hambatan tim' not in member_labels

        leader = (await _activity(world, 'alice'))['daily']
        assert leader['teams'] == [
            {'id': 'finance', 'name': 'Finance', 'role': 'leader'},
            {'id': 'receivables', 'name': 'Piutang', 'role': 'leader'},
        ]
        assert {'Cek invoice', 'Cek hambatan tim'} <= {action['label'] for action in leader['quick_actions']}

        owner = (await _activity(world, 'carol'))['daily']
        assert owner['teams'] == [{'id': 'company', 'name': 'Wilopo', 'role': 'leader'}]
        owner_labels = {action['label'] for action in owner['quick_actions']}
        assert 'Cek hambatan tim' in owner_labels and not owner_labels & division_shortcuts


async def _evening():
    from open_webui.models.chat_messages import ChatMessages
    from open_webui.models.chats import Chat, _wilo_chat_id
    from open_webui.models.config import Config
    from open_webui.models.wilo import WiloItem
    from open_webui.utils import wilo, wilo_daily, wilo_push

    async with World() as world:
        saturday = START + DAY
        at = saturday.replace(hour=17)
        await Config.upsert({'wilo.holidays': ['2027-01-11']})
        await world.request('POST', '/chats/wilo/brief', 'bob', json={'enabled': False})
        world.erp.assign(81, '101', saturday, 'Terbukti selesai di V3')
        world.erp.assign(82, '101', saturday, 'Belum selesai di V3')
        world.erp.close(81, saturday + HOUR)
        await world.check(at - timedelta(minutes=1))
        check = int(world.clock.time())
        async with world.db() as db:
            db.add(WiloItem(id='without-proof', user_id='alice', source_key='v3_task:83', title='Tanpa bukti waktu',
                            data={'person': '', 'kind': 'request'}, status='done', done_at=check,
                            started_at=check - 60, first_seen_at=check, last_seen_at=check))
            await db.commit()
        [done] = (await world.request('POST', '/chats/wilo/activity', 'alice', json={'text': 'Catatan selesai'})).json()['items']
        await world.request('POST', '/chats/wilo/activity', 'alice', json={'id': done['id'], 'done': True})
        chat_id = _wilo_chat_id('alice')
        messages = await ChatMessages.get_messages_map_by_chat_id(chat_id)
        busy = AsyncMock(return_value=True)
        push = AsyncMock()
        with (
            patch.object(wilo_daily, '_owner_model', wilo._owner_model),
            patch.object(wilo_daily, '_eligible_servers', wilo._eligible_servers),
            patch.object(wilo_daily, 'has_active_runs', busy),
            patch.object(wilo_push, 'send_native_push', push),
        ):
            await wilo_daily.deliver_evening_briefs(world.app)
            world.clock.set(at)
            await wilo_daily.deliver_evening_briefs(world.app)
            push.assert_not_awaited()
            busy.return_value = False
            await wilo_daily.deliver_evening_briefs(world.app)
            [recap] = [row for id, row in (await ChatMessages.get_messages_map_by_chat_id(chat_id)).items() if id not in messages]
            assert recap['parentId'] in messages and '12 Jan' in recap['content']
            assert all(title in recap['content'] for title in ('Terbukti selesai di V3', 'Belum selesai di V3', 'Catatan selesai'))
            assert 'Tanpa bukti waktu' not in recap['content']
            push.assert_awaited_once_with('alice', f'wilo.recap:{recap["id"]}', target={'kind': 'message', 'id': recap['id']})

            # Leave only the committed chat and its metadata. A new schedule tick, even after restart, cannot post twice.
            with patch.object(wilo_daily, '_delivering', asyncio.Lock()), patch.object(wilo_daily, '_google_cache', OrderedDict()):
                await wilo_daily.deliver_evening_briefs(world.app)
            assert push.await_count == 1
            view = await _activity(world)
            assert view['daily']['recap'] == {'message_id': recap['id'], 'posted_at': int(at.timestamp())}
            async with world.db() as db:
                assert not (await db.get(Chat, _wilo_chat_id('bob'))).meta.get('wilo_evening_recap')
            for skipped in (at + DAY, at + 2 * DAY):
                world.clock.set(skipped)
                await wilo_daily.deliver_evening_briefs(world.app)
            assert push.await_count == 1  # Sunday and the holiday.


async def _check():
    from open_webui.internal.db import async_engine

    await _priorities()
    await _team_shortcuts()
    await _evening()
    await async_engine.dispose()


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with tempfile.TemporaryDirectory(prefix='open-webui-wilo-daily-') as directory:
        os.environ.update({
            'PYTHON_DOTENV_DISABLED': '1', 'FROM_INIT_PY': 'false', 'ENABLE_DB_MIGRATIONS': 'false',
            'DATA_DIR': directory, 'STATIC_DIR': str(Path(directory) / 'static'),
            'DATABASE_URL': f'sqlite:///{directory}/test.db', 'DATABASE_SCHEMA': 'main',
            'DATABASE_TYPE': '', 'DATABASE_USER': '', 'DATABASE_PASSWORD': '', 'DATABASE_HOST': '',
            'DATABASE_PORT': '', 'DATABASE_NAME': '', 'DATABASE_ENABLE_IAM_TOKEN_AUTH': 'false',
            'WEBUI_AUTH': 'true', 'WEBUI_SECRET_KEY': os.urandom(32).hex(), 'WEBUI_JWT_SECRET_KEY': '',
            'OAUTH_SESSION_TOKEN_ENCRYPTION_KEY': os.urandom(32).hex(), 'LICENSE_BLOB_PATH': '',
            'ENV': 'test', 'OFFLINE_MODE': 'true', 'USE_SLIM_DOCKER': 'true', 'ENABLE_TOOL_SERVERS': 'true',
            'REDIS_URL': '', 'WEBSOCKET_REDIS_URL': '', 'WEBSOCKET_MANAGER': '', 'ENABLE_OLLAMA_API': 'false',
        })
        with patch.object(socket.socket, 'connect', side_effect=AssertionError('Outbound network blocked')):
            asyncio.run(_check())
