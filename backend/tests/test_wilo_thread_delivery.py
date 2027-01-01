"""Recover private Wilo thread notices with the real chat pipeline and a disposable database."""

import asyncio
import importlib
import subprocess
import sys
from pathlib import Path
from time import time_ns
from unittest.mock import AsyncMock, call as push_call, patch

from test_wilo_threads import ANSWER, JOB, REPORT, TITLE, Office, call, disposable_database, link, result


def test_wilo_thread_delivery():
    subprocess.run([sys.executable, str(Path(__file__).resolve())], check=True)


async def _check_multiple_after_restart():
    from open_webui.models.chats import Chat
    from open_webui.utils import wilo_threads as delivery

    async with Office() as office:
        release, finish_parent = asyncio.Event(), asyncio.Event()
        first = await office.hand_over(release, REPORT, task=JOB, title=TITLE)
        second = await office.hand_over(release, RuntimeError('private provider error'), task='Cari jadwal kapal')
        await office.stop_followers()

        parent = office.wilo['alice']
        office.says[parent] = [finish_parent, 'Gudang buka jam delapan.']
        foreground = asyncio.create_task(office.write('Gudang buka jam berapa?'))
        await office.until(lambda: office.messages(parent), lambda messages: messages[-1].get('done') is False)
        release.set()
        assert (await office.finished(first))['status'] == 'done'
        assert (await office.finished(second))['status'] == 'failed'

        now = time_ns() + 1_000_000_000
        with patch.object(delivery, 'time_ns', side_effect=lambda: now):
            await delivery.recover_thread_deliveries(office.app)
            assert not await office.came_back() and office.push.await_count == 0
            finish_parent.set()
            await foreground
            async with office.db() as db:
                (await db.get(Chat, parent)).wilo_next_brief_at = 0
                await db.commit()
            now += 1_000_000_000
            await delivery.recover_thread_deliveries(office.app)
            assert not await office.came_back() and office.push.await_count == 0
            async with office.db() as db:
                (await db.get(Chat, parent)).wilo_next_brief_at = now + 3_600_000_000_000
                await db.commit()
            now += 60_000_000_000
            await asyncio.gather(*(delivery.recover_thread_deliveries(office.app) for _ in range(2)))
            await delivery.recover_thread_deliveries(office.app)

        failed = f'Maaf, {link(second)} gagal di tengah jalan. Kalau mau aku coba lagi, bilang aja.'
        assert sorted(await office.came_back()) == sorted([result(first, ANSWER), failed])
        assert office.push.await_count == 2
        assert {call.kwargs['target']['id'] for call in office.push.await_args_list} == {first['thread_id'], second['thread_id']}


async def _crash_before_push(delivery, office):
    # The process ends after the reply commits but before it starts the push.
    reload = AsyncMock(side_effect=asyncio.CancelledError)
    with patch.object(delivery, 'reload_wilo_chat', reload):
        try:
            await delivery.recover_thread_deliveries(office.app)
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError('Expected the worker to stop before push')


async def _check_crash_after_reply():
    from open_webui.utils import wilo_threads as delivery

    async with Office() as office:
        release = asyncio.Event()
        job = await office.hand_over(release, REPORT, task=JOB, title=TITLE)
        await office.stop_followers()
        release.set()
        assert (await office.finished(job))['status'] == 'done'

        now = time_ns() + 1_000_000_000
        with patch.object(delivery, 'time_ns', side_effect=lambda: now):
            await _crash_before_push(delivery, office)
            assert await office.came_back() == [result(job, ANSWER)]
            [*_, reply] = await office.messages(office.wilo['alice'])
            assert office.push.await_count == 0
            now += 60_000_000_000
            await asyncio.gather(*(delivery.recover_thread_deliveries(office.app) for _ in range(2)))
            await delivery.recover_thread_deliveries(office.app)

        assert await office.came_back() == [result(job, ANSWER)]
        assert office.push.await_args_list == [push_call(
            'alice', f'wilo.thread:{reply["id"]}', route='threads', target={'kind': 'thread', 'id': job['thread_id']},
        )]


async def _check_waiting_after_restart():
    from open_webui.utils import wilo_threads as delivery
    from open_webui.utils.wilo_knowledge import CITATION_TYPE

    async with Office() as office:
        release = asyncio.Event()
        with patch.object(office.erp, 'approval_required_tools', {'query_dataset'}):
            tools = [call('erp_query_dataset', dataset=name) for name in ('invoice', 'payment')]
            job = await office.hand_over(release, tools, REPORT, task=JOB, title=TITLE)
            await office.stop_followers()
            release.set()
            assert (await office.finished(job))['status'] == 'waiting'
            thread = job['thread_id']
            pending = (await office.messages(thread))[-1]
            first, second = [item['call_id'] for item in pending['output'] if item.get('name') == 'erp_query_dataset']
            resolve = f'/chats/{thread}/messages/{pending["id"]}/resolve'

            def reject(call_id, user='alice'):
                return office.request('POST', resolve, user, json={'call_id': call_id, 'action': 'reject'})

            def target(call_id):
                return {'kind': 'approval', 'thread_id': thread, 'id': pending['id'], 'call_id': call_id}

            waiting = f'{link(job)} butuh persetujuan kamu dulu.'
            now = time_ns() + 1_000_000_000
            with patch.object(delivery, 'time_ns', side_effect=lambda: now):
                await _crash_before_push(delivery, office)
                assert await office.came_back() == [waiting] and office.push.await_count == 0
                now += 60_000_000_000
                await asyncio.gather(*(delivery.recover_thread_deliveries(office.app) for _ in range(2)))
                assert [sent.kwargs['target'] for sent in office.push.await_args_list] == [target(first)]

                assert (await reject(first, 'bob')).status_code == 404
                response = await reject(first)
                assert response.status_code == 200, response.text
                assert (await office.finished(job))['status'] == 'waiting'
                now += 1_000_000_000
                await delivery.recover_thread_deliveries(office.app)
                now += 1_000_000_000
                await delivery.recover_thread_deliveries(office.app)
                assert await office.came_back() == [waiting]
                assert [sent.kwargs['target'] for sent in office.push.await_args_list] == [target(first), target(second)]
                assert (await reject(first)).status_code == 409

                response = await reject(second)
                assert response.status_code == 200, response.text
                assert (await office.finished(job))['status'] == 'done'
                await office.chats.upsert_message_to_chat_by_id_and_message_id(
                    thread, pending['id'], {'sources': [{'source': {'type': CITATION_TYPE, 'id': 'fixture'}}]},
                )
                now += 1_000_000_000
                await delivery.recover_thread_deliveries(office.app)
                await delivery.recover_thread_deliveries(office.app)

        # The answer stays with its citations. The employee still gets the link and the final alert.
        assert await office.came_back() == [waiting, f'{link(job)} udah selesai.']
        assert [sent.kwargs['target'] for sent in office.push.await_args_list] == [
            target(first), target(second), {'kind': 'thread', 'id': thread},
        ]


async def _check_removed_after_restart():
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from open_webui.internal.db import async_engine
    from open_webui.models.models import Model
    from open_webui.models.wilo_thread_delivery import WiloThreadDelivery
    from open_webui.utils import wilo_threads as delivery

    def use_migration(connection):
        revision = importlib.import_module('open_webui.migrations.versions.f5ba6ac03e91_add_wilo_thread_delivery')
        WiloThreadDelivery.__table__.drop(connection)
        with Operations.context(MigrationContext.configure(connection)):
            revision.upgrade()

    async with Office() as office:
        async with async_engine.begin() as connection:
            await connection.run_sync(use_migration)
        release, pause = asyncio.Event(), asyncio.Event()
        revoked = await office.hand_over(release, REPORT, task=JOB, title=TITLE)
        deleted = await office.hand_over(release, 'Tidak perlu lagi.', task='Cek ongkir')
        with patch.object(office.erp, 'approval_required_tools', {'query_dataset'}):
            pending = await office.hand_over(pause, call('erp_query_dataset'), task='Cek jadwal kapal')
            await office.stop_followers()
            pause.set()
            assert (await office.finished(pending))['status'] == 'waiting'
        waiting = f'{link(pending)} butuh persetujuan kamu dulu.'
        now = time_ns() + 1_000_000_000
        with patch.object(delivery, 'time_ns', side_effect=lambda: now):
            await _crash_before_push(delivery, office)
            assert await office.came_back() == [waiting] and office.push.await_count == 0
            release.set()
            await office.finished(revoked)
            await office.finished(deleted)
            assert (await office.request('DELETE', f'/chats/{deleted["thread_id"]}')).status_code == 200
            async with office.db() as db:
                assert await db.get(WiloThreadDelivery, (deleted['thread_id'], deleted['after'])) is None
                (await db.get(Model, 'wilo')).is_active = False
                await db.commit()
            now += 60_000_000_000
            await delivery.recover_thread_deliveries(office.app)
            async with office.db() as db:
                (await db.get(Model, 'wilo')).is_active = True
                await db.commit()
            await delivery.recover_thread_deliveries(office.app)
        assert await office.came_back() == [waiting] and office.push.await_count == 0


async def _check():
    from open_webui.internal.db import async_engine

    for check in (_check_multiple_after_restart, _check_crash_after_reply, _check_waiting_after_restart, _check_removed_after_restart):
        await check()
        print(check.__name__, 'ok', flush=True)
    await async_engine.dispose()


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with disposable_database():
        asyncio.run(_check())
