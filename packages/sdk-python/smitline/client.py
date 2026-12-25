"""Local Smitline Python SDK: phone calls and meetings through the runtime daemon."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

SCHEMA_VERSION = 1
SDK_VERSION = '0.3.23'

def redact(value: Any) -> str:
    import re
    text = '' if value is None else str(value)
    text = re.sub(r'Bearer\s+\S+', 'Bearer [redacted]', text, flags=re.I)
    text = re.sub(r'\bsk-[A-Za-z0-9_-]{8,}\b', '[redacted]', text)
    text = re.sub(r'[A-Za-z0-9+/_-]{40,}', '[redacted]', text)
    return text


class SmitlineError(Exception):
    def __init__(self, message, *, code='runtime', status=None, archive_path=None):
        super().__init__(redact(message))
        self.code = code
        self.status = status
        self.archive_path = archive_path


class ValidationError(SmitlineError):
    def __init__(self, message, **extra):
        extra.setdefault('code', 'validation')
        super().__init__(message, **extra)


class StartupError(SmitlineError):
    def __init__(self, message, **extra):
        extra.setdefault('code', 'startup')
        super().__init__(message, **extra)


class RuntimeError(SmitlineError):
    def __init__(self, message, **extra):
        extra.setdefault('code', extra.get('code') or 'runtime')
        super().__init__(message, **extra)


class FinalizationError(SmitlineError):
    def __init__(self, message, **extra):
        extra.setdefault('code', extra.get('code') or 'finalization')
        super().__init__(message, **extra)


class InterruptError(SmitlineError):
    def __init__(self, message='interrupted', **extra):
        extra.setdefault('code', 'interrupt')
        super().__init__(message, **extra)



def _map_http_error(status, payload, fallback):
    mapped = _map_http_error_class(status, payload, fallback)
    error = (payload or {}).get('error') or {}
    mapped.details = {key: value for key, value in error.items() if key not in ('code', 'message')}
    return mapped


def _map_http_error_class(status, payload, fallback):
    error = (payload or {}).get('error') or {}
    code = error.get('code') or fallback
    message = redact(error.get('message') or fallback)
    if status in {400, 422}:
        return ValidationError(message, status=status, code=code)
    if status == 503 or code in {'supervisor_unavailable', 'daemon_unavailable'}:
        return StartupError(message, status=status, code=code)
    return RuntimeError(message, status=status, code=code)



class LoopbackTransport:
    def __init__(self, *, root=None, host='127.0.0.1', port=None, request=None, spawn_daemon=None,
                 is_port_open=None, read_auth=None, autostart=True, startup_timeout_s=60.0):
        self.root = Path(root or os.getcwd())
        self.host = host
        self.port = int(port or os.environ.get('SMITLINE_DAEMON_PORT') or 8765)
        self._request = request
        self._spawn_daemon = spawn_daemon if spawn_daemon is not None else (
            self._default_spawn if autostart else None
        )
        self._is_port_open = is_port_open or self._default_port_open
        self._read_auth = read_auth or self._default_read_auth
        self._startup_timeout_s = startup_timeout_s
        self._token = ''
        self._start_lock = threading.Lock()

    def _default_port_open(self):
        sock = socket.socket()
        sock.settimeout(0.3)
        try:
            sock.connect((self.host, self.port))
            return True
        except OSError:
            return False
        finally:
            sock.close()

    def _default_read_auth(self):
        path = self.root / '.smitline' / 'daemon.auth'
        try:
            raw = path.read_text(encoding='utf-8')
        except OSError:
            return ''
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return raw.strip()
        token = parsed.get('token')
        return token if isinstance(token, str) else ''

    def _default_spawn(self):
        script = self.root / 'start-runtime-daemon.sh'
        return subprocess.Popen(
            ['bash', str(script)],
            cwd=str(self.root),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            env={
                **os.environ,
                'SMITLINE_ROOT': str(self.root),
                'SMITLINE_DAEMON_HOST': self.host,
                'SMITLINE_DAEMON_PORT': str(self.port),
            },
        )

    def _ensure_daemon(self):
        if self._is_port_open():
            if not self._token:
                self._token = self._read_auth()
            return
        if self._spawn_daemon is None:
            raise StartupError('runtime daemon is not running', code='daemon_unavailable')
        with self._start_lock:
            if self._is_port_open():
                self._token = self._read_auth()
                return
            self._spawn_daemon()
            deadline = time.time() + self._startup_timeout_s
            while time.time() < deadline:
                if self._is_port_open():
                    self._token = self._read_auth()
                    return
                time.sleep(0.05)
            raise StartupError('runtime daemon did not become ready', code='daemon_unavailable')

    def _http(self, method, path, body=None, headers=None, retried=False, timeout=30):
        self._ensure_daemon()
        if not self._token:
            self._token = self._read_auth()
        if self._request:
            try:
                return self._request(method, path, body=body, token=self._token)
            except SmitlineError as error:
                if error.status == 401 and not retried:
                    self._token = self._read_auth()
                    if self._token:
                        return self._http(method, path, body=body, headers=headers, retried=True,
                                          timeout=timeout)
                raise
        payload = None if body is None else json.dumps(body).encode('utf-8')
        request_headers = {
            'Authorization': f'Bearer {self._token}',
            **(headers or {}),
        }
        if payload is not None:
            request_headers['Content-Type'] = 'application/json'
        req = urllib.request.Request(
            f'http://{self.host}:{self.port}{path}',
            data=payload,
            method=method,
            headers=request_headers,
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                raw_body = response.read()
                status = response.status
        except urllib.error.HTTPError as error:
            raw_body = error.read()
            status = error.code
        except OSError as error:
            raise StartupError(redact(error), code='daemon_unavailable') from error
        if status == 401 and not retried:
            self._token = self._read_auth()
            if self._token:
                return self._http(method, path, body=body, headers=headers, retried=True, timeout=timeout)
        if status >= 400:
            try:
                parsed = json.loads(raw_body.decode('utf-8') or '{}')
            except json.JSONDecodeError:
                parsed = {'error': {'message': raw_body[:200].decode('utf-8', 'replace')}}
            raise _map_http_error(status, parsed, f'{method} {path} failed')
        try:
            return json.loads(raw_body.decode('utf-8') or '{}')
        except json.JSONDecodeError:
            return {'error': {'message': raw_body[:200].decode('utf-8', 'replace')}}

    def check_call(self, brief):
        return self._http('POST', '/v1/calls/check', brief)

    def start_call(self, brief):
        return self._http('POST', '/v1/calls', brief)

    def get_call(self, call_id):
        return self._http('GET', f'/v1/calls/{quote(call_id)}')

    def wait_for_call(self, call_id, timeout_seconds=60, since=None, only=None, others=None):
        timeout = max(0, min(float(timeout_seconds or 0), 300))
        follow = '' if since is None else f'&since={quote(str(since))}'
        if only:
            follow += f'&only={quote(str(only))}'
        if others:
            follow += '&others=true'
        return self._http('GET', f'/v1/calls/{quote(call_id)}/wait?timeout={timeout:g}{follow}',
                          timeout=timeout + 15)

    def reply_to_request(self, call_id, request_id, reply):
        return self._http('POST', f'/v1/calls/{quote(call_id)}/requests/{quote(request_id)}/reply',
                          reply)

    def list_calls(self, limit=20, *, channel=None, contact=None, task=None):
        query = {'limit': max(1, min(int(limit or 20), 100))}
        query.update({key: value for key, value in (('channel', channel), ('contact', contact),
                                                    ('task', task)) if value})
        return self._http('GET', f'/v1/calls?{urlencode(query)}')

    def save_call_note(self, call_id, text):
        return self._http('POST', f'/v1/calls/{quote(call_id)}/note', {'text': text})

    def list_contacts(self):
        return self._http('GET', '/v1/contacts')

    def get_contact(self, number):
        return self._http('GET', f'/v1/contacts/{quote(number, safe="")}')

    def update_contact(self, number, changes):
        return self._http('PATCH', f'/v1/contacts/{quote(number, safe="")}', changes)

    def forget_contact(self, number):
        return self._http('DELETE', f'/v1/contacts/{quote(number, safe="")}')

    def instruct_call(self, call_id, text, silent=False):
        body = {'text': text, 'silent': True} if silent else {'text': text}
        return self._http('POST', f'/v1/calls/{quote(call_id)}/instructions', body)

    def get_profile(self):
        return self._http('GET', '/v1/profile')

    def update_profile(self, update):
        return self._http('PATCH', '/v1/profile', update)

    def get_do_not_call(self):
        return self._http('GET', '/v1/do-not-call')

    def update_do_not_call(self, update):
        return self._http('PATCH', '/v1/do-not-call', update)

    def end_call(self, call_id):
        return self._http('POST', f'/v1/calls/{quote(call_id)}/end', {})

    def transfer_call(self, call_id):
        return self._http('POST', f'/v1/calls/{quote(call_id)}/transfer', {})

    def list_voices(self):
        return self._http('GET', '/v1/voices')

    def how_to(self, topic=None, client=None):
        query = {key: value for key, value in (('topic', topic), ('client', client)) if value}
        return self._http('GET', '/v1/how-to' + (f'?{urlencode(query)}' if query else ''))


def create_loopback_transport(**options):
    return LoopbackTransport(**options)


class Smitline:
    def __init__(self, *, transport=None, **options):
        self._transport = transport or create_loopback_transport(**options)

    async def _offload(self, call, *args, **kwargs):
        """Run one blocking transport call off the event loop, as wait_for_call does."""
        return await asyncio.to_thread(call, *args, **kwargs)

    async def check_call(self, brief):
        """Validate a call brief and report missing configuration without dialing."""
        return await self._offload(self._transport.check_call, brief)

    async def start_call(self, brief):
        """Place a phone call (channel 'phone', ``to`` an E.164 number) or join a meeting
        (channel 'meeting', ``to`` the Zoom, Teams, Google Meet or Daily invite URL, or ``"new"`` for a
        meeting Smitline starts itself, whose link comes back as the call's ``to``); returns the
        queued call. Safe to send again when the answer is lost: a call the same brief has under way
        comes back (``alreadyStarted``), and another brief for its number or meeting is refused
        (error code ``call_in_progress``, ``details['callId']``)."""
        return await self._offload(self._transport.start_call, brief)

    async def get_call(self, call_id):
        return await self._offload(self._transport.get_call, call_id)

    async def wait_for_call(self, call_id, timeout_seconds=60, *, since=None, only=None,
                            others=None):
        """Wait until the call is terminal or the timeout (at most 300 s) passes. With `since`
        ('' at first, then the last answer's live['cursor']) it follows the call live: the answer
        also comes once new talk has gathered (about 12 s), with live['transcript'] holding the new
        lines, and at once for a request (live['requests']) or a status change. only='requests'
        wakes for requests alone.
        others=True also watches your other calls in progress: a new request on any of them
        wakes the wait, and live['otherRequests'] lists the ones you have not answered yet."""
        return await self._offload(self._transport.wait_for_call, call_id, timeout_seconds,
                                   since, only, others)

    async def reply_to_request(self, call_id, request_id, *, type, text, announce=None, ok=None,
                               details=None):
        """Answer a request from the call: type 'status' (any number of times; announce=True has
        the voice say it now) or 'done' (once; ok=False when it could not be done)."""
        reply = {'type': type, 'text': text}
        reply.update({key: value for key, value in (('announce', announce), ('ok', ok),
                                                    ('details', details)) if value is not None})
        return await self._offload(self._transport.reply_to_request, call_id, request_id, reply)

    async def list_calls(self, limit=20, *, channel=None, contact=None, task=None):
        """Newest first; only phone calls or meetings, one number's calls, or one task's."""
        listing = await self._offload(self._transport.list_calls, limit, channel=channel, contact=contact, task=task)
        return listing['calls']

    async def save_call_note(self, call_id, text):
        """Save a note on a finished call for later calls to start with (brief carryFrom)."""
        return await self._offload(self._transport.save_call_note, call_id, text)

    async def list_contacts(self):
        """Every number called or calling, with its saved name, notes, and automatic context."""
        contacts = await self._offload(self._transport.list_contacts)
        return contacts['contacts']

    async def get_contact(self, number):
        """One contact, its calls, and the notes a new call to it would start with."""
        return await self._offload(self._transport.get_contact, number)

    async def update_contact(self, number, changes):
        """Set name, notes, or autoContext; '' or False clears."""
        return await self._offload(self._transport.update_contact, number, changes)

    async def forget_contact(self, number):
        """Forget what was saved for a number; its call records stay."""
        return await self._offload(self._transport.forget_contact, number)

    async def instruct_call(self, call_id, text, silent=False):
        return await self._offload(self._transport.instruct_call, call_id, text, silent)

    async def get_profile(self):
        return await self._offload(self._transport.get_profile)

    async def update_profile(self, update):
        """Merge into the profile: fields replace, people upsert by name, removePeople drops names,
        and {'voices': {'phone': ..., 'meeting': ...}} sets the default voices ('' for the default)."""
        return await self._offload(self._transport.update_profile, update)

    async def get_do_not_call(self):
        """Numbers Smitline refuses to call because the person asked not to be called again."""
        return await self._offload(self._transport.get_do_not_call)

    async def update_do_not_call(self, update):
        """Add numbers ({'add': [...]}) or remove them ({'remove': [...]})."""
        return await self._offload(self._transport.update_do_not_call, update)

    async def end_call(self, call_id):
        return await self._offload(self._transport.end_call, call_id)

    async def transfer_call(self, call_id):
        return await self._offload(self._transport.transfer_call, call_id)

    async def list_voices(self):
        """{'voices': [...], 'languages': {voice: its language}, 'defaults': {'phone': ...,
        'meeting': ...}, 'default': the phone one}."""
        return await self._offload(self._transport.list_voices)

    async def how_to(self, topic=None, client=None):
        """What an agent can tell the user about Smitline: {'topic', 'text', 'links'}. topic is
        overview (the default), using, following, pricing, account, troubleshooting or rules; a hosted
        gateway names the app asking as client, such as 'chatgpt' or 'claude'."""
        return await self._offload(self._transport.how_to, topic, client)


# Names from before the product was called Smitline.
Colleague = Smitline
ColleagueError = SmitlineError
