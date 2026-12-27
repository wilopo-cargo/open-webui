"""Run directly or with pytest. Uses a disposable SQLite database and no app lifespan."""

import asyncio
import os
import subprocess
import sys
import tempfile
import tracemalloc
from pathlib import Path


def test_user_usage():
    subprocess.run([sys.executable, str(Path(__file__).resolve())], check=True)


async def _check():
    from open_webui.internal.db import Base, async_engine, get_async_db_context
    from open_webui.models.chat_messages import ChatMessage, ChatMessages
    from open_webui.models.chats import Chat

    async with async_engine.begin() as connection:
        await connection.run_sync(
            lambda db: Base.metadata.create_all(db, tables=[Chat.__table__, ChatMessage.__table__])
        )

    start = 1_700_000_000
    call = lambda name: {'type': 'function_call', 'name': name}
    result = {'type': 'function_call_output', 'output': [{'type': 'input_text', 'text': 'x' * 1_000_000}]}
    usages = [{'input_tokens': 5, 'output_tokens': 2}, {'prompt_tokens': 10, 'completion_tokens': 3}, {}, None]
    async with get_async_db_context() as db:
        db.add(Chat(id='chat', user_id='alice', title='Private chat', chat={}, meta={}))
        await db.flush()
        for i in range(60):
            db.add(
                ChatMessage(
                    id=str(i), chat_id='chat', user_id='alice', role='assistant', model_id='model',
                    created_at=start + i, usage=usages[i % 4],
                    output=[call('search'), result, *([call('read')] if i % 2 else [])],
                )
            )
        await db.commit()

    tracemalloc.start()
    tools = await ChatMessages.get_user_top_tools('alice', start, start + 60)
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert tools == [{'name': 'search', 'count': 60}, {'name': 'read', 'count': 30}]
    # The tool results are 60 MB together. Loading them all at once takes about 130 MB, a few at a time about 40.
    assert peak < 80_000_000, peak

    daily = await ChatMessages.get_user_daily_usage('alice', start, start + 60)
    assert daily == [{'date': '2023-11-14', 'messages': 60, 'chats': 1, 'tokens': 15 * 7 + 15 * 13, 'models': {'model': 60}}]

    await async_engine.dispose()


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with tempfile.TemporaryDirectory(prefix='open-webui-user-usage-') as directory:
        os.environ.update({
            'PYTHON_DOTENV_DISABLED': '1', 'FROM_INIT_PY': 'false', 'ENABLE_DB_MIGRATIONS': 'false',
            'DATA_DIR': directory, 'STATIC_DIR': str(Path(directory) / 'static'),
            'DATABASE_URL': f'sqlite:///{directory}/test.db', 'DATABASE_SCHEMA': 'main',
            'DATABASE_TYPE': '', 'DATABASE_USER': '', 'DATABASE_PASSWORD': '', 'DATABASE_HOST': '',
            'DATABASE_PORT': '', 'DATABASE_NAME': '', 'DATABASE_ENABLE_IAM_TOKEN_AUTH': 'false',
            'WEBUI_AUTH': 'true', 'WEBUI_SECRET_KEY': os.urandom(32).hex(), 'ENV': 'test', 'OFFLINE_MODE': 'true',
            'USE_SLIM_DOCKER': 'true', 'REDIS_URL': '', 'WEBSOCKET_REDIS_URL': '', 'WEBSOCKET_MANAGER': '',
        })
        asyncio.run(_check())
