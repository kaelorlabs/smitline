"""Transport-neutral GPT-Live session: connect, start, stream audio, append context, close.

A "line" (phone, meeting browser) owns the audio device on one side; this
module owns the GPT-Live WebSocket on the other. Event names follow the
GPT-Live WebSocket reference.
"""
import asyncio
import base64
from datetime import datetime, timezone
import json
import logging
import os
import time
from uuid import uuid4

from startup_input import clip_tokens


logger = logging.getLogger('colleague.voice')

LIVE_URL = 'wss://api.openai.com/v1/live/sessions'
# The voice model of every call and meeting. OpenAI deprecated gpt-live-1 on 2026-12-01 and shuts
# it down on 2027-06-01; gpt-live-1.1 takes the same session configuration and events.
# SMITLINE_VOICE_MODEL picks another of LIVE_MODELS for the whole installation (live_model); each
# one has a price in call_costs.VOICE_PER_MINUTE.
LIVE_MODEL = 'gpt-live-1.1'
LIVE_MODELS = ('gpt-live-1.1', 'gpt-live-1')
PCM24 = {'type': 'audio/pcm', 'rate': 24000}
PCMU8 = {'type': 'audio/pcmu', 'rate': 8000}
DEFAULT_VOICE = 'marin'
# GPT-Live output voices, the same for gpt-live-1.1 and gpt-live-1. The text-to-speech API
# uses a different list, so these are not interchangeable.
GPT_LIVE_VOICES = (
    'marin', 'vesper', 'quartz', 'ripple', 'willow', 'stone', 'gleam', 'meridian', 'bossa',
    'tempo', 'beacon', 'delta', 'cinder', 'nuri', 'juni', 'flitz', 'brise', 'sillage', 'nira',
    'harema', 'shida', 'noeul',
)
# Each voice's language, from the "Language" column of OpenAI's GPT-Live voice table, so a voice
# is chosen for the language the call is in. marin, the default, is not in that table.
VOICE_LANGUAGES = {
    'marin': 'English', 'vesper': 'English', 'quartz': 'English', 'ripple': 'English',
    'willow': 'English', 'stone': 'English', 'gleam': 'English', 'meridian': 'English',
    'bossa': 'Portuguese', 'tempo': 'Portuguese', 'beacon': 'English', 'delta': 'English',
    'cinder': 'English', 'nuri': 'German', 'juni': 'German', 'flitz': 'German', 'brise': 'French',
    'sillage': 'French', 'nira': 'Hindi', 'harema': 'Japanese', 'shida': 'Japanese',
    'noeul': 'Korean',
}
# How each voice presents, from the "Presentation" column of the same table. marin is described
# elsewhere as a woman's voice, and spoke of itself as one on calls.
VOICE_GENDERS = {
    'marin': 'feminine', 'quartz': 'feminine', 'ripple': 'masculine', 'vesper': 'masculine',
    'willow': 'feminine', 'stone': 'masculine', 'gleam': 'feminine', 'meridian': 'masculine',
    'bossa': 'feminine', 'tempo': 'masculine', 'beacon': 'masculine', 'delta': 'feminine',
    'cinder': 'masculine', 'nuri': 'feminine', 'juni': 'feminine', 'flitz': 'masculine',
    'brise': 'feminine', 'sillage': 'masculine', 'nira': 'feminine', 'harema': 'feminine',
    'shida': 'masculine', 'noeul': 'feminine',
}
APPEND_KINDS = ('session.thinking.append', 'session.commentary.append',
                'session.instructions.append')


class LiveSessionError(RuntimeError):
    """A session that failed before it started: OpenAI's error code, its message and its type."""

    def __init__(self, code, message='', kind=None):
        super().__init__(message or code)
        self.code = code
        self.kind = kind


# In an error's code or type: OpenAI refuses the key, the permission, the credit, or the request.
_REFUSED = ('auth', 'invalid', 'permission', 'not_found', 'quota', 'billing', 'credit', 'spend_limit',
            'usage_limit')


def worth_retrying(error):
    """Whether a session that failed to start may start when tried again at once. Not when OpenAI
    refused it: over HTTP that is any 4xx, where no credit and a rate limit look the same."""
    status = getattr(error, 'status', None)
    if isinstance(status, int) and 400 <= status < 500:
        return False
    said = f"{getattr(error, 'code', '')} {getattr(error, 'kind', '')}".lower()
    return not any(word in said for word in _REFUSED)


def append_event(kind, content, delegation_id=None):
    """Context appends take plain text up to 500 tokens and a delegation id or null."""
    if kind not in APPEND_KINDS:
        raise ValueError(f'unsupported append kind {kind}')
    text = clip_tokens(str(content or '').strip(), 500)
    if not text:
        return None
    return {
        'type': kind,
        'event_id': kind.split('.')[1] + '-' + uuid4().hex[:12],
        'delegation_id': delegation_id,
        'content': text,
    }


def gender_instructions(voice):
    """Which gender the voice speaks of itself in, matching how it sounds (no voice means GPT-Live's
    default). A voice whose presentation is unknown gets nothing, and keeps whichever it starts with."""
    gender = VOICE_GENDERS.get(str(voice or DEFAULT_VOICE).strip().lower())
    if not gender:
        return ''
    person = 'woman' if gender == 'feminine' else 'man'
    example = 'dungi' if gender == 'feminine' else 'dunga'
    return (f'\nYour voice sounds like a {person}\'s. In a language that marks your gender when you '
            f'speak of yourself (Hindi, French, Spanish and others), always use the {gender} forms '
            f'for yourself, as in Hindi "main bata {example}", even when an answer you pass on was '
            'written otherwise.')


def live_model(environ=None):
    """SMITLINE_VOICE_MODEL when it names one of LIVE_MODELS; anything else keeps LIVE_MODEL.

    Only a model Smitline has a price for is used, so every call's cost counts its voice."""
    env = os.environ if environ is None else environ
    name = str(env.get('SMITLINE_VOICE_MODEL') or '').strip()
    if not name:
        return LIVE_MODEL
    if name in LIVE_MODELS:
        return name
    logger.warning('Ignoring SMITLINE_VOICE_MODEL=%r: not one of %s', name[:40], ', '.join(LIVE_MODELS))
    return LIVE_MODEL


def session_config(*, instructions, audio_format=PCM24, voice=None, delegation=None,
                   seed_input=None, model=LIVE_MODEL):
    config = {
        'model': model,
        'store': False,
        'instructions': instructions + gender_instructions(voice),
        'audio': {'format': dict(audio_format)},
        'delegation': delegation or {'type': 'client'},
    }
    if voice:
        config['audio']['output'] = {'voice': voice}
    if seed_input:
        config['input'] = seed_input
    return config


async def _aiohttp_connect(url, api_key):
    from aiohttp import ClientSession, ClientTimeout
    session = ClientSession(timeout=ClientTimeout(total=None, sock_connect=30))
    try:
        ws = await session.ws_connect(url, headers={'Authorization': f'Bearer {api_key}'},
                                      max_msg_size=8 * 1024 * 1024)
    except BaseException:
        await session.close()
        raise
    return ws, session.close


class LiveSession:
    """One GPT-Live WebSocket session.

    Use as an async context manager; iterate events() for server events.
    Audio passes through base64-encoded in the session's configured format.
    """

    def __init__(self, api_key, config, *, connect=None, url=LIVE_URL):
        self.api_key = api_key
        self.config = config
        self.url = url
        self._connect = connect or _aiohttp_connect
        self._ws = None
        self._closer = None
        self.started = asyncio.Event()
        self.closed = asyncio.Event()
        self.session_id = None
        self.usage_seconds = 0
        self.close_reason = None
        self.closing = False  # told to close: nothing else is sent (OpenAI answers with errors)
        self._send_lock = asyncio.Lock()

    async def __aenter__(self):
        try:
            self._ws, self._closer = await self._connect(self.url, self.api_key)
            await self.send({'type': 'session.start', 'session': self.config})
        except BaseException:  # given up on, too: no session is left open, and billed, behind it
            await self.shutdown()
            raise
        return self

    async def __aexit__(self, *exc):
        await self.shutdown()

    async def send(self, payload):
        async with self._send_lock:
            if self._ws is None or self.closed.is_set():
                return False
            if self.closing and payload.get('type') != 'session.close':
                return False
            await self._ws.send_json(payload)
        return True

    async def send_audio(self, audio):
        """Accept raw bytes or an already base64-encoded string (Twilio passes base64)."""
        if not self.started.is_set():
            return False
        encoded = audio if isinstance(audio, str) else base64.b64encode(audio).decode('ascii')
        if not encoded:
            return False
        return await self.send({'type': 'session.input_audio.append', 'audio': encoded})

    async def append(self, kind, content, delegation_id=None):
        payload = append_event(kind, content, delegation_id)
        if payload is None:
            return False
        return await self.send(payload)

    async def submit_function_output(self, call_id, output):
        """Responses delegation: return a backend tool result and continue the response."""
        for payload in function_output_events(call_id, output):
            await self.send(payload)

    async def close(self):
        """Begin graceful shutdown; session.closed arrives through events()."""
        self.closing = True
        await self.send({'type': 'session.close'})

    async def shutdown(self):
        self.closed.set()
        ws, self._ws = self._ws, None
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass
        if self._closer is not None:
            closer, self._closer = self._closer, None
            try:
                await closer()
            except Exception:
                pass

    async def events(self):
        """Yield parsed server events; track startup, usage, and close."""
        from aiohttp import WSMsgType
        ws = self._ws
        if ws is None:
            return
        async for message in ws:
            if message.type != WSMsgType.TEXT:
                if message.type in (WSMsgType.CLOSED, WSMsgType.ERROR):
                    break
                continue
            try:
                event = json.loads(message.data)
            except ValueError:
                continue
            kind = event.get('type')
            if kind == 'session.started':
                self.session_id = (event.get('session') or {}).get('id')
                self.started.set()
            elif kind == 'session.usage.updated':
                self.usage_seconds = (event.get('usage') or {}).get('seconds', self.usage_seconds)
            elif kind == 'session.closed':
                self.usage_seconds = (event.get('usage') or {}).get('seconds', self.usage_seconds)
                self.close_reason = event.get('reason')
                yield event
                self.closed.set()
                return
            elif kind == 'error' and not self.started.is_set():
                error = event.get('error') or {}
                raise LiveSessionError(error.get('code') or 'live_error', error.get('message') or '',
                                       error.get('type'))
            yield event
        self.closed.set()


def function_output_events(call_id, output):
    """The two events that return a backend tool result and continue its response. Neither
    takes a delegation_id, which GPT-Live refuses there: the call_id ties the result to its call."""
    item = {'type': 'response.item.create', 'event_id': 'tool-' + uuid4().hex[:12],
            'item': {'type': 'function_call_output', 'call_id': call_id,
                     'output': output if isinstance(output, str) else json.dumps(output)}}
    more = {'type': 'response.create', 'event_id': 'continue-' + uuid4().hex[:12]}
    return item, more


def function_call_from(event):
    """Extract a completed backend function call from a response.event envelope."""
    if event.get('type') != 'response.event':
        return None
    inner = event.get('event') or {}
    item = inner.get('item') or {}
    if inner.get('type') != 'response.output_item.done' or item.get('type') != 'function_call':
        return None
    try:
        arguments = json.loads(item.get('arguments') or '{}')
    except ValueError:
        arguments = {}
    return {
        'delegation_id': event.get('delegation_id'),
        'call_id': item.get('call_id'),
        'name': item.get('name'),
        'arguments': arguments if isinstance(arguments, dict) else {},
    }


def backend_usage_from(event):
    """Backend token usage arrives in nested response.completed events."""
    if event.get('type') != 'response.event':
        return None
    inner = event.get('event') or {}
    if inner.get('type') != 'response.completed':
        return None
    response = inner.get('response') or {}
    usage = response.get('usage') or {}
    details = usage.get('input_tokens_details') or {}
    searches = sum(1 for item in response.get('output') or ()
                   if isinstance(item, dict) and item.get('type') == 'web_search_call')
    return {'input': int(usage.get('input_tokens') or 0),
            'cached': int(details.get('cached_tokens') or 0),
            'output': int(usage.get('output_tokens') or 0),
            'webSearches': searches}


BACKEND_DONE = frozenset({
    'response.completed', 'response.failed', 'response.incomplete', 'response.cancelled',
})


class BackendSteps:
    """The backend model's work during a call, one entry for each response: when it started, how long
    it took, how it ended, its tokens and the tools it called. Never what was said or written.

    It goes into the call's usage (backendSteps) for whoever follows the agent's work afterwards. The
    call's totals, which its cost is worked out from, are in backendTokens.
    """
    LIMIT = 100

    def __init__(self, clock=time.time):
        self.steps = []
        self._clock = clock
        self._open = {}  # delegation id -> (when its response started, the tools it called)

    def note(self, event):
        inner = event.get('event')
        if event.get('type') != 'response.event' or not isinstance(inner, dict):
            return
        kind, delegation, now = inner.get('type'), event.get('delegation_id'), self._clock()
        if kind == 'response.created':
            self._open[delegation] = (now, [])
            return
        call = function_call_from(event)
        if call is None and kind not in BACKEND_DONE:
            return
        started, tools = self._open.setdefault(delegation, (now, []))
        if call is not None:
            tools.append(str(call['name'])[:64])
            return
        del self._open[delegation]
        if len(self.steps) >= self.LIMIT:
            return
        step = {'at': datetime.fromtimestamp(started, timezone.utc).isoformat(
                    timespec='milliseconds').replace('+00:00', 'Z'),
                'ms': max(0, round((now - started) * 1000)),
                'status': kind.partition('.')[2]}
        step.update({key: value for key, value in (backend_usage_from(event) or {}).items() if value})
        if tools:
            step['tools'] = tools
        self.steps.append(step)

    def add(self, at, seconds, tokens, *, tools=(), model=None):
        """A response asked for outside the voice's session (phone_menu.py), as one of the steps.
        `model`: what gave it, when that is not the backend's model."""
        if len(self.steps) >= self.LIMIT:
            return
        step = {'at': at.isoformat(timespec='milliseconds').replace('+00:00', 'Z'),
                'ms': max(0, round(seconds * 1000)), 'status': 'completed'}
        step.update({key: value for key, value in tokens.items() if value})
        if tools:
            step['tools'] = list(tools)
        if model:
            step['model'] = model
        self.steps.append(step)


def backend_steps(value):
    """The entries of a backendSteps list that have the shape above, and nothing else of them: a
    meeting's list comes from its archive, which a container wrote."""
    found = []
    for item in value if isinstance(value, list) else ():
        if not isinstance(item, dict) or not isinstance(item.get('at'), str):
            continue
        step = {'at': item['at'][:40], 'status': str(item.get('status') or '')[:20]}
        for key in ('ms', 'input', 'cached', 'output', 'webSearches'):
            number = item.get(key)
            if isinstance(number, int) and not isinstance(number, bool) and number >= 0:
                step[key] = number
        tools = [name[:64] for name in item.get('tools') or () if isinstance(name, str)] \
            if isinstance(item.get('tools'), list) else []
        if tools:
            step['tools'] = tools[:20]
        found.append(step)
        if len(found) == BackendSteps.LIMIT:
            break
    return found
