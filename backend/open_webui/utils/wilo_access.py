"""Require a human using their own opted-in Wilo, including on native clients."""

from dataclasses import dataclass

from fastapi import Depends, Request, Response
from open_webui.models.users import UserModel
from open_webui.utils.auth import get_human_user, get_verified_user
from sqlalchemy.engine import Row


@dataclass(frozen=True)
class WiloAccess:
    user: UserModel
    chat: Row
    model: dict


async def require_wilo(request: Request, response: Response, user=Depends(get_human_user)) -> WiloAccess:
    # The chats router includes the Wilo subrouters that use this dependency.
    from open_webui.routers.chats import _wilo_access, _wilo_error

    get_verified_user(user)
    chat, model = await _wilo_access(request, response, user)
    if chat.wilo_next_brief_at is None:
        raise _wilo_error(409, 'Wilo has not started')
    return WiloAccess(user, chat, model)
