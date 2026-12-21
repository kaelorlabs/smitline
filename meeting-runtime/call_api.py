"""HTTP routes for calls on the runtime daemon."""
import asyncio
import json
from pathlib import Path

from aiohttp import web

from call_brief import CHANNELS, TASK_ID, BriefIncomplete, available_voices, normalize_phone
from call_service import CallError
from call_store import TERMINAL, CallNotFound
from listening import ndjson
from schema_validation import name_list


OPENAPI_PATH = Path(__file__).with_name('openapi.json')


def _error(status, code, message, **details):
    body = {'error': {'code': code, 'message': message}}
    body['error'].update(details)
    return web.json_response(body, status=status)


def register_call_routes(app, service, *, read_json, public_json, sse_poll_interval=0.25,
                         sse_heartbeat_interval=15.0):

    async def owner(request):
        return await service.owner_for(request)

    def handle(handler):
        async def wrapped(request):
            try:
                return await handler(request)
            except BriefIncomplete as error:
                return _error(422, 'brief_incomplete', str(error), **error.to_dict())
            except CallError as error:
                return _error(error.status, error.code, error.message, **error.details)
            except CallNotFound:
                return _error(404, 'not_found', 'call not found')
        return wrapped

    @handle
    async def check_call(request):
        payload = await read_json(request)
        return public_json(await service.check(payload, request=request))

    @handle
    async def create_call(request):
        payload = await read_json(request)
        record = await service.create(payload, request=request)
        # 200 for a request sent again: nothing new was created, this is the call it had started.
        return public_json(record, status=200 if record.get('alreadyStarted') else 201)

    @handle
    async def list_calls(request):
        try:
            limit = max(1, min(int(request.query.get('limit', '20')), 100))
        except ValueError:
            return _error(422, 'invalid_request', 'limit must be a number')
        try:
            tz_offset = max(-840, min(int(request.query.get('tzOffset', '0')), 840))
        except ValueError:
            return _error(422, 'invalid_request', 'tzOffset must be minutes east of UTC')
        channel = request.query.get('channel')
        if channel is not None and channel not in CHANNELS:
            return _error(422, 'invalid_request', f'channel must be one of: {", ".join(CHANNELS)}')
        contact = request.query.get('contact')
        if contact is not None:
            try:
                contact = normalize_phone(contact, 'contact')
            except ValueError as error:
                return _error(422, 'invalid_request', str(error))
        task = request.query.get('task')
        if task is not None and not TASK_ID.fullmatch(task):
            return _error(422, 'invalid_request', 'task must be a task id such as roof-quotes-oct')
        records = service.list(owner=await owner(request), limit=None)
        if channel:
            # The console lists phone calls and meetings on separate pages, each with its own totals.
            records = [record for record in records if record.get('channel') == channel]
        if contact:
            records = [record for record in records if record.get('channel') == 'phone'
                       and (record.get('brief') or {}).get('to') == contact]
        if task:
            records = [record for record in records
                       if ((record.get('brief') or {}).get('task') or {}).get('id') == task]
        service.backfill_prices(records)
        return public_json({'calls': records[:limit],
                            'spend': service.spend(records, tz_offset_minutes=tz_offset)})

    @handle
    async def get_call(request):
        return public_json(service.get(request.match_info['callId'], owner=await owner(request)))

    @handle
    async def wait_call(request):
        try:
            timeout = float(request.query.get('timeout', '60'))
        except ValueError:
            return _error(422, 'invalid_request', 'timeout must be a number of seconds')
        since = request.query.get('since')
        if since is not None and since != '' and not (since.isdigit() and len(since) <= 12):
            return _error(422, 'invalid_request', 'since must be a cursor from an earlier answer')
        only = request.query.get('only')
        if only is not None and only != 'requests':
            return _error(422, 'invalid_request', 'only must be requests')
        others = request.query.get('others')
        if others is not None and others not in ('true', 'false', '1', '0'):
            return _error(422, 'invalid_request', 'others must be true or false')
        others = others in ('true', '1')
        if (only or others) and since is None:
            since = ''  # following requests is following live, from the start
        record = await service.wait(request.match_info['callId'], timeout=timeout,
                                    owner=await owner(request), since=since, only=only,
                                    others=others)
        return public_json(record)

    @handle
    async def reply_to_request(request):
        # The owner first: a bad owner is refused before anything else is read.
        call_owner = await owner(request)
        payload = await read_json(request)
        if not isinstance(payload, dict):
            return _error(422, 'invalid_request', 'a reply is an object')
        extra = set(payload) - {'type', 'text', 'announce', 'ok', 'details'}
        if extra:
            return _error(422, 'invalid_request', 'unknown fields: ' + name_list(extra))
        if payload.get('type') not in ('status', 'done'):
            return _error(422, 'invalid_request', 'type must be status or done')
        if not isinstance(payload.get('text'), str):
            return _error(422, 'invalid_request', 'text is required')
        for name in ('announce', 'ok'):
            if not isinstance(payload.get(name, False), bool):
                return _error(422, 'invalid_request', f'{name} must be true or false')
        if payload.get('details') is not None and not isinstance(payload['details'], str):
            return _error(422, 'invalid_request', 'details must be text')
        if payload['type'] == 'status' and 'ok' in payload:
            return _error(422, 'invalid_request', 'ok is for done')
        if payload['type'] == 'done' and 'announce' in payload:
            return _error(422, 'invalid_request', 'announce is for status; done is always told')
        result = await service.reply(
            request.match_info['callId'], request.match_info['requestId'],
            owner=call_owner, type=payload['type'], text=payload['text'],
            announce=payload.get('announce', False), ok=payload.get('ok', True),
            details=payload.get('details'))
        return public_json(result)

    @handle
    async def instruct_call(request):
        payload = await read_json(request)
        extra = set(payload) - {'text', 'silent'}
        if extra:
            return _error(422, 'invalid_request', 'unknown fields: ' + name_list(extra))
        if not isinstance(payload.get('silent', False), bool):
            return _error(422, 'invalid_request', 'silent must be true or false')
        result = await service.instruct(request.match_info['callId'], payload.get('text'),
                                        owner=await owner(request),
                                        silent=payload.get('silent', False))
        return public_json(result)

    @handle
    async def end_call(request):
        record = await service.end(request.match_info['callId'], owner=await owner(request))
        return public_json(record)

    @handle
    async def transfer_call(request):
        result = await service.transfer(request.match_info['callId'], owner=await owner(request))
        return public_json(result)

    @handle
    async def call_events(request):
        call_id = request.match_info['callId']
        call_owner = await owner(request)
        record = service.get(call_id, owner=call_owner)
        if request.query.get('format') == 'json':
            # Polling clients (the local console) read a page of events after a cursor, with
            # the record's version as it was read.
            events = service.events(call_id, after=request.query.get('after'))
            return public_json({'events': events[:500], 'version': record['version']})
        response = web.StreamResponse(status=200, headers={
            'Content-Type': 'text/event-stream',
            'Cache-Control': 'no-cache',
            'Connection': 'keep-alive',
        })
        await response.prepare(request)
        after = request.headers.get('Last-Event-ID')
        loop = asyncio.get_running_loop()
        last_heartbeat = loop.time()
        try:
            while True:
                for event in service.events(call_id, after=after):
                    chunk = (f'id: {event["id"]}\nevent: {event["type"]}\n'
                             f'data: {json.dumps(event, ensure_ascii=False)}\n\n')
                    await response.write(chunk.encode('utf-8'))
                    after = event['id']
                if service.get(call_id, owner=call_owner)['status'] in TERMINAL \
                        and not service.events(call_id, after=after):
                    break
                if loop.time() - last_heartbeat >= sse_heartbeat_interval:
                    await response.write(b': heartbeat\n\n')
                    last_heartbeat = loop.time()
                await service.wait_for_change(call_id, sse_poll_interval)
        except (asyncio.CancelledError, ConnectionResetError, BrokenPipeError):
            return response
        try:
            await response.write_eof()
        except Exception:
            pass
        return response

    @handle
    async def get_profile(request):
        return public_json(service.profile(await owner(request)))

    @handle
    async def update_profile(request):
        payload = await read_json(request)
        return public_json(await service.update_profile(await owner(request), payload))

    @handle
    async def call_recording(request):
        call_id = request.match_info['callId']
        fmt = request.query.get('format', 'wav')
        body, content_type = await service.recording(call_id, owner=await owner(request), fmt=fmt)
        return web.Response(body=body, content_type=content_type, headers={
            'Content-Disposition': f'attachment; filename="{call_id}.{fmt}"',
            'Cache-Control': 'no-store',
        })

    @handle
    async def listen_call(request):
        """Both sides of a call in progress, as NDJSON: the format line first, then
        {"side", "audio"} chunks (base64) until the call ends."""
        tap = service.listen(request.match_info['callId'], owner=await owner(request))
        response = web.StreamResponse(status=200, headers={
            'Content-Type': 'application/x-ndjson', 'Cache-Control': 'no-store',
            'X-Content-Type-Options': 'nosniff'})
        await response.prepare(request)
        try:
            async for chunk in tap.chunks():
                await response.write(ndjson(chunk))
        except (ConnectionResetError, asyncio.CancelledError):
            raise
        except Exception:
            pass
        return response

    @handle
    async def save_note(request):
        payload = await read_json(request)
        if not isinstance(payload, dict) or set(payload) - {'text'}:
            return _error(422, 'invalid_request', 'a note is {"text": "..."}')
        record = service.save_note(request.match_info['callId'], payload.get('text'),
                                   owner=await owner(request))
        return public_json(record)

    @handle
    async def list_contacts(request):
        return public_json(service.contacts(await owner(request)))

    @handle
    async def get_contact(request):
        return public_json(service.contact(await owner(request), request.match_info['number']))

    @handle
    async def update_contact(request):
        payload = await read_json(request)
        return public_json(service.update_contact(await owner(request), request.match_info['number'], payload))

    @handle
    async def forget_contact(request):
        return public_json(service.forget_contact(await owner(request), request.match_info['number']))

    @handle
    async def get_do_not_call(request):
        # ?removed=1: also the numbers taken off the list, which it keeps on record.
        return public_json(service.do_not_call(await owner(request),
                                               removed=request.query.get('removed') in ('1', 'true')))

    @handle
    async def update_do_not_call(request):
        payload = await read_json(request)
        return public_json(service.update_do_not_call(await owner(request), payload))

    @handle
    async def list_voices(request):
        from meeting_line import voice_defaults
        env = service.settings(await owner(request))
        from voice_core import VOICE_LANGUAGES
        defaults = voice_defaults(env)
        voices = list(available_voices(env))
        # default: the phone calls' one, as before there were two. languages: each documented
        # voice's language; a voice from SMITLINE_EXTRA_VOICES has none.
        return public_json({'default': defaults['phone'], 'defaults': defaults, 'voices': voices,
                            'languages': {name: VOICE_LANGUAGES[name] for name in voices
                                          if name in VOICE_LANGUAGES}})

    @handle
    async def how_to(request):
        """What an agent can tell the user about Smitline: ?topic= (overview by default) and, from a
        hosted gateway, ?client= (the app asking), which only the hooks read."""
        call_owner = await owner(request)
        return public_json(await service.how_to(call_owner, request.query.get('topic'),
                                                request.query.get('client')))

    async def openapi(_request):
        return web.json_response(json.loads(OPENAPI_PATH.read_text(encoding='utf-8')))

    app.router.add_post('/v1/calls/check', check_call)
    app.router.add_post('/v1/calls', create_call)
    app.router.add_get('/v1/calls', list_calls)
    app.router.add_get('/v1/calls/{callId}', get_call)
    app.router.add_get('/v1/calls/{callId}/wait', wait_call)
    app.router.add_get('/v1/calls/{callId}/events', call_events)
    app.router.add_post('/v1/calls/{callId}/instructions', instruct_call)
    app.router.add_post('/v1/calls/{callId}/requests/{requestId}/reply', reply_to_request)
    app.router.add_post('/v1/calls/{callId}/end', end_call)
    app.router.add_post('/v1/calls/{callId}/transfer', transfer_call)
    app.router.add_get('/v1/calls/{callId}/recording', call_recording)
    app.router.add_get('/v1/calls/{callId}/listen', listen_call)
    app.router.add_post('/v1/calls/{callId}/note', save_note)
    app.router.add_get('/v1/contacts', list_contacts)
    app.router.add_get('/v1/contacts/{number}', get_contact)
    app.router.add_patch('/v1/contacts/{number}', update_contact)
    app.router.add_delete('/v1/contacts/{number}', forget_contact)
    app.router.add_get('/v1/voices', list_voices)
    app.router.add_get('/v1/how-to', how_to)
    app.router.add_get('/v1/profile', get_profile)
    app.router.add_patch('/v1/profile', update_profile)
    app.router.add_get('/v1/do-not-call', get_do_not_call)
    app.router.add_patch('/v1/do-not-call', update_do_not_call)
    app.router.add_get('/v1/openapi.json', openapi)
