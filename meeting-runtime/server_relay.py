"""With two call servers on one data folder (servers.py), whatever is asked about a call goes to the
server running it. An app has one address and never learns which server has its call.

Passed on: every /v1/calls/<id>... request for a call the other server runs, and a new call that
serves a request on one (forRequest), so both sides of a request stay on one server.
"""
import json
import logging
import re

import aiohttp
from aiohttp import web

import ops_log

log = logging.getLogger('smitline.servers')
CALL_PATH = re.compile(r'^/v1/calls/(call-[0-9a-f]{16})(?:/|$)')
# Set on what one server passes to the other, which then answers it itself, whatever it finds.
RELAYED = 'X-Smitline-Relayed'
# Headers of one connection, not of the request or answer they come with.
HOP_BY_HOP = frozenset({
    'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization', 'te', 'trailer',
    'transfer-encoding', 'upgrade', 'host', 'content-length',
})
CONNECT_SECONDS = 5


def _served_call(raw):
    """The call whose request a new call's brief serves (forRequest), or None."""
    try:
        served = json.loads(raw).get('forRequest')
        return served.get('callId') if isinstance(served, dict) else None
    except (ValueError, AttributeError, UnicodeDecodeError):
        return None


def create_relay(servers):
    """The middleware, after the one that checks the request's token. aiohttp reads a request's body
    once and keeps it, so a request answered here after all still has it."""
    state = {}

    def session():
        if state.get('session') is None or state['session'].closed:
            # No limit on connections: one request that waits (wait_for_call) holds one for minutes.
            state['session'] = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=None, connect=CONNECT_SECONDS),
                connector=aiohttp.TCPConnector(limit=0), auto_decompress=False)
        return state['session']

    async def holder(request):
        if servers.name is None or RELAYED in request.headers:
            return None
        match = CALL_PATH.match(request.path)
        if match:
            return servers.holder(match[1])
        if request.method == 'POST' and request.path == '/v1/calls' and servers.others():
            return servers.holder(_served_call(await request.read()))
        return None

    @web.middleware
    async def relay(request, handler):
        name = await holder(request)
        if name is None:
            return await handler(request)
        address = servers.address(name)
        if address is None:
            return unavailable()
        url, token = address
        headers = {key: value for key, value in request.headers.items() if key.lower() not in HOP_BY_HOP}
        headers[RELAYED] = servers.name
        if (request.get('smitline_auth') or {}).get('kind') == 'launch':
            # Each server has its own token for this computer; API tokens are both servers'.
            headers['Authorization'] = 'Bearer ' + token
        body = await request.read()
        try:
            answer = await session().request(request.method, url + request.raw_path, headers=headers,
                                             data=body or None, allow_redirects=False)
        except (aiohttp.ClientError, TimeoutError) as error:
            if await holder(request) != name:
                # It finished the call and stopped since: the record both share has the rest.
                return await handler(request)
            ops_log.event(log, logging.WARNING, 'the call server running a call did not answer',
                          server=name, error=type(error).__name__)
            return unavailable()
        response = web.StreamResponse(status=answer.status, reason=answer.reason)
        for key, value in answer.headers.items():
            if key.lower() not in HOP_BY_HOP:
                response.headers.add(key, value)
        if answer.content_length is not None:
            response.content_length = answer.content_length
        try:
            await response.prepare(request)
            async for chunk in answer.content.iter_any():
                await response.write(chunk)
            await response.write_eof()
        finally:
            # Also when the app went away: the other server then sees a listener leave.
            answer.close()
        return response

    async def close(_app=None):
        if state.get('session') is not None:
            await state['session'].close()

    relay.close = close
    return relay


def unavailable():
    return web.json_response({'error': {
        'code': 'server_unavailable',
        'message': 'The server running this call did not answer. Try again in a moment.'}}, status=503)
