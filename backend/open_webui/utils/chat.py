import json
import logging
import sys
import time
from typing import Any, Optional

from anyio import CancelScope
from fastapi import HTTPException, Request
from open_webui.env import BYPASS_MODEL_ACCESS_CONTROL, GLOBAL_LOG_LEVEL, REDIS_KEY_PREFIX
from open_webui.functions import generate_function_chat_completion
from open_webui.models.chat_task_usage import record_chat_task_usage
from open_webui.models.models import Models
from open_webui.models.users import UserModel
from open_webui.routers.ollama import (
    generate_chat_completion as generate_ollama_chat_completion,
)
from open_webui.routers.openai import (
    generate_chat_completion as generate_openai_chat_completion,
)
from open_webui.routers.pipelines import (
    process_pipeline_inlet_filter,
    process_pipeline_outlet_filter,
)
from open_webui.socket.main import (
    get_event_call,
    get_event_emitter,
)
from open_webui.utils.audit import log_model_usage
from open_webui.utils.chat_id import get_temporary_chat_session_id, is_saved_chat_id
from open_webui.utils.filter import (
    get_filter_functions,
    process_filter_functions,
)
from open_webui.utils.json_codec import JSONCodec
from open_webui.utils.models import check_model_access, get_all_models, get_chat_models
from open_webui.utils.payload import apply_system_prompt_to_body, convert_chat_completions_payload_to_ollama
from open_webui.utils.response import (
    convert_ollama_response_to_chat_completions,
    convert_ollama_stream_to_chat_completions,
    get_response_usage,
    update_usage_snapshot,
)
from open_webui.utils.router_models import resolve_router_model
from open_webui.utils.subscriptions import (
    assert_model_access as assert_subscription_model_access,
    generate_chat_completion as generate_subscription_chat_completion,
)
from starlette.responses import JSONResponse, StreamingResponse

logging.basicConfig(stream=sys.stdout, level=GLOBAL_LOG_LEVEL)
log = logging.getLogger(__name__)


TEMPORARY_CHAT_TTL = 24 * 60 * 60
_temporary_chat_owners: dict[str, tuple[float, dict]] = {}


def _temporary_chat_key(chat_id):
    return f'{REDIS_KEY_PREFIX}:chat:{chat_id}:session'


async def get_temporary_chat(redis, chat_id):
    if redis is not None:
        value = await redis.get(_temporary_chat_key(chat_id))
        return json.loads(value) if value else None
    expiry, owner = _temporary_chat_owners.get(chat_id, (0, None))
    if expiry <= time.monotonic():
        _temporary_chat_owners.pop(chat_id, None)
        return None
    return owner


async def register_temporary_chat_session(redis, chat_id, user_id, session_id, session_owner, *, create=False):
    """Only an authenticated live socket can create or reattach its user's chat."""
    origin = get_temporary_chat_session_id(chat_id)
    if not origin or not session_id or session_owner != user_id:
        return False
    owner = await get_temporary_chat(redis, chat_id)
    if owner is None:
        if not create or origin != session_id:
            return False
    elif owner['user_id'] != user_id:
        return False

    value = {'user_id': user_id, 'session_id': session_id}
    if redis is not None:
        encoded = json.dumps(value, sort_keys=True)
        if owner is None:
            return bool(
                await redis.set(_temporary_chat_key(chat_id), encoded, nx=True, ex=TEMPORARY_CHAT_TTL)
            ) or await register_temporary_chat_session(redis, chat_id, user_id, session_id, session_owner)
        # An expired/replaced record must not be overwritten after the ownership check.
        return bool(
            await redis.eval(
                "if redis.call('get', KEYS[1]) ~= ARGV[1] then return 0 end "
                "redis.call('set', KEYS[1], ARGV[2], 'EX', ARGV[3]); return 1",
                1,
                _temporary_chat_key(chat_id),
                json.dumps(owner, sort_keys=True),
                encoded,
                TEMPORARY_CHAT_TTL,
            )
        )
    now = time.monotonic()
    for key, (expiry, _) in list(_temporary_chat_owners.items()):
        if expiry <= now:
            _temporary_chat_owners.pop(key, None)
    _temporary_chat_owners[chat_id] = (now + TEMPORARY_CHAT_TTL, value)
    return True


# When the question has been asked, let silence not be the
# answer. But if the answer must wait, let it come honest.
async def dispatch_chat_completion(
    request: Request,
    form_data: dict,
    user: Any,
    bypass_filter: bool = False,
    bypass_system_prompt: bool = False,
    *,
    task: str | None = None,
    task_chat_id: str | None = None,
):
    if task != 'wilo_morning_brief':
        log.debug('generate_chat_completion: %s', form_data)
    if BYPASS_MODEL_ACCESS_CONTROL:
        bypass_filter = True

    # Propagate bypass_filter and bypass_system_prompt via request.state so that
    # downstream route handlers (openai/ollama) can read them without exposing
    # them as query parameters.
    request.state.bypass_filter = bypass_filter
    request.state.bypass_system_prompt = bypass_system_prompt

    if task is not None:
        form_data['metadata'] = {
            **(form_data.get('metadata') or {}),
            **(getattr(request.state, 'metadata', None) or {}),
            'task': task,
            'chat_id': task_chat_id,
        }
    elif hasattr(request.state, 'metadata'):
        if 'metadata' not in form_data:
            form_data['metadata'] = request.state.metadata
        else:
            form_data['metadata'] = {
                **form_data['metadata'],
                **request.state.metadata,
            }

    model_id = form_data['model']
    models = await get_chat_models(request, user, model_id)
    model = models.get(model_id)
    if model is None:
        raise Exception('Model not found')

    if not bypass_filter and user.role == 'user':
        await check_model_access(user, model)

    # Router model: target already resolved by process_chat_payload.
    # Inject selected_model_id and strategy into the response for the frontend.
    metadata = form_data.get('metadata', {})
    selected_model_id = metadata.pop('selected_model_id', None)
    strategy = metadata.pop('strategy', None)
    # Also clear from request.state.metadata so the merge on the recursive
    # call doesn't re-add them.
    if hasattr(request.state, 'metadata'):
        request.state.metadata.pop('selected_model_id', None)
        request.state.metadata.pop('strategy', None)

    # Fallback for paths that skip process_chat_payload (title, tags, follow-ups).
    if not selected_model_id and model.get('owned_by') == 'router':
        # Tasks route on the text they are about, not on their own instructions.
        task_body = metadata.get('task_body')
        routing_form_data = form_data
        if task_body:
            messages = list(task_body.get('messages') or [])
            if task_body.get('prompt'):
                messages.append({'role': 'user', 'content': task_body['prompt']})
            messages += [{'role': 'assistant', 'content': content} for content in task_body.get('responses') or []]
            routing_form_data = {**form_data, 'messages': messages}
        selected_model_id, strategy = await resolve_router_model(
            request, model['id'], routing_form_data, user, chat_id=metadata.get('chat_id')
        )
        form_data['model'] = selected_model_id

        # Bypassed recursion still needs to authorize a target selected here.
        if not bypass_filter and user.role == 'user':
            selected_model = models.get(selected_model_id)
            if selected_model:
                await check_model_access(user, selected_model)

    if selected_model_id:
        if form_data.get('stream') == True:

            async def stream_wrapper(stream):
                yield f'data: {JSONCodec.dumps({"selected_model_id": selected_model_id, "strategy": strategy})}\n\n'
                async for chunk in stream:
                    yield chunk

            response = await dispatch_chat_completion(
                request,
                form_data,
                user,
                bypass_filter=True,
                bypass_system_prompt=bypass_system_prompt,
                task=task,
                task_chat_id=task_chat_id,
            )
            # Upstream errors come back as a response object.
            if not isinstance(response, StreamingResponse):
                return response
            return StreamingResponse(
                stream_wrapper(response.body_iterator),
                media_type='text/event-stream',
                background=response.background,
            )
        else:
            response = await dispatch_chat_completion(
                request,
                form_data,
                user,
                bypass_filter=True,
                bypass_system_prompt=bypass_system_prompt,
                task=task,
                task_chat_id=task_chat_id,
            )
            if not isinstance(response, dict):
                return response
            return {**response, 'selected_model_id': selected_model_id, 'strategy': strategy}

    if model.get('owned_by') == 'subscription':
        return await generate_subscription_chat_completion(
            request, form_data, user, model, bypass_system_prompt=bypass_system_prompt
        )
    if model.get('pipe'):
        # Below does not require bypass_filter because this is the only route the uses this function and it is already bypassing the filter
        return await generate_function_chat_completion(request, form_data, user=user, models=models)
    if model.get('owned_by') == 'ollama':
        # Apply before Ollama conversion so tool follow-ups keep the model system prompt
        if not bypass_system_prompt:
            model_info = await Models.get_model_by_id(form_data['model'])
            if model_info:
                system = model_info.params.model_dump().get('system')
                form_data = await apply_system_prompt_to_body(system, form_data, metadata, user)
            request.state.bypass_system_prompt = True

        # Using /ollama/api/chat endpoint
        form_data = convert_chat_completions_payload_to_ollama(form_data)
        response = await generate_ollama_chat_completion(
            request=request,
            form_data=form_data,
            user=user,
        )
        if form_data.get('stream'):
            response.headers['content-type'] = 'text/event-stream'
            return StreamingResponse(
                convert_ollama_stream_to_chat_completions(response),
                headers=dict(response.headers),
                background=response.background,
            )
        else:
            return convert_ollama_response_to_chat_completions(response)
    else:
        if task is not None and form_data.get('stream'):
            capabilities = ((model.get('info') or {}).get('meta') or {}).get('capabilities') or {}
            if capabilities.get('usage'):
                form_data['stream_options'] = {**(form_data.get('stream_options') or {}), 'include_usage': True}
        return await generate_openai_chat_completion(
            request=request,
            form_data=form_data,
            user=user,
        )


def iter_completion_stream_data(raw):
    """Read a line-framed completion chunk: a dict per JSON frame, None for [DONE], and the text of a data line that is not JSON."""
    line = raw.decode('utf-8', 'replace') if isinstance(raw, bytes) else raw
    if not isinstance(line, str):
        return
    for raw_part in line.splitlines():
        part = raw_part.removeprefix('data:').strip()
        if part == '[DONE]':
            yield None
        elif part:
            try:
                data = JSONCodec.loads(part)
            except Exception:
                data = None
            if isinstance(data, dict):
                yield data
            elif raw_part.startswith('data:'):
                yield part


async def _track_streamed_task_usage(stream, chat_id, user_id, model_id, task):
    """Pass a task's stream through unchanged and record its usage once, before the final frame reaches the client."""
    usage = None
    unreadable = recorded = exhausted = False

    async def record(complete):
        partial = usage and (unreadable or not complete)
        with CancelScope(shield=True):
            await record_chat_task_usage(
                chat_id, user_id, model_id, task, {**usage, 'incomplete': True} if partial else usage
            )

    try:
        async for chunk in stream:
            if not recorded:
                final = failed = False
                for data in iter_completion_stream_data(chunk):
                    if data is None:
                        final = True
                    elif isinstance(data, str):
                        unreadable = True
                    else:
                        failed |= bool(data.get('error')) or data.get('type') in ('error', 'response.failed')
                        if data.get('type') in ('response.completed', 'response.incomplete', 'response.failed'):
                            final = True
                            data = data.get('response') or {}
                        if incoming := get_response_usage(data):
                            usage = update_usage_snapshot(usage, incoming)
                if final or failed:
                    # Clients can close the connection as soon as they read the final frame.
                    recorded = True
                    await record(not failed)
            yield chunk
        exhausted = True
    finally:
        if not recorded:
            await record(False)
        if not exhausted and (close := getattr(stream, 'aclose', None)):
            with CancelScope(shield=True):
                await close()


async def generate_chat_completion(
    request: Request,
    form_data: dict,
    user: Any,
    bypass_filter: bool = False,
    bypass_system_prompt: bool = False,
    *,
    task: str | None = None,
    task_chat_id: str | None = None,
):
    # Only a Python caller can identify a task. Ordinary replies log usage in their response handler.
    if task is None:
        return await dispatch_chat_completion(request, form_data, user, bypass_filter, bypass_system_prompt)

    capture = isinstance(task_chat_id, str) and is_saved_chat_id(task_chat_id)
    model_id = form_data.get('model')
    streamed = False
    usage = None
    try:
        response = await dispatch_chat_completion(
            request, form_data, user, bypass_filter, bypass_system_prompt, task=task, task_chat_id=task_chat_id
        )
        if capture and isinstance(response, StreamingResponse) and response.status_code < 400:
            # A non-streaming caller might never consume an unexpected stream.
            if form_data.get('stream'):
                response.body_iterator = _track_streamed_task_usage(
                    response.body_iterator, task_chat_id, user.id, form_data.get('model') or model_id, task
                )
                streamed = True
        elif isinstance(response, dict) or capture:
            data = response
            if capture and isinstance(data, list) and len(data) == 1:
                data = data[0]
            if capture and isinstance(data, JSONResponse) and data.status_code < 400:
                try:
                    data = JSONCodec.loads(data.body)
                except (ValueError, RecursionError):
                    data = None
            if isinstance(data, dict):
                usage = get_response_usage(data)
                if isinstance(response, dict):
                    log_model_usage(request, user, response.get('selected_model_id') or model_id, usage, task=task)
                if usage and data.get('error'):
                    usage['incomplete'] = True
        return response
    finally:
        if capture and not streamed:
            with CancelScope(shield=True):
                await record_chat_task_usage(task_chat_id, user.id, form_data.get('model') or model_id, task, usage)


chat_completion = generate_chat_completion


async def chat_completed(request: Request, form_data: dict, user: Any):
    if not request.app.state.MODELS:
        await get_all_models(request, user=user)

    await assert_subscription_model_access(user, form_data.get('model'))
    models = await get_chat_models(request, user, form_data.get('model'))

    data = form_data

    if not data.get('id'):
        raise Exception('Missing message id')

    model_id = data['model']
    if model_id not in models:
        raise Exception('Model not found')

    model = models[model_id]

    try:
        data = await process_pipeline_outlet_filter(request, data, user, models)
    except HTTPException:
        raise
    except Exception as e:
        raise Exception(f'Error: {e}')

    if not data.get('id'):
        raise Exception('Missing message id')

    metadata = {
        'chat_id': data['chat_id'],
        'message_id': data['id'],
        'filter_ids': data.get('filter_ids', []),
        'session_id': data['session_id'],
        'user_id': user.id,
    }

    extra_params = {
        '__event_emitter__': await get_event_emitter(metadata),
        '__event_call__': await get_event_call(metadata),
        '__user__': user.model_dump() if isinstance(user, UserModel) else {},
        '__metadata__': metadata,
        '__request__': request,
        '__model__': model,
    }

    try:
        filter_functions = await get_filter_functions(request, model, metadata.get('filter_ids', []))

        result, _ = await process_filter_functions(
            request=request,
            filter_context=None,
            filter_functions=filter_functions,
            filter_type='outlet',
            form_data=data,
            extra_params=extra_params,
        )
        return result
    except Exception as e:
        raise Exception(f'Error: {e}')
