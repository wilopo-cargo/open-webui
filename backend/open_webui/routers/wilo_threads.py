"""Recent private Wilo work, including jobs started on another device."""

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from open_webui.utils.wilo_access import WiloAccess, require_wilo
from open_webui.utils.wilo_threads import recent_threads, thread_state

router = APIRouter()


@router.get('/wilo/threads')
async def list_wilo_threads(request: Request, response: Response, access: WiloAccess = Depends(require_wilo)):
    response.headers['Cache-Control'] = 'no-store'
    return {'threads': await recent_threads(request.app.state.redis, access.user.id)}


@router.get('/wilo/threads/{thread_id}/result')
async def wilo_thread_result(
    thread_id: str, request: Request, response: Response, after: str = '', access: WiloAccess = Depends(require_wilo)
):
    response.headers['Cache-Control'] = 'no-store'
    state = await thread_state(request.app.state.redis, access.user.id, thread_id, after)
    if not state:
        raise HTTPException(404, 'Utas tidak tersedia.', headers={'Cache-Control': 'no-store'})
    return state
