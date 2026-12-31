"""Recent private Wilo work, including jobs started on another device."""

from fastapi import APIRouter, Depends, Request, Response

from open_webui.utils.wilo_access import WiloAccess, require_wilo
from open_webui.utils.wilo_threads import recent_threads

router = APIRouter()


@router.get('/wilo/threads')
async def list_wilo_threads(request: Request, response: Response, access: WiloAccess = Depends(require_wilo)):
    response.headers['Cache-Control'] = 'no-store'
    return {'threads': await recent_threads(request.app.state.redis, access.user.id)}
