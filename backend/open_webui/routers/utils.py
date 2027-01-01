from __future__ import annotations

import logging
from tempfile import TemporaryDirectory

import black
from fastapi import APIRouter, Depends, HTTPException, Request, status
from open_webui.config import DATA_DIR, ENABLE_ADMIN_EXPORT
from open_webui.constants import ERROR_MESSAGES
from open_webui.models.config import Config
from open_webui.utils.auth import get_admin_user, get_verified_user
from open_webui.utils.code_interpreter import execute_code_jupyter
from open_webui.utils.misc import get_gravatar_url
from pydantic import BaseModel
from starlette.responses import FileResponse

log = logging.getLogger(__name__)

router = APIRouter()


@router.get('/gravatar')
async def get_gravatar(email: str, user=Depends(get_verified_user)):
    return get_gravatar_url(email)


class CodeForm(BaseModel):
    code: str


@router.post('/code/format')
async def format_code(form_data: CodeForm, user=Depends(get_admin_user)):
    try:
        formatted_code = black.format_str(form_data.code, mode=black.Mode())
        return {'code': formatted_code}
    except black.NothingChanged:
        return {'code': form_data.code}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post('/code/execute')
async def execute_code(request: Request, form_data: CodeForm, user=Depends(get_verified_user)):
    if not await Config.get('code_execution.enable'):
        raise HTTPException(
            status_code=403,
            detail=ERROR_MESSAGES.FEATURE_DISABLED('Code execution'),
        )

    if await Config.get('code_execution.engine') == 'jupyter':
        output = await execute_code_jupyter(
            await Config.get('code_execution.jupyter.url'),
            form_data.code,
            (
                await Config.get('code_execution.jupyter.auth_token')
                if await Config.get('code_execution.jupyter.auth') == 'token'
                else None
            ),
            (
                await Config.get('code_execution.jupyter.auth_password')
                if await Config.get('code_execution.jupyter.auth') == 'password'
                else None
            ),
            await Config.get('code_execution.jupyter.timeout'),
        )

        return output
    else:
        raise HTTPException(
            status_code=400,
            detail=ERROR_MESSAGES.DEFAULT('Code execution engine not supported'),
        )


def _snapshot_path():
    # A request-scoped dependency keeps the file until streaming ends, even on disconnect.
    with TemporaryDirectory(prefix='webui-export-') as directory:
        yield f'{directory}/webui.db'


@router.get('/db/download')
async def download_db(user=Depends(get_admin_user), path: str = Depends(_snapshot_path)):
    """Download a consistent SQLite snapshot when it contains no other user's Wilo data."""
    if not ENABLE_ADMIN_EXPORT:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail=ERROR_MESSAGES.ACCESS_PROHIBITED)

    # Lazy import avoids circular dependency at module load time
    from open_webui.internal.db import async_engine
    from open_webui.models.chats import wilo_chat_scope
    from open_webui.models.feedbacks import feedback_wilo_scope
    from open_webui.models.wilo import WiloAction, WiloBlocker, WiloItem, WiloNumber, WiloQuestion, WiloTip
    from open_webui.models.wilo_impact import WiloImpactFeedback
    from open_webui.models.wilo_knowledge import WiloKnowledgeRevision, WiloPolicyReview
    from open_webui.models.wilo_push import WiloPushDevice, WiloPushEvent
    from open_webui.models.wilo_signals import WiloPolicyCheck
    from open_webui.models.wilo_thread_delivery import WiloThreadDelivery
    from sqlalchemy import exists, select
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    if async_engine.name != 'sqlite' or not async_engine.url.database:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=ERROR_MESSAGES.DB_NOT_SQLITE)

    async def check_export(db):
        private = (
            exists().where(~wilo_chat_scope(user.id))
            | exists().where(~feedback_wilo_scope(user.id))
            | exists().where(WiloItem.user_id != user.id)
            | exists().where(WiloBlocker.author_id != user.id)
            | exists().where(WiloTip.author_id != user.id)
            | exists().where(WiloNumber.set_by != user.id)
            | exists().where(WiloAction.user_id != user.id)
            | exists().where(WiloQuestion.id.is_not(None))
            | exists().where(WiloImpactFeedback.user_id != user.id)
            | exists().where(WiloKnowledgeRevision.owner_id != user.id)
            | exists().where(WiloPolicyReview.requested_by != user.id)
            | exists().where(WiloPushDevice.user_id != user.id)
            | exists().where(WiloPushEvent.user_id != user.id)
            | exists().where(WiloPolicyCheck.user_id != user.id)
            | exists().where(WiloThreadDelivery.user_id != user.id)
        )
        if await db.scalar(select(private)):
            raise HTTPException(
                status.HTTP_403_FORBIDDEN, detail='Database contains private Wilo chats. Export chats instead.'
            )

    # Reject before copying a large database. VACUUM drops deleted records, and rechecking
    # the exact file we send closes the race with a Wilo post created during export.
    async with async_engine.connect() as db:
        await check_export(db)
        await db.exec_driver_sql('VACUUM INTO ?', (path,))
    snapshot = create_async_engine(f'sqlite+aiosqlite:///{path}', poolclass=NullPool)
    async with snapshot.connect() as db:
        await check_export(db)

    return FileResponse(
        path,
        headers={'Cache-Control': 'no-store'},
        media_type='application/octet-stream',
        filename='webui.db',
    )
