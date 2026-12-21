from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from open_webui.models.users import UserModel
from open_webui.utils.sites import MemberEmail, catalog_call, get_sites_employee
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator


class CatalogRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def no_store(request: Request):
            try:
                response = await handler(request)
            except RequestValidationError:
                response = JSONResponse({'detail': 'invalid_request'}, status_code=400)
            except HTTPException as error:
                response = JSONResponse({'detail': error.detail}, status_code=error.status_code, headers=error.headers)
            response.headers['Cache-Control'] = 'no-store'
            return response

        return no_store


router = APIRouter(route_class=CatalogRoute)


class CatalogAccessForm(BaseModel):
    model_config = ConfigDict(extra='forbid')

    ids: list[UUID] = Field(min_length=1, max_length=25)

    @field_validator('ids')
    @classmethod
    def unique_ids(cls, ids):
        if len(set(ids)) != len(ids):
            raise ValueError('Duplicate catalog ID.')
        return ids


class AccessRequestForm(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)

    confirmation: Literal[True]
    role: Literal['viewer', 'editor']

    @field_validator('confirmation', mode='before')
    @classmethod
    def require_true(cls, value):
        if value is not True:
            raise ValueError('Confirm the access request.')
        return value


class MemberChangeForm(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)

    email: MemberEmail
    current_role: Literal['viewer', 'editor']
    role: Literal['viewer', 'editor', 'revoked']
    confirmation: StrictBool


class VisibilityForm(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)

    hidden: bool


@router.get('/catalog')
async def list_catalog(
    request: Request,
    scope: Literal['all', 'owned'] = 'all',
    after: UUID | None = None,
    user: UserModel = Depends(get_sites_employee),
):
    if len(request.query_params.getlist('scope')) > 1 or len(request.query_params.getlist('after')) > 1:
        raise HTTPException(400, detail='invalid_request')
    params = {'scope': scope}
    if after is not None:
        params['after'] = str(after)
    return await catalog_call(user, 'GET', '/v1/catalog', params=params)


@router.post('/catalog/access')
async def catalog_access(form: CatalogAccessForm, user: UserModel = Depends(get_sites_employee)):
    return await catalog_call(user, 'POST', '/v1/catalog/access', body=form.model_dump(mode='json'))


@router.get('/catalog/{id}/members')
async def catalog_members(id: UUID, user: UserModel = Depends(get_sites_employee)):
    return await catalog_call(user, 'GET', f'/v1/catalog/{id}/members')


@router.post('/catalog/{id}/members')
async def change_catalog_member(id: UUID, form: MemberChangeForm, user: UserModel = Depends(get_sites_employee)):
    if not form.confirmation or form.current_role == form.role or form.email == user.email.strip().lower():
        raise HTTPException(400, detail='invalid_request')
    return await catalog_call(user, 'POST', f'/v1/catalog/{id}/members', body=form.model_dump())


@router.get('/catalog/{id}/details')
async def catalog_details(id: UUID, user: UserModel = Depends(get_sites_employee)):
    return await catalog_call(user, 'GET', f'/v1/catalog/{id}/details')


@router.get('/catalog/{id}/open')
async def open_catalog_app(id: UUID, user: UserModel = Depends(get_sites_employee)):
    return await catalog_call(user, 'GET', f'/v1/catalog/{id}/open')


@router.post('/catalog/{id}/request')
async def request_app_access(id: UUID, form: AccessRequestForm, user: UserModel = Depends(get_sites_employee)):
    return await catalog_call(user, 'POST', f'/v1/catalog/{id}/request', body=form.model_dump())


@router.post('/catalog/{id}/visibility')
async def set_catalog_visibility(id: UUID, form: VisibilityForm, user: UserModel = Depends(get_sites_employee)):
    return await catalog_call(user, 'POST', f'/v1/catalog/{id}/visibility', body={'hidden': form.hidden})
