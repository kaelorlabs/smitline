"""Calls: accept a brief, run it on a line (phone or meeting), and publish the result."""
import asyncio
import collections
import contextlib
import dataclasses
from datetime import datetime
import logging
import os
import re
import time

from call_brief import NEW_ROOM, BriefIncomplete, CallBrief, person_on_behalf_of
from call_costs import call_cost, spend, with_cost
import call_guard
from call_hooks import (
    LOCAL_OWNER, CallRefused, LineNotReady, MissingCredentials, maybe_await, owner_settings,
)
from call_result import (
    DEFAULT_SUMMARY_MODEL, ResponsesSummarizer, SummaryUnavailable, fallback_result,
    left_no_message, meeting_facts, phone_facts, result_from_handoff, result_without_conversation,
    transcript_entries, without_a_message,
)
from call_repeats import (
    CALL_IN_PROGRESS, NEW_ROOM_REPEAT_SECONDS, SETUP_WAIT_SECONDS, already_started, destinations_of,
    in_the_way, same_request, still_being_set_up, would_repeat,
)
from call_requests import (
    CONTEXT_LINES, KINDS, MAX_ASKED_BY, MAX_CONTEXT_LINE, MAX_DETAILS, MAX_REPLY_TEXT,
    MAX_REQUEST_TEXT, MAX_REQUESTS, MAX_STATUSES, OPEN_STATES, REQUEST_ID, chat_message, clean,
    clean_block, done_note, late_note, reply_note, retell_note, status_note, told,
)
from call_store import TERMINAL, CallNotFound, new_call_id
from file_lock import file_lock
import ops_log
from servers import OpenCalls, Servers


MAX_WAIT_SECONDS = 300
# A room Smitline starts itself stays open for the meeting's maxMinutes and the 10 minutes it may
# wait in it for the first person (daily_room.ADMISSION_TIMEOUT), and a little more.
ROOM_EXTRA_MINUTES = 15
# Following a call live: once something new is said, wait this long for more before answering,
# so one answer carries an exchange or two (a person's turn and the voice's reply take about 5 to
# 10 seconds on a phone call) rather than a line. Every answer costs the agent a tool call, and in
# apps that ask before each tool call a click, and each one is a chance for the agent to stop
# following: 2 seconds meant about 20 a minute, 12 seconds at most about 5. Nothing the agent must
# act on waits for it: a request, a status change and the end answer at once, so answers to people
# on the call are as fast as before. Only stepping in on what was said (send_call_instruction)
# comes up to 12 seconds later, and with canDo the voice passes on what it cannot answer anyway.
LIVE_SETTLE_SECONDS = 12.0
# How often a wait looks for requests on the owner's calls on the other call server (servers.py).
LOOK_ELSEWHERE_SECONDS = 3.0
# What was said: gathered for LIVE_SETTLE_SECONDS before a live wait answers.
TALK_EVENTS = frozenset({'call.transcript'})
# A request from the call wakes a live wait at once, without gathering talk.
REQUEST_EVENTS = frozenset({'call.request'})
# So do these status changes (not for only='requests'): ringing, waiting to be let into a meeting
# (or for the first person in a room), and connected. Not connecting, which start_call has just
# reported, nor summarizing: the conversation is over, and the end, which wakes the wait too,
# follows in seconds with the result. Each wake is one more tool call for the agent.
WAKING_STATUSES = frozenset({'ringing', 'waiting', 'in_progress'})
# So do these: a phone call going on hold and coming off it (phone_hold.py), and the owner's phone
# answering or not when the call rings it (phone_owner.py). On hold nothing is said for a long
# time, so the agent learns at once that it can wait longer, and when someone picks up.
WAKING_EVENTS = frozenset({'call.on_hold', 'call.hold_ended', 'call.owner_connected',
                           'call.owner_unavailable'})
# An agent counts as following a call while it waits on it live, and this many seconds after
# its last contact (a wait, a reply): long enough to act on what a wait brought back.
FOLLOW_GRACE = 90.0
# A call serving a request on another call (forRequest) reports these statuses to it.
REPORTED_STATUSES = frozenset({'ringing', 'in_progress', 'completed', 'failed', 'canceled'})
# Seconds a request may wait to be picked up before the voice is told it has not been.
PICKUP_SECONDS = 30.0
# Seconds after an answer reached the voice by which it should have been said on the call; if
# it was not (the voice was cut off, or moved on), it is given to the voice once more.
RETELL_AFTER = 35.0
# Extra seconds after that for an answer the voice is still in the middle of saying: the
# transcript has a sentence only once it is finished.
RETELL_GRACE = 10.0
# An answer also counts as said once the voice, cued to say it at a pause, spoke a turn of at
# least this many words that nobody cut off. Matching its words alone failed when the voice said
# it in another language or its own way: a Hindi call heard one answer three times (2026-11-16).
TOLD_TURN_WORDS = 6
# Seconds between checks for the phone provider's price after a call ends; providers fill
# it in within a minute or two, sometimes later.
PRICE_CHECK_DELAYS = (20, 60, 300, 1800)
# Older calls whose price is looked up in the background when the call list is read.
PRICE_BACKFILL_LIMIT = 50
# Long calls keep their opening (disclosure, early details) and the most recent lines.
TRANSCRIPT_HEAD = 60
TRANSCRIPT_TAIL = 340
# Statuses only move forward; a late Twilio callback must not undo progress.
STATUS_RANK = {
    'queued': 0, 'connecting': 1, 'ringing': 2, 'waiting': 2, 'in_progress': 3,
    'summarizing': 4, 'completed': 5, 'failed': 5, 'canceled': 5,
}
# Seconds a stop gives calls in progress to end (a phone call hangs up) and report what they
# used before what is left is cut off (SMITLINE_SHUTDOWN_GRACE).
SHUTDOWN_GRACE = 5.0
# Notes for later calls: one note's length, and what one call may start with.
MAX_NOTE = 1200
MAX_CARRIED = 10
MAX_CARRIED_CHARS = 4000


log = logging.getLogger('smitline.calls')


def call_seconds(record):
    """How long a finished call lasted, as its usage tells: the line's connected seconds for a
    phone call, the meeting's for a meeting. None when nothing was measured."""
    usage = record.get('usage') or {}
    for key in ('phoneSeconds', 'voiceSeconds'):
        value = usage.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return round(value)
    return None


def log_finished(record):
    """One line per finished call: its shape, never its number, brief or transcript. A failed call
    is a warning (refusals are ordinary: info), with the reason the record gives."""
    failed = record.get('status') == 'failed' and record.get('endReason') != 'refused'
    ops_log.event(log, logging.WARNING if failed else logging.INFO,
                  'call failed' if failed else 'call finished',
                  callId=record.get('id'), owner=record.get('owner'), channel=record.get('channel'),
                  direction=record.get('direction'), status=record.get('status'),
                  endReason=record.get('endReason'), outcome=(record.get('result') or {}).get('outcome'),
                  seconds=call_seconds(record), answered=bool(record.get('answeredAt')),
                  error=record.get('error') or None)


class CallError(Exception):
    def __init__(self, status, code, message, **details):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details


class CallContext:
    """What a line uses to report progress on one call."""

    def __init__(self, service, call_id, brief, owner):
        self.service = service
        self.call_id = call_id
        self.brief = brief
        self.owner = owner
        self.transcript = []
        # The agent's recent lines, with when they arrived: did it say what it was told to?
        self.agent_lines = collections.deque(maxlen=80)
        # When each request's answer was cued at a pause, and when the voice stopped for someone
        # (the line's call.answer_cued and call.interrupted events), for the same question.
        self.cued = {}
        self.interruptions = collections.deque(maxlen=80)
        self.ended = False
        # Outbound phone calls: whether the opening was heard to say it is an AI (None: not heard).
        self.disclosure = None
        # Where an outbound call goes (call_repeats.destinations_of). While it runs, no other is
        # started there. Empty for an incoming call, which stands in nobody's way.
        self.destinations = frozenset()

    def credentials(self, provider):
        return self.service.hooks.credentials(self.owner, provider)

    def settings(self):
        """The owner's settings (name, phone, voice, recording), not the installation's."""
        return owner_settings(self.service.hooks, self.owner)

    def profile(self):
        """The owner's profile (level-1 context); empty when the hooks keep none."""
        getter = getattr(self.service.hooks, 'profile', None)
        if getter is None:
            return {}
        try:
            return getter(self.owner) or {}
        except Exception:
            return {}

    def set_status(self, status, **fields):
        return self.service._set_status(self.call_id, status, **fields)

    def link(self, **refs):
        record = self.service.store.get(self.call_id)
        line = dict(record.get('line') or {})
        line.update({key: value for key, value in refs.items() if value is not None})
        self.service.store.update(self.call_id, line=line)

    def event(self, event_type, **data):
        if event_type == 'call.answer_cued' and data.get('sent'):
            self.cued[data.get('request')] = time.monotonic()
        elif event_type == 'call.interrupted':
            self.interruptions.append(time.monotonic())
        self.service._event(self.call_id, event_type, **data)

    def set_hold(self, hold):
        """A phone call's time on hold, as the call shows it (phone_hold.py): onHold, since
        (while on hold), seconds and times in all, the detector, and timedOut."""
        self.service.store.update(self.call_id, hold=dict(hold))
        self.service._signal(self.call_id)

    def said_after_cue(self, request_id, since):
        """Whether the voice, cued after `since` to say this request's answer, then spoke a whole
        turn (TOLD_TURN_WORDS or more) without being cut off."""
        cued = self.cued.get(request_id)
        if cued is None or cued < since:
            return False
        return any(at > cued and len(line.split()) >= TOLD_TURN_WORDS
                   and not any(cued < stopped <= at for stopped in self.interruptions)
                   for at, line in self.agent_lines)

    def recording_path(self):
        """Where the line writes this call's own recording (call_recorder.py)."""
        return self.service.store.recording_path(self.call_id)

    def recorded(self, seconds):
        """The line's own recording is complete: both sides, one WAV, kept with the call."""
        recording = {'seconds': int(seconds), 'format': 'wav', 'source': 'smitline'}
        self.service.store.update(self.call_id, recording=recording)
        self.service._event(self.call_id, 'call.recording', **recording)

    def request(self, message):
        """A request message from the voice (call_requests.RequestDesk): ask, add, or cancel."""
        return self.service.note_request(self.call_id, message)

    def agent_following(self):
        """Whether the agent that started the call follows it now, so can answer requests."""
        return self.service.agent_following(self.call_id)

    def record_do_not_call(self):
        """The person asked not to be called again (the voice's record_do_not_call tool)."""
        return self.service.record_do_not_call(self.call_id, source='voice')

    def do_not_call_refusal(self, number):
        """A CallRefused when `number` is on the owner's do-not-call list now, else None: checked
        again right before each leg is dialed, whatever was checked when the call was made."""
        return self.service.do_not_call_refusal(self.owner, number)

    def add_transcript(self, speaker, text):
        text = str(text or '').strip()
        if not text:
            return
        entry = {'speaker': speaker, 'text': text}
        if speaker == 'agent':
            self.agent_lines.append((time.monotonic(), text))
        self.transcript.append(entry)
        if len(self.transcript) > TRANSCRIPT_HEAD + TRANSCRIPT_TAIL:
            del self.transcript[TRANSCRIPT_HEAD]
        self.service._event(self.call_id, 'call.transcript', **entry)

    async def finish(self, end_reason, *, usage=None, handoff=None, error=None):
        if self.ended:
            return
        self.ended = True
        await self.service._finalize(self, end_reason, usage=usage or {}, handoff=handoff,
                                     error=error)

    async def refuse(self, refusal):
        """The line will not dial (a CallRefused, such as the do-not-call list): the call ends
        refused, as one the hooks refused when it started, with nothing dialed."""
        if self.ended:
            return
        self.ended = True
        await self.service._finalize(self, 'refused', usage={}, handoff=None,
                                     error=refusal.message, refused=refusal.code)


def carry_note(record):
    """What a finished call offers later calls: the agent's note, else its result's summary and
    details. None when it has neither."""
    note = record.get('carryNote') or {}
    if note.get('text'):
        return {'text': note['text'], 'by': 'agent'}
    result = record.get('result') or {}
    parts = [str(result.get('summary') or '').strip()]
    parts += [f'{item["label"]}: {item["value"]}' for item in result.get('details') or ()
              if isinstance(item, dict) and item.get('label') and item.get('value')]
    text = ' '.join(part for part in parts if part)
    return {'text': text[:MAX_NOTE], 'by': 'result'} if text else None


def note_line(item):
    """One carried note as the voice and the backend read it."""
    when = str(item.get('at') or '')[:10]
    return f'{item["contact"]}{f" ({when})" if when else ""}: {item["text"]}'


def served_update(record, status):
    """(text, reply type, ok) for what a call serving a request on another call (forRequest)
    tells that request at `status`. Never names the number called."""
    brief = record.get('brief') or {}
    meeting = record.get('channel') == 'meeting'
    who = ' '.join(str((brief.get('contact') or {}).get('name') or '').split())[:80]
    if status == 'ringing':
        return f'Calling {who or "them"} now; it is ringing.', 'status', True
    if status == 'in_progress':
        if meeting:
            return 'Joined the meeting.', 'status', True
        return f'{who or "They"} picked up; the call is under way.', 'status', True
    if status == 'completed':
        result = record.get('result') or {}
        summary = ' '.join(str(result.get('summary') or '').split())[:400]
        ok = result.get('outcome') in ('achieved', 'partial')
        return (f'The call is over: {summary}' if summary else 'The call is over.'), 'done', ok
    if status == 'canceled':
        return 'The call was canceled before it connected.', 'done', False
    error = ' '.join(str(record.get('error') or '').split())
    if re.match(r'^[A-Z][A-Za-z0-9_]*: ', error):
        error = error.split(': ', 1)[1]  # "TunnelBlocked: ..." -> what went wrong, in words
    return (f'The call could not be made: {error[:300]}' if error
            else 'The call could not be made.'), 'done', False


class CallService:
    def __init__(self, store, *, hooks, lines, summarizer_factory=None, environ=None,
                 price_check_delays=PRICE_CHECK_DELAYS, shutdown_grace=SHUTDOWN_GRACE,
                 follow_grace=FOLLOW_GRACE, pickup_seconds=PICKUP_SECONDS, clock=time.monotonic,
                 retell_after=RETELL_AFTER, retell_grace=RETELL_GRACE, servers=None,
                 purpose_judge_factory=None):
        self.store = store
        # The other call server of this data folder, while there is one (servers.py).
        self.servers = servers or Servers(store.root.parent / 'servers')
        self.retiring = False
        self.retell_after = retell_after
        self.retell_grace = retell_grace
        self.follow_grace = follow_grace
        self.pickup_seconds = pickup_seconds
        self._clock = clock
        self._waiting = {}  # call id -> live waits in progress
        self._followed = {}  # call id -> clock time of the agent's last contact
        # Live waits with others=True also watch the owner's other calls for requests.
        self._watching = {}  # owner -> such waits in progress
        self._watched = {}  # owner -> clock time the last one ended
        self._owner_changed = {}  # owner -> event set when one of its calls gets a request
        self._owner_requests = {}  # owner -> count of request messages on its calls
        self.price_check_delays = tuple(price_check_delays)
        self._price_checked = set()
        self.hooks = hooks
        self.lines = dict(lines or {})
        self._environ = environ
        self._summarizer_factory = summarizer_factory or self._default_summarizer
        # api key -> what asks what a call is for (call_guard.PurposeJudge); None asks nothing.
        self.purpose_judge_factory = purpose_judge_factory
        self.shutdown_grace = shutdown_grace
        self._contexts = OpenCalls(self.servers)
        # Outbound calls being set up: (owner, destination) -> an event set once the request that
        # got there first has its call or its refusal (_create).
        self._starting = {}
        self._tasks = set()
        self._call_tasks = {}  # call id -> the task running it on its line
        self._changed = {}
        # Calls closed before they could finish (a stop, a restart): their usage is still
        # recorded, once each, so a hosted deployment settles what call_started held.
        self._unsettled = []
        # Meeting calls a previous daemon left open: their meeting may still be running, adopted
        # by the meeting supervisor at startup. resume_meetings() follows or closes each.
        self._resumable = []
        self._reconciled = False

    @property
    def environ(self):
        if self._environ is not None:
            return self._environ
        return getattr(self.hooks, 'environ', os.environ)

    def _default_summarizer(self, owner):
        key = self.hooks.credentials(owner, 'openai')['apiKey']
        model = self.environ.get('SMITLINE_SUMMARY_MODEL') or DEFAULT_SUMMARY_MODEL
        return ResponsesSummarizer(key, model=model)

    # Events and status ---------------------------------------------------

    def _signal(self, call_id):
        changed = self._changed.pop(call_id, None)
        if changed is not None:
            changed.set()

    def _signal_owner(self, owner):
        """A request came in on one of the owner's calls: wake waits watching its other calls."""
        self._owner_requests[owner] = self._owner_requests.get(owner, 0) + 1
        changed = self._owner_changed.pop(owner, None)
        if changed is not None:
            changed.set()

    def _event(self, call_id, event_type, **data):
        event = self.store.append_event(call_id, event_type, **data)
        self._signal(call_id)
        return event

    def _set_status(self, call_id, status, **fields):
        record = self.store.get(call_id)
        if record['status'] in TERMINAL or (record['status'] == status and not fields):
            return record
        if STATUS_RANK[status] < STATUS_RANK[record['status']]:
            return record
        changes = dict(fields)
        now = self.store.now()
        if status == 'in_progress' and not record.get('answeredAt'):
            changes['answeredAt'] = now
        if status in TERMINAL:
            changes.setdefault('endedAt', now)
        record = self.store.update(call_id, status=status, **changes)
        public = {key: value for key, value in fields.items() if key in ('endReason', 'detail')}
        self._event(call_id, 'call.status', status=status, **public)
        if (record.get('brief') or {}).get('forRequest') and status in REPORTED_STATUSES:
            self._spawn(self._report_to_request(call_id, status))
        return record

    def _check_served(self, owner, brief):
        """A brief's forRequest must name an open request on one of the owner's own calls."""
        served = brief.for_request
        if not served:
            return
        try:
            record = self.get(served['callId'], owner=owner)
        except (CallError, CallNotFound):
            record = None  # another owner's call is not found either
        request = next((item for item in (record or {}).get('requests') or ()
                        if item['id'] == served['requestId']), None)
        if request is None:
            raise CallError(422, 'invalid_request', f'forRequest names request '
                            f'{served["requestId"]} on {served["callId"]}, which does not exist')
        if request['state'] not in OPEN_STATES:
            raise CallError(409, 'request_closed', f'forRequest names request '
                            f'{served["requestId"]}, which is already {request["state"]}')

    async def _end_serving(self, call_id, request_id):
        """A canceled request's calls (forRequest) end: in a live test the phone kept ringing
        about 20 seconds after "disconnect the call", while the agent had to notice and end it."""
        served = {'callId': call_id, 'requestId': request_id}
        for other in list(self._contexts):
            try:
                record = self.store.get(other)
            except CallNotFound:
                continue
            if (record['brief'] or {}).get('forRequest') != served or record['status'] in TERMINAL:
                continue
            self._event(other, 'call.request_canceled', callId=call_id, requestId=request_id)
            line = self.lines.get(record['channel'])
            try:
                # Not yet talking with a person (ringing, a voicemail or screening greeting): it
                # hangs up at once; with a person on the line, after a short goodbye.
                ended = await line.end(other)
            except Exception as error:  # the cancel itself already went through
                self._event(other, 'call.end_failed', error=type(error).__name__)
                continue
            context = self._contexts.get(other)
            if not ended and context is not None and record['status'] in ('queued', 'connecting'):
                await context.finish('canceled')

    async def _report_to_request(self, call_id, status):
        """Tell the request this call serves how it is going, so the people who asked hear it
        even when the agent is busy elsewhere. Quietly does nothing once the agent has closed
        the request, or the other call no longer takes updates."""
        record = self.store.get(call_id)
        served = record['brief']['forRequest']
        text, kind, ok = served_update(record, status)
        try:
            await self.reply(served['callId'], served['requestId'], owner=record.get('owner'),
                             type=kind, text=text, ok=ok, automatic=True)
        except (CallError, CallNotFound):
            pass

    # Public operations ---------------------------------------------------

    async def owner_for(self, request):
        """The owner a request acts for; a refusal (no owner, a bad one) becomes a CallError."""
        try:
            return await maybe_await(self.hooks.owner_for(request))
        except CallRefused as error:
            raise CallError(error.status, error.code, error.message, **error.details) from error

    def settings(self, owner):
        return owner_settings(self.hooks, owner)

    async def _brief(self, owner, payload):
        """Parse a brief after filling in what setup already knows (the owner's name, phone) and
        what the hooks fix for every call (brief_overrides). A call is for a person: an AI or app
        named in onBehalfOf becomes the owner's name, or the brief is refused. Returns the brief
        and what was corrected in it, for the call's events."""
        settings = self.settings(owner)
        corrected = []
        if isinstance(payload, dict):
            defaults = getattr(self.hooks, 'brief_defaults', None)
            filled = dict(await maybe_await(defaults(owner, payload)) or {}) if defaults else {}
            filled.update({key: value for key, value in payload.items() if value not in (None, '')})
            # Optional: hooks written before brief_overrides existed keep working.
            overrides = getattr(self.hooks, 'brief_overrides', None)
            fixed = dict(await maybe_await(overrides(owner, payload)) or {}) if overrides else {}
            filled.update({key: value for key, value in fixed.items() if value not in (None, '')})
            if 'onBehalfOf' in filled:
                was = filled['onBehalfOf']
                filled['onBehalfOf'] = person_on_behalf_of(was, settings.get('SMITLINE_OWNER_NAME'))
                if filled['onBehalfOf'] != was:
                    corrected.append({'field': 'onBehalfOf', 'was': was})
            payload = filled
        return CallBrief.from_dict(payload, environ=settings), corrected

    async def check(self, payload, *, request=None):
        """Everything create() would refuse, reported instead of raised (problems), and what may
        go wrong without stopping the call (warnings), such as a platform that often turns guest
        bots away."""
        owner = await self.owner_for(request)
        brief, _ = await self._brief(owner, payload)
        line = self.lines.get(brief.channel)
        under_way, repeat = self._under_way(owner, brief, payload)
        problems = []
        warnings = []
        warn = getattr(line, 'warnings', None)
        if warn is not None:
            try:
                warnings.extend(warn(self.hooks, owner, brief) or ())
            except Exception:
                pass  # a warning is advice: never a reason for the check to fail
        if line is None:
            problems.append(f'{brief.channel} calls are not available on this installation')
        elif repeat:
            warnings.append(would_repeat(under_way))
        elif under_way is not None:
            problems.append(in_the_way(under_way))
        else:
            # Only for a call that would be placed, as in create(): these would count the call
            # already under way against it.
            for step in (lambda: self.hooks.precheck(owner, brief),
                         lambda: line.ready(self.hooks, owner, brief)):
                try:
                    await maybe_await(step())
                except MissingCredentials as error:
                    problems.append(str(error))
                except CallRefused as error:
                    problems.append(error.message)
            if not problems and self._guard_mode() == 'on':
                purpose = await self._purpose(owner, brief)
                if purpose is not None and purpose.refused:
                    problems.append(call_guard.refusal(purpose.kind))
            # A line can also test what only shows when tried, such as the phone tunnel.
            preflight = getattr(line, 'preflight', None)
            if preflight is not None and not problems:
                problem = await preflight(self.hooks, owner, brief)
                if problem:
                    problems.append(problem)
        try:
            self._check_served(owner, brief)
        except CallError as error:
            problems.append(error.message)
        # How many earlier calls' notes the call would start with.
        try:
            carried = len(self._carried(owner, brief))
        except CallError as error:
            problems.append(error.message)
            carried = 0
        return {'ok': not problems, 'brief': brief.to_dict(), 'problems': problems,
                'warnings': warnings, 'carried': carried}

    def reconcile(self):
        """At startup, close calls a previous daemon left unfinished; nothing will finish them.
        Their usage is recorded as for any finished call.

        A meeting call is the exception: its meeting runs in its own container, which a daemon
        that stopped without ending it (a crash, a forced restart) leaves running, and the meeting
        supervisor adopts it at startup. Such calls wait for resume_meetings(), which follows the
        ones still running and closes the rest. Calls the other call server runs (servers.py) are
        its own."""
        self._reconciled = True
        closed = []
        for record in self.store.list(limit=1000):
            if record['status'] in TERMINAL or record['id'] in self._contexts \
                    or self.servers.holder(record['id']):
                continue
            if self._may_resume(record):
                if record['id'] not in self._resumable:
                    self._resumable.append(record['id'])
                continue
            self._close_unfinished(record['id'], 'The daemon stopped before the call finished.')
            closed.append(record['id'])
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return closed  # No event loop yet: shutdown records them.
        if closed:
            self._spawn(self._settle_unfinished(), name='settle-unfinished-calls')
        return closed

    def _may_resume(self, record):
        line = self.lines.get(record.get('channel'))
        return (record.get('channel') == 'meeting' and bool((record.get('line') or {}).get('meetingId'))
                and callable(getattr(line, 'resume', None)) and callable(getattr(line, 'running', None)))

    async def resume_meetings(self):
        """Follow again the meetings a previous daemon left running (call after reconcile() and
        after the meeting supervisor adopted its containers, as daemon_main does). Each such call
        is billed from the moment its meeting went live and still ends at its maxMinutes, as if
        the daemon had never stopped: without this, the meeting ran on with nobody billing or
        ending it. Calls whose meeting is gone are closed as reconcile() closes any other.
        Returns the ids of the calls followed again."""
        if not self._reconciled:
            # Whatever the startup order, the calls left open are always looked at: otherwise a
            # meeting call held back for this would stay open for good.
            self.reconcile()
        resumed, closed = [], []
        while self._resumable:
            call_id = self._resumable.pop(0)
            try:
                record = self.store.get(call_id)
            except CallNotFound:
                continue
            if record['status'] in TERMINAL or call_id in self._contexts:
                continue
            line = self.lines.get(record.get('channel'))
            meeting_id = (record.get('line') or {}).get('meetingId')
            context = None
            try:
                if await line.running(meeting_id, record.get('owner')):
                    brief = CallBrief.from_dict(record.get('brief') or {},
                                                environ=self.settings(record.get('owner')))
                    context = CallContext(self, call_id, brief, record.get('owner'))
                    context.destinations = destinations_of(brief)
                    if self._opened_its_room(call_id):
                        context.destinations |= destinations_of(dataclasses.replace(brief, to=NEW_ROOM))
            except Exception:
                context = None
            if context is None:
                self._close_unfinished(call_id, 'The daemon stopped before the call finished.')
                closed.append(call_id)
                continue
            live_for = self._seconds_since(record.get('answeredAt'))
            self._contexts[call_id] = context
            self._event(call_id, 'call.resumed')

            async def follow(ctx, line=line, meeting_id=meeting_id, live_for=live_for):
                await line.resume(ctx, meeting_id, live_for=live_for)
            task = self._spawn(self._run(follow, context), name='call-' + call_id)
            self._call_tasks[call_id] = task
            task.add_done_callback(lambda _done, call_id=call_id: self._call_tasks.pop(call_id, None))
            resumed.append(call_id)
        if closed:
            self._spawn(self._settle_unfinished(), name='settle-unfinished-calls')
        return resumed

    def _seconds_since(self, moment):
        """Seconds from an ISO time in a call record (answeredAt) to now; None if unknown."""
        if not moment:
            return None
        try:
            then = datetime.fromisoformat(str(moment).replace('Z', '+00:00'))
            now = datetime.fromisoformat(self.store.now().replace('Z', '+00:00'))
        except ValueError:
            return None
        return max(0.0, (now - then).total_seconds())

    async def create(self, payload, *, request=None):
        """Start a call, or say why not: each refusal is logged with its code, never the brief."""
        try:
            return await self._create(payload, request=request)
        except (CallError, ValueError) as error:
            # A brief with a field missing or wrong is refused too (the API answers 422 for it):
            # those are the refusals an agent fixes by itself on its next try.
            channel = payload.get('channel') if isinstance(payload, dict) else None
            channel = channel if isinstance(channel, str) else None
            if isinstance(error, CallError):
                code, status, reason = error.code, error.status, error.message
            else:
                code = 'brief_incomplete' if isinstance(error, BriefIncomplete) else 'invalid_brief'
                status, reason = 422, str(error)
            ops_log.event(log, logging.INFO, 'call refused', code=code, httpStatus=status,
                          channel=channel if channel in self.lines else None, reason=reason,
                          missing=list(getattr(error, 'missing', ())) or None,
                          callId=getattr(error, 'details', {}).get('callId'))
            raise

    async def _create(self, payload, *, request=None):
        owner = await self.owner_for(request)
        brief, corrected = await self._brief(owner, payload)
        line = self.lines.get(brief.channel)
        if line is None:
            raise CallError(503, 'channel_unavailable',
                            f'{brief.channel} calls are not available on this installation')
        # One unfinished call per owner to a number or in a meeting. The rule is here because every
        # start_call of an installation comes to this one daemon, also in a hosted service, which
        # may run several gateways and API servers but keeps its calls in one daemon (while a new
        # version takes over, two that see each other's calls: servers.py); and only the daemon
        # knows when a call has ended. It comes before the hooks' checks, so a repeat is never
        # counted, charged, or refused for the limit the call it repeats has used up.
        destinations = destinations_of(brief)
        clock = asyncio.get_running_loop().time
        patience = clock() + SETUP_WAIT_SECONDS
        while True:
            # Nothing is awaited between this look and the reservation below: of requests that come
            # at the same moment, or while the first is being set up, one goes on and the others
            # wait for its call, or for their turn when it got none.
            under_way, repeat = self._under_way(owner, brief, payload)
            if repeat:
                ops_log.event(log, logging.INFO, 'call already started', callId=under_way['id'],
                              owner=owner, channel=brief.channel, status=under_way['status'],
                              seconds=round(self._seconds_since(under_way['createdAt']) or 0))
                return dict(with_cost(under_way, self.environ), alreadyStarted=True,
                            notice=already_started(brief))
            if under_way is not None:
                raise CallError(409, CALL_IN_PROGRESS, in_the_way(under_way),
                                callId=under_way['id'], callStatus=under_way['status'])
            first = next((self._starting[owner, name] for name in destinations
                          if (owner, name) in self._starting), None)
            if first is None:
                break
            try:
                await asyncio.wait_for(first.wait(), patience - clock())
            except asyncio.TimeoutError:
                raise CallError(503, 'call_start_failed', still_being_set_up(brief)) from None
        done = asyncio.Event()
        self._starting.update({(owner, name): done for name in destinations})
        turn = None
        try:
            turn = await self.servers.start_turn(owner, max(0.0, patience - clock()))
            if turn is None:
                raise CallError(503, 'call_start_failed', still_being_set_up(brief))
            if self.retiring:
                raise CallError(503, 'server_unavailable', 'This call server is being replaced. Try again in a moment.')
            under_way, repeat = self._under_way_elsewhere(owner, brief, payload)
            if repeat:
                return dict(with_cost(under_way, self.environ), alreadyStarted=True,
                            notice=already_started(brief))
            if under_way is not None:
                raise CallError(409, CALL_IN_PROGRESS, in_the_way(under_way),
                                callId=under_way['id'], callStatus=under_way['status'])
            return await self._start(owner, brief, line, corrected, destinations)
        finally:
            if turn is not None:
                turn()
            for name in destinations:
                del self._starting[owner, name]
            done.set()

    def _under_way(self, owner, brief, payload):
        """(record, repeat): the owner's unfinished call to the number or meeting `brief` names, and
        whether the same request started it; (None, False) when there is none. A call counts while
        its record is open and its task runs it: the task ends with the call whatever goes wrong, a
        restart has neither, and so no number stays blocked by a call nobody will finish. Incoming
        calls, and calls of other owners, are never looked at."""
        destinations = destinations_of(brief)
        return self._matching(brief, payload, [
            call_id for call_id, context in list(self._contexts.items())
            if context.owner == owner and call_id in self._call_tasks
            and context.destinations & destinations])

    def _under_way_elsewhere(self, owner, brief, payload):
        """_under_way for the calls the other call server runs (servers.py)."""
        destinations = destinations_of(brief)
        found = []
        for call_id in self.servers.elsewhere(owner):
            try:
                record = self.store.get(call_id)
                named = destinations_of(CallBrief.from_dict(record['brief'], environ=self.settings(owner)))
            except (CallNotFound, KeyError, ValueError):
                continue
            if record.get('direction') == 'inbound':
                continue
            if self._opened_its_room(call_id):
                named |= destinations_of(dataclasses.replace(
                    CallBrief.from_dict(record['brief'], environ=self.settings(owner)), to=NEW_ROOM))
            if named & destinations:
                found.append(call_id)
        return self._matching(brief, payload, found)

    def _matching(self, brief, payload, call_ids):
        minutes_given = isinstance(payload, dict) and payload.get('maxMinutes') not in (None, '')
        other = None
        for call_id in call_ids:
            try:
                record = self.store.get(call_id)
            except CallNotFound:
                continue
            if record['status'] in TERMINAL:
                continue
            same = same_request(record['brief'], brief, minutes_given=minutes_given)
            if brief.to == NEW_ROOM:
                # Two rooms at once are fine; the same request again soon after means the same room.
                age = self._seconds_since(record['createdAt']) or 0
                if same and age <= NEW_ROOM_REPEAT_SECONDS:
                    return record, True
            elif same:
                return record, True
            elif record['status'] != 'summarizing':
                # Once the conversation is over and only its result is being written, the number
                # is free for another call.
                other = record
        return other, False

    async def _start(self, owner, brief, line, corrected, destinations):
        """Check a new outbound call and place it (create() made sure it is not under way)."""
        try:
            await maybe_await(self.hooks.precheck(owner, brief))
            line.ready(self.hooks, owner, brief)
        except CallRefused as error:
            raise CallError(error.status, error.code, error.message, **error.details) from error
        except MissingCredentials as error:
            raise CallError(503, 'not_configured', str(error),
                            provider=error.provider, missing=list(error.missing)) from error
        self._check_served(owner, brief)
        mode = self._guard_mode()
        if mode == 'on':
            # Last of the checks, as the only one that asks a model; before anything is recorded.
            purpose = await self._purpose(owner, brief)
            if purpose is not None:
                self._log_purpose(purpose, mode)
                if purpose.refused:
                    raise CallError(403, 'purpose_not_allowed', call_guard.refusal(purpose.kind),
                                    kind=purpose.kind)
        room = None
        if brief.channel == 'meeting' and brief.to == NEW_ROOM:
            brief = await self._open_room(owner, brief)
            room = brief.to
        # Outbound calls only: an incoming caller ID can be faked, so no earlier call is read to it.
        carried = self._carried(owner, brief)
        if carried:
            brief = dataclasses.replace(brief, carried=tuple(note_line(item) for item in carried))
        if room:
            destinations |= destinations_of(brief)  # its link, for whoever is asked to join it
        record = await self._launch(brief, owner, line.start, direction='outbound', carried=carried,
                                    corrected=corrected, destinations=destinations)
        if room:
            # The link the agent gives people: the call's brief carries it as `to` too.
            self._event(record['id'], 'call.room_created', meetingUrl=room)
        if mode == 'watch':
            self._spawn(self._watch_purpose(record['id'], owner, brief), name='purpose-' + record['id'])
        return record

    def _guard_mode(self):
        """The installation's own setting, never an owner's: nobody turns it off for their own calls."""
        return call_guard.guard_mode(self.environ) if self.purpose_judge_factory else 'off'

    async def _purpose(self, owner, brief, note=None):
        """What the call is for (call_guard.py), with an agent's `note` followed when one is given;
        None when it is not judged: a meeting, a rehearsal, a call to the owner's own phone."""
        if not call_guard.guarded(brief, self._own_phone(owner)):
            return None
        try:
            key = (await maybe_await(self.hooks.credentials(owner, 'openai')))['apiKey']
        except Exception:
            return call_guard.Purpose()  # the line says what is missing
        judge = self.purpose_judge_factory(key)
        return await judge.ask(call_guard.request_text(brief, note),
                               seconds=call_guard.NOTE_SECONDS if note else call_guard.START_SECONDS)

    def _own_phone(self, owner):
        return str(self.settings(owner).get('SMITLINE_OWNER_PHONE') or '').strip() or None

    async def _watch_purpose(self, call_id, owner, brief, note=None):
        purpose = await self._purpose(owner, brief, note)
        if purpose is not None:
            self._log_purpose(purpose, 'watch', call_id=call_id, note=note)

    def _log_purpose(self, purpose, mode, *, call_id=None, note=None):
        """One line for each request judged, never with what the call is about: an operator reads the
        call itself (callId) to see whether the answer was right."""
        about = 'note' if note else 'call'
        if purpose.kind is None:
            ops_log.event(log, logging.WARNING, 'purpose check did not answer', about=about, callId=call_id)
            return
        ops_log.event(log, logging.INFO, 'purpose checked', about=about, callId=call_id, kind=purpose.kind,
                      confidence=round(purpose.confidence, 2), mode=mode, refused=purpose.refused)

    async def _open_room(self, owner, brief):
        """A meeting Smitline starts itself (to: "new"): a Daily room of its own, open for the
        meeting and the wait for its first person. The brief then carries the room's link."""
        import daily_rooms
        try:
            key = (await maybe_await(self.hooks.credentials(owner, 'daily')))['apiKey']
        except MissingCredentials as error:
            raise CallError(503, 'not_configured', str(error), provider=error.provider,
                            missing=list(error.missing)) from error
        minutes = min(daily_rooms.MAX_MINUTES, brief.max_minutes + ROOM_EXTRA_MINUTES)
        try:
            url, _name = await asyncio.to_thread(daily_rooms.create_room, key, minutes)
        except Exception as error:
            raise CallError(502, 'room_unavailable',
                            f'Daily could not open a room just now: {str(error)[:200]}') from error
        return dataclasses.replace(brief, to=url)

    async def create_inbound(self, brief, owner, start):
        """Record a call someone else placed to us; `start(ctx)` runs it on the line."""
        return await self._launch(brief, owner, start, direction='inbound')

    async def _launch(self, brief, owner, start, *, direction, carried=(), corrected=(),
                      destinations=frozenset()):
        now = self.store.now()
        record = {
            'version': 1,
            'id': new_call_id(),
            'owner': owner,
            'channel': brief.channel,
            'direction': direction,
            'status': 'queued',
            'brief': brief.to_dict(),
            'createdAt': now,
            'updatedAt': now,
            'line': {},
            'result': None,
            'usage': {},
        }
        if carried:
            # Exactly what this call knew of earlier calls, for the console and the result.
            record['carried'] = list(carried)
        # Before its record is there to see: the other call server never takes it for one left behind.
        self.servers.hold(record['id'], owner)
        self.store.create(record)
        self._event(record['id'], 'call.created', channel=brief.channel, direction=direction)
        for correction in corrected:
            # Such as {field: 'onBehalfOf', was: 'ChatGPT'}: the brief keeps what the call used.
            self._event(record['id'], 'call.brief_corrected', **correction)
        await self._call_started(owner, record)
        context = CallContext(self, record['id'], brief, owner)
        context.destinations = destinations
        self._contexts[record['id']] = context
        task = self._spawn(self._run(start, context), name='call-' + record['id'])
        self._call_tasks[record['id']] = task
        task.add_done_callback(lambda _done, call_id=record['id']: self._call_tasks.pop(call_id, None))
        return record

    async def _call_started(self, owner, record):
        """Tell the hooks a call is about to start (a hosted service places a balance hold).

        A refusal, or any failure, ends the call before its line starts, so no record is left
        waiting for a line that never ran.
        """
        started = getattr(self.hooks, 'call_started', None)
        if started is None:
            return
        try:
            await maybe_await(started(owner, record))
        except CallRefused as error:
            self._refuse(record['id'], error.code, error.message)
            raise CallError(error.status, error.code, error.message, **error.details) from error
        except Exception as error:
            self._event(record['id'], 'call.started_hook_failed', error=type(error).__name__)
            self._refuse(record['id'], 'call_start_failed', 'The call could not be started.')
            raise CallError(503, 'call_start_failed', 'The call could not be started.') from error

    def _refuse(self, call_id, code, message):
        self.store.update(call_id, error=message)
        self._set_status(call_id, 'failed', endReason='refused', detail=code)
        self.servers.release(call_id)

    def busy(self):
        """How many calls and meetings this server runs or is about to."""
        return len(self._contexts) + len(self._starting)

    def retire(self):
        """Take no more calls, if none is running: True once this server can be stopped. A start that
        comes later is refused, for the app to send again to the server that took over."""
        if not self.busy():
            self.retiring = True
        return self.retiring

    def _spawn(self, coroutine, name=None):
        task = asyncio.create_task(coroutine, name=name)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _run(self, start, context):
        try:
            await start(context)
        except asyncio.CancelledError:
            # Only shutdown cancels a call task; ending a call goes through the line.
            if not context.ended:
                context.ended = True
                self._close_unfinished(context.call_id, 'The daemon stopped before the call finished.')
                self._contexts.pop(context.call_id, None)
            raise
        except Exception as error:
            # Nothing in the line expected it: its traceback is the only way to find out why.
            ops_log.event(log, logging.ERROR, 'call stopped by an unexpected error', exc_info=True,
                          callId=context.call_id, owner=context.owner)
            await context.finish('error', error=f'{type(error).__name__}: {str(error)[:200]}')

    def active_count(self, *, direction=None, owner=None):
        """Calls in progress, of one direction and one owner when given."""
        count = 0
        for call_id in list(self._contexts) + self.servers.elsewhere(owner):
            try:
                record = self.store.get(call_id)
            except CallNotFound:
                continue
            if direction is not None and record.get('direction') != direction:
                continue
            if owner is not None and record.get('owner') != owner:
                continue
            count += 1
        return count

    def attach_recording(self, call_id, *, sid, url, seconds=None):
        """Twilio finished a recording. Fetching it needs the Twilio account credentials."""
        recording = {'sid': sid, 'url': str(url) + '.mp3'}
        try:
            recording['seconds'] = int(seconds)
        except (TypeError, ValueError):
            pass
        self.store.update(call_id, recording=recording)
        self._event(call_id, 'call.recording', **recording)

    async def recording(self, call_id, *, owner, fmt='wav'):
        """A recorded call's audio, as (bytes, content type): Smitline's own recording (WAV,
        each side on its own channel), or, for calls recorded before 0.3.3, the provider's."""
        if fmt not in ('wav', 'mp3'):
            raise CallError(422, 'invalid_request', 'format must be wav or mp3')
        record = self.get(call_id, owner=owner)
        if (record.get('recording') or {}).get('source') == 'smitline':
            if fmt != 'wav':
                raise CallError(422, 'invalid_request', 'Smitline keeps recordings as WAV, each '
                                'side on its own channel: ask for format=wav.')
            try:
                return self.store.recording_path(call_id).read_bytes(), 'audio/wav'
            except FileNotFoundError:
                raise CallError(404, 'no_recording', "This call's recording has been "
                                'deleted.') from None
        fetch = getattr(self.lines.get(record['channel']), 'recording_audio', None)
        if not record.get('recording') or fetch is None:
            if record['status'] not in TERMINAL:
                raise CallError(409, 'not_ready', 'The recording is ready once the call ends.')
            raise CallError(404, 'no_recording', 'This call has no recording. To record a call, '
                            'start it with record: true.')
        from twilio_client import TwilioError
        try:
            body, content_type = await fetch(
                lambda provider: self.hooks.credentials(record['owner'], provider), record, fmt)
        except LineNotReady as error:
            raise CallError(409, 'not_ready', str(error)) from error
        except MissingCredentials as error:
            raise CallError(503, 'not_configured', str(error)) from error
        except TwilioError as error:
            raise CallError(502, 'provider_error', 'The phone provider did not return the '
                            f'recording ({error.status}).') from error
        default = 'audio/wav' if fmt == 'wav' else 'audio/mpeg'
        return body, (content_type.split(';')[0].strip() or default)

    def profile(self, owner):
        """The owner's profile, with `voices`: what phone calls and meetings speak with when the
        brief names no voice (meeting_line.voice_defaults)."""
        return dict(self._saved_profile(owner), voices=self._voice_defaults(owner))

    def _saved_profile(self, owner):
        getter = getattr(self.hooks, 'profile', None)
        if getter is None:
            raise CallError(501, 'unsupported', 'these call hooks keep no profile')
        return getter(owner) or {}

    def _voice_defaults(self, owner):
        from meeting_line import voice_defaults
        return voice_defaults(self.settings(owner))

    async def update_profile(self, owner, update):
        """Merge an update into the profile (briefing.merge_profile). Its `voices`, {phone,
        meeting} or either one, sets the owner's default voices (a voice name, or '' for the
        default) through hooks.save_voices. Nothing is saved when any part is invalid."""
        from briefing import merge_profile
        saver = getattr(self.hooks, 'save_profile', None)
        if saver is None:
            raise CallError(501, 'unsupported', 'these call hooks keep no profile')
        if not isinstance(update, dict):
            raise CallError(422, 'invalid_request', 'the update must be an object')
        update = dict(update)
        voices = update.pop('voices', None)
        try:
            voices = self._checked_voices(owner, voices)
            # An update of the voices alone leaves the saved profile as it is.
            if update or not voices:
                merge_profile(self._saved_profile(owner), update)  # refused before any part is saved
        except ValueError as error:
            raise CallError(422, 'invalid_request', str(error)) from error
        if voices:
            await self._save_voices(owner, voices)
        if update or not voices:
            path = getattr(self.hooks, 'profile_path_for', lambda _owner: None)(owner)
            with file_lock(path) if path else contextlib.nullcontext():
                profile = saver(owner, merge_profile(self._saved_profile(owner), update))
        else:
            profile = self._saved_profile(owner)
        return dict(profile, voices=self._voice_defaults(owner))

    def _checked_voices(self, owner, voices):
        """An update's voices, each one of the owner's voices or '': {kind: name}."""
        from call_brief import check_voice
        if voices is None:
            return {}
        if not isinstance(voices, dict):
            raise ValueError('voices must be an object with phone, meeting or both')
        unknown = set(voices) - {'phone', 'meeting'}
        if unknown:
            raise ValueError('unknown voices fields: ' + ', '.join(sorted(map(str, unknown))))
        settings = self.settings(owner)
        return {kind: '' if value == '' else check_voice(value, settings, f'voices.{kind}')
                for kind, value in voices.items() if value is not None}

    async def _save_voices(self, owner, voices):
        saver = getattr(self.hooks, 'save_voices', None)
        if saver is None:
            raise CallError(501, 'unsupported', 'these call hooks keep no default voices')
        try:
            await maybe_await(saver(owner, voices))
        except CallRefused as error:
            raise CallError(error.status, error.code, error.message, **error.details) from error
        except ValueError as error:
            raise CallError(422, 'invalid_request', str(error)) from error

    async def how_to(self, owner, topic=None, client=None):
        """What an agent can tell the user about Smitline (how_to.guide): {topic, text, links}.
        topic is one of how_to.TOPICS (overview when None); client, the app asking (a name such as
        chatgpt, how_to.CLIENT, or None), is passed to the hooks only. The optional hook
        how_to(owner, topic, guide, client=...) gets this installation's guide and returns what to
        say instead (its text, its links, or both), or None to keep it."""
        from how_to import CLIENT, DEFAULT_TOPIC, TOPICS, checked_change, guide
        topic = DEFAULT_TOPIC if topic is None else topic
        if topic not in TOPICS:
            raise CallError(422, 'invalid_request', 'topic must be one of: ' + ', '.join(TOPICS))
        if client is not None and not CLIENT.fullmatch(client):
            raise CallError(422, 'invalid_request', 'client must be an app name: lowercase letters, '
                            'digits and dashes, such as chatgpt')
        found = guide(topic, self.settings(owner))
        hook = getattr(self.hooks, 'how_to', None)
        if hook is None:
            return found
        try:
            offered = dict(found, links=[dict(link) for link in found['links']])
            changed = await maybe_await(hook(owner, topic, offered, client=client))
        except CallRefused as error:
            raise CallError(error.status, error.code, error.message, **error.details) from error
        try:
            return checked_change(found, changed)
        except ValueError as error:
            raise CallError(502, 'invalid_hook_answer', 'The how-to text could not be read. Try '
                            'again in a minute.') from error

    def do_not_call(self, owner, *, removed=False):
        getter = getattr(self.hooks, 'do_not_call', None)
        if getter is None:
            raise CallError(501, 'unsupported', 'these call hooks keep no do-not-call list')
        return getter(owner, removed=True) if removed else getter(owner)

    def update_do_not_call(self, owner, update):
        from call_policy import DoNotCallLocked
        updater = getattr(self.hooks, 'update_do_not_call', None)
        if updater is None:
            raise CallError(501, 'unsupported', 'these call hooks keep no do-not-call list')
        try:
            return updater(owner, update)
        except DoNotCallLocked as error:
            raise CallError(403, 'do_not_call_locked', str(error), numbers=error.numbers) from error
        except ValueError as error:
            raise CallError(422, 'invalid_request', str(error)) from error

    # Contacts, tasks, and notes for later calls ------------------------------

    def _owner_contact_book(self, owner):
        """hooks.contact_book(owner); hooks written before owners keep one book attribute,
        which is the local owner's: another owner has none."""
        book = getattr(self.hooks, 'contact_book', None)
        if callable(book):
            return book(owner)
        return book if owner == LOCAL_OWNER else None

    def _contact_book(self, owner):
        book = self._owner_contact_book(owner)
        if book is None:
            raise CallError(501, 'unsupported', 'these call hooks keep no contacts')
        return book

    def _saved_contacts(self, owner):
        """{number: what the user saved}; empty when the hooks keep no contacts."""
        from contacts import ContactsUnreadable
        book = self._owner_contact_book(owner)
        if book is None:
            return {}
        try:
            return {entry['number']: entry for entry in book.entries() if entry.get('number')}
        except ContactsUnreadable as error:
            raise CallError(503, 'contacts_unreadable', str(error)) from error

    def _profile_or_empty(self, owner):
        getter = getattr(self.hooks, 'profile', None)
        try:
            return (getter(owner) or {}) if getter else {}
        except Exception:
            return {}

    def _contact_name(self, number, saved, profile, records=()):
        """The saved name, else a profile person with this number, else the latest brief's name."""
        from briefing import contact_for
        name = (saved.get(number) or {}).get('name') or (contact_for(profile, number) or {}).get('name')
        if name:
            return name
        for record in records:
            briefed = ((record.get('brief') or {}).get('contact') or {}).get('name')
            if briefed:
                return briefed
        return ''

    def _phone_records(self, owner):
        return [record for record in self.store.list(owner=owner, limit=None)
                if record.get('channel') == 'phone' and (record.get('brief') or {}).get('to')]

    def _notes(self, records, saved, profile, by_number):
        """Notes of finished calls, newest first, within MAX_CARRIED and MAX_CARRIED_CHARS."""
        notes, total = [], 0
        for record in records:
            if record['status'] not in TERMINAL:
                continue
            note = carry_note(record)
            if note is None:
                continue
            if len(notes) >= MAX_CARRIED or total + len(note['text']) > MAX_CARRIED_CHARS:
                break
            brief = record.get('brief') or {}
            if record.get('channel') == 'phone':
                number = brief.get('to')
                label = self._contact_name(number, saved, profile, by_number.get(number, ())) or number
            else:
                label = 'Meeting'
            notes.append({'callId': record['id'], 'contact': label,
                          'at': record.get('endedAt') or record.get('createdAt'),
                          'text': note['text'], 'by': note['by']})
            total += len(note['text'])
        return notes

    def _carried(self, owner, brief):
        """The notes of earlier calls an outbound call starts with; [] when it asks for none.

        By task and by call only when the brief asks (carryFrom); by contact when it asks, or
        when the user switched on the contact's autoContext and the brief does not say false.
        """
        wanted = brief.carry_from or {}
        saved = self._saved_contacts(owner) if brief.channel == 'phone' else {}
        automatic = bool((saved.get(brief.to) or {}).get('autoContext'))
        by_contact = brief.channel == 'phone' and wanted.get('contact', automatic)
        by_task = bool(wanted.get('task') and brief.task)
        named = wanted.get('calls') or []
        if not (by_contact or by_task or named):
            return []
        records = self.store.list(owner=owner, limit=None)
        known = {record['id'] for record in records}
        missing = [call_id for call_id in named if call_id not in known]
        if missing:
            raise CallError(422, 'invalid_request', 'carryFrom.calls names calls that do not exist: '
                            + ', '.join(missing))
        task_id = (brief.task or {}).get('id')

        def wanted_record(record):
            earlier = record.get('brief') or {}
            return (record['id'] in named
                    or (by_task and (earlier.get('task') or {}).get('id') == task_id)
                    or (by_contact and record.get('channel') == 'phone' and earlier.get('to') == brief.to))
        chosen = [record for record in records if wanted_record(record)]
        by_number = {}
        for record in records:
            if record.get('channel') == 'phone':
                by_number.setdefault((record.get('brief') or {}).get('to'), []).append(record)
        return self._notes(chosen, saved, self._profile_or_empty(owner), by_number)

    def save_note(self, call_id, text, *, owner):
        """Save a note on a finished call for later calls to start with."""
        record = self.get(call_id, owner=owner)
        if record['status'] not in TERMINAL:
            raise CallError(409, 'conflict', 'a note can be saved once the call has ended')
        if not isinstance(text, str) or not text.strip():
            raise CallError(422, 'invalid_request', 'text is required')
        text = ' '.join(text.split())
        if len(text) > MAX_NOTE:
            raise CallError(422, 'invalid_request', f'text must be at most {MAX_NOTE} characters')
        return with_cost(self.store.update(call_id, carryNote={'text': text, 'by': 'agent',
                                                               'at': self.store.now()}),
                         self.environ)

    def _contact_entry(self, number, records, saved, profile):
        entry = saved.get(number) or {}
        latest = records[0] if records else {}
        return {
            'number': number,
            'name': self._contact_name(number, saved, profile, records),
            # Whether the user saved anything for this number (a name, notes, or the setting).
            'saved': bool(entry),
            'notes': entry.get('notes', ''),
            'autoContext': bool(entry.get('autoContext')),
            'calls': len(records),
            'lastCallAt': latest.get('createdAt'),
            'lastObjective': (latest.get('brief') or {}).get('objective'),
        }

    def contacts(self, owner):
        """Every number called or calling, with what the user saved about it, latest call first."""
        saved = self._saved_contacts(owner)
        profile = self._profile_or_empty(owner)
        by_number = {}
        for record in self._phone_records(owner):
            by_number.setdefault(record['brief']['to'], []).append(record)
        numbers = list(by_number) + [number for number in saved if number not in by_number]
        entries = [self._contact_entry(number, by_number.get(number, []), saved, profile) for number in numbers]
        entries.sort(key=lambda item: item['lastCallAt'] or '', reverse=True)
        return {'contacts': entries}

    def contact(self, owner, number):
        """One contact, its calls, and the notes a new call to it would start with."""
        from call_brief import normalize_phone
        try:
            number = normalize_phone(number, 'number')
        except ValueError as error:
            raise CallError(422, 'invalid_request', str(error)) from error
        saved = self._saved_contacts(owner)
        profile = self._profile_or_empty(owner)
        records = [record for record in self._phone_records(owner) if record['brief']['to'] == number]
        if not records and number not in saved:
            raise CallError(404, 'not_found', 'no calls to or from this number, and nothing saved for it')
        entry = self._contact_entry(number, records, saved, profile)
        entry['history'] = [{
            'id': record['id'], 'direction': record.get('direction'), 'status': record['status'],
            'createdAt': record.get('createdAt'), 'objective': (record.get('brief') or {}).get('objective'),
            'task': (record.get('brief') or {}).get('task'),
            'outcome': (record.get('result') or {}).get('outcome'),
            'summary': (record.get('result') or {}).get('summary'),
        } for record in records]
        entry['nextCall'] = self._notes(records, saved, profile, {number: records})
        return entry

    def update_contact(self, owner, number, changes):
        from contacts import ContactsUnreadable
        try:
            self._contact_book(owner).update(number, changes)
        except ContactsUnreadable as error:
            raise CallError(503, 'contacts_unreadable', str(error)) from error
        except ValueError as error:
            raise CallError(422, 'invalid_request', str(error)) from error
        return self.contact(owner, number)

    def forget_contact(self, owner, number):
        """Drop the saved name, notes, and setting. Call records, and their notes, stay."""
        from contacts import ContactsUnreadable
        try:
            forgotten = self._contact_book(owner).forget(number)
        except ContactsUnreadable as error:
            raise CallError(503, 'contacts_unreadable', str(error)) from error
        except ValueError as error:
            raise CallError(422, 'invalid_request', str(error)) from error
        return {'forgotten': forgotten}

    def _honor_do_not_call(self, record, result):
        """The call's result says the person asked not to be called again: the backup for the
        voice's own tool (record_do_not_call), which may have been missed."""
        if result.get('doNotCall'):
            self.record_do_not_call(record['id'], source='result')

    def do_not_call_refusal(self, owner, number):
        """The hooks' refusal of `number` for this owner's do-not-call list, or None (also for
        hooks that keep no list)."""
        check = getattr(self.hooks, 'check_do_not_call', None)
        if check is None:
            return None
        try:
            check(owner, number)
        except CallRefused as refusal:
            return refusal
        return None

    def record_do_not_call(self, call_id, *, source='voice'):
        """The person on this call asked not to be called again: their number goes on the owner's
        list, locked, with this call. Only outbound phone calls, never rehearsals or meetings (the
        number dialed is theirs only then). The call service alone calls this, from what was said
        on the call; nothing an API client sends can. True when the number is on the list now."""
        record = self.store.get(call_id)
        brief = record.get('brief') or {}
        if record['channel'] != 'phone' or record.get('direction') != 'outbound' or \
                brief.get('rehearsal'):
            return False
        lock = getattr(self.hooks, 'lock_do_not_call', None)
        updater = getattr(self.hooks, 'update_do_not_call', None)
        if lock is None and updater is None:
            return False
        if lock is None:
            # Hooks written before locks: the number goes on as an ordinary entry.
            def lock(owner, number, call_id):
                updater(owner, {'add': [{'number': number, 'callId': call_id,
                                         'reason': 'Asked on a call not to be called again.'}]})
        try:
            lock(record['owner'], brief['to'], call_id)
        except Exception as error:
            self._event(call_id, 'call.do_not_call_failed', error=type(error).__name__,
                        source=source)
            return False
        self._event(call_id, 'call.do_not_call', number=brief['to'], source=source)
        return True

    def get(self, call_id, *, owner):
        """One of the owner's calls; another owner's call is not found."""
        record = self.store.get(call_id)
        if record.get('owner') != owner:
            raise CallNotFound(call_id)
        return with_cost(record, self.environ)

    def list(self, *, owner, limit=20):
        """The owner's calls, newest first; limit=None lists every call."""
        if owner is None:
            raise ValueError('owner is required')
        return [with_cost(record, self.environ)
                for record in self.store.list(owner=owner, limit=limit)]

    @staticmethod
    def spend(records, *, tz_offset_minutes=0):
        return spend(records, tz_offset_minutes=tz_offset_minutes)

    # Phone prices ----------------------------------------------------------

    def _needs_price(self, record):
        line = self.lines.get(record.get('channel'))
        return (record.get('status') in TERMINAL
                and getattr(line, 'provider_price', None) is not None
                and bool((record.get('line') or {}).get('providerCallSid'))
                and 'phonePrice' not in (record.get('usage') or {}))

    async def _settle_price(self, call_id):
        for delay in self.price_check_delays:
            await asyncio.sleep(delay)
            if await self._check_price(call_id):
                return

    async def _check_price(self, call_id):
        """Record the provider's price for a call; True once it is recorded or never will be."""
        record = self.store.get(call_id)
        if not self._needs_price(record):
            return True
        owner = record.get('owner')
        try:
            price = await self.lines[record['channel']].provider_price(
                lambda provider: self.hooks.credentials(owner, provider), record)
        except Exception:
            return False
        if price is None:
            return False
        usage = dict(record.get('usage') or {}, phonePrice=price)
        self.store.update(call_id, usage=usage,
                          cost=call_cost(dict(record, usage=usage), self.environ))
        self._signal(call_id)
        return True

    def backfill_prices(self, records):
        """Look up, once per run, the provider's price for finished calls that lack it."""
        due = [record['id'] for record in records
               if record['id'] not in self._price_checked and self._needs_price(record)]
        due = due[:PRICE_BACKFILL_LIMIT]
        if not due:
            return
        self._price_checked.update(due)

        async def run():
            for call_id in due:
                try:
                    await self._check_price(call_id)
                except CallNotFound:
                    pass
        self._spawn(run())

    def events(self, call_id, *, after=None):
        return self.store.events(call_id, after=after)

    async def wait(self, call_id, *, owner, timeout=60, since=None, only=None, others=False):
        """The call once it is terminal or the timeout passes. With `since` (an event cursor,
        '' for the start), it also comes back once something new was said, with `live`: the
        transcript lines and requests after the cursor, and the cursor to pass next time. A
        request or a status change (WAKING_STATUSES) comes back at once; what was said comes
        LIVE_SETTLE_SECONDS after its first new line, with whatever else was said meanwhile.
        From the start (since ''), what was already there when the wait began is gathered like
        talk, and only what happens during the wait comes back at once: an agent that keeps
        passing '' (or, through MCP, leaves since out) is answered every LIVE_SETTLE_SECONDS
        rather than at once each time. only='requests' comes back for requests alone and leaves
        out the transcript, for long meetings. While an agent waits live, it follows the call.

        others=True (live only) also watches the owner's other calls in progress: a new request
        on any of them comes back at once, and `live.otherRequests` lists every request on them
        the agent has not answered yet, so an agent busy with one call misses none from another.
        While such a wait runs, the agent follows those calls too."""
        timeout = max(0.0, min(float(timeout), MAX_WAIT_SECONDS))
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        settle_until = None
        live = since is not None
        others = bool(others) and live
        self.get(call_id, owner=owner)
        if live:
            self._waiting[call_id] = self._waiting.get(call_id, 0) + 1
        if others:
            self._watching[owner] = self._watching.get(owner, 0) + 1
            asked = self._owner_requests.get(owner, 0)

        def at_once(event):
            if event['type'] in REQUEST_EVENTS:
                return True
            if only != 'requests' and event['type'] in WAKING_EVENTS:
                return True
            return (only != 'requests' and event['type'] == 'call.status'
                    and (event.get('data') or {}).get('status') in WAKING_STATUSES)

        def talk(event):
            return only != 'requests' and event['type'] in TALK_EVENTS

        # From the start: the last event there before this wait (later ones happen during it).
        before = None
        seen_there = None
        if live and since == '':
            existing = self.events(call_id)
            before = int(existing[-1]['id']) if existing else 0
        try:
            while True:
                record = self.get(call_id, owner=owner)
                remaining = deadline - loop.time()
                if live and record['status'] not in TERMINAL:
                    events = self.events(call_id, after=since or None)
                    old = [] if before is None else [e for e in events if int(e['id']) <= before]
                    new = events[len(old):]
                    if any(at_once(event) for event in new):
                        remaining = 0
                    elif settle_until is None and (any(talk(event) for event in new) or any(
                            at_once(event) or talk(event) for event in old)):
                        settle_until = min(deadline, loop.time() + LIVE_SETTLE_SECONDS)
                if others and self._owner_requests.get(owner, 0) != asked:
                    remaining = 0  # a request on another of the owner's calls
                # A call of theirs on the other call server wakes nobody here: look now and then.
                apart = bool(others and self.servers.elsewhere(owner))
                if apart and record['status'] not in TERMINAL:
                    there = {(item['callId'], item['id'])
                             for item in self._unanswered_elsewhere(call_id, owner)}
                    if seen_there is None:
                        seen_there = there
                    elif there - seen_there:
                        remaining = 0
                if settle_until is not None:
                    remaining = min(remaining, settle_until - loop.time())
                if record['status'] in TERMINAL or remaining <= 0:
                    if not live:
                        return record
                    found = self._live(call_id, since, only)
                    if others:
                        found['otherRequests'] = self._unanswered_elsewhere(call_id, owner)
                    return dict(record, live=found)
                changed = self._changed.setdefault(call_id, asyncio.Event())
                if not others:
                    try:
                        await asyncio.wait_for(changed.wait(), remaining)
                    except asyncio.TimeoutError:
                        pass
                    continue
                watched = self._owner_changed.setdefault(owner, asyncio.Event())
                tasks = [asyncio.ensure_future(changed.wait()), asyncio.ensure_future(watched.wait())]
                try:
                    await asyncio.wait(tasks, timeout=min(remaining, LOOK_ELSEWHERE_SECONDS) if apart else remaining,
                                       return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for task in tasks:
                        task.cancel()
        finally:
            if live:
                self._waiting[call_id] -= 1
                if not self._waiting[call_id]:
                    del self._waiting[call_id]
                if call_id in self._contexts:
                    self._followed[call_id] = self._clock()
            if others:
                self._watching[owner] -= 1
                if not self._watching[owner]:
                    del self._watching[owner]
                self._watched[owner] = self._clock()

    def _unanswered_elsewhere(self, call_id, owner):
        """Requests on the owner's other calls in progress that the agent has not answered at
        all yet (not even with a status), oldest first."""
        found = []
        for other in list(self._contexts) + self.servers.elsewhere(owner):
            if other == call_id:
                continue
            try:
                record = self.store.get(other)
            except CallNotFound:
                continue
            if record.get('owner') != owner or record['status'] in TERMINAL:
                continue
            for request in record.get('requests') or ():
                if request['state'] not in OPEN_STATES or any(
                        entry.get('from') == 'agent' for entry in request.get('thread') or ()):
                    continue
                item = {'callId': other, 'channel': record.get('channel'), 'id': request['id'],
                        'kind': request.get('kind'), 'text': request.get('text'),
                        'openedAt': request.get('openedAt')}
                if request.get('askedBy'):
                    item['askedBy'] = request['askedBy']
                found.append(item)
        return sorted(found, key=lambda item: item.get('openedAt') or '')

    def _live(self, call_id, since, only=None):
        """What was said and asked after the cursor `since`, and the cursor for next time."""
        events = self.events(call_id, after=since or None)
        cursor = events[-1]['id'] if events else (since or '0')
        live = {'cursor': cursor}
        if only != 'requests':
            live['transcript'] = [{'speaker': event['data'].get('speaker'),
                                   'text': event['data'].get('text'), 'at': event.get('at')}
                                  for event in events if event['type'] == 'call.transcript']
        live['requests'] = [dict(event['data'], at=event.get('at'))
                            for event in events if event['type'] in REQUEST_EVENTS]
        return live

    async def wait_for_change(self, call_id, timeout):
        changed = self._changed.setdefault(call_id, asyncio.Event())
        try:
            await asyncio.wait_for(changed.wait(), timeout)
        except asyncio.TimeoutError:
            pass

    def listen(self, call_id, *, owner):
        """What to stream to the owner listening in: an object whose chunks() yields the
        format, then each side's audio until the call ends. Off unless the owner's
        SMITLINE_LISTEN=1, because people on the call may need to agree to being heard."""
        record = self.get(call_id, owner=owner)
        if owner_settings(self.hooks, owner).get('SMITLINE_LISTEN') != '1':
            raise CallError(403, 'listening_off',
                            'Listening in is off. Set SMITLINE_LISTEN=1 where the people you call '
                            'agree to it, or local law allows it.')
        if record['status'] in TERMINAL:
            raise CallError(409, 'call_ended', 'The call has ended.')
        line = self.lines.get(record['channel'])
        source = getattr(line, 'listen', None)
        tap = source(call_id) if source is not None else None
        if tap is None:
            raise CallError(409, 'listen_unavailable',
                            'This call cannot be heard yet: it has not connected, or its audio '
                            'does not pass through Smitline (direct SIP).')
        self._event(call_id, 'call.listening')
        return tap

    async def instruct(self, call_id, text, *, owner, silent=False):
        record = self.get(call_id, owner=owner)
        if record['status'] in TERMINAL or record['status'] == 'summarizing':
            raise CallError(409, 'conflict', 'the call has already ended')
        text = str(text or '').strip()
        if not text:
            raise CallError(422, 'invalid_request', 'instruction text is required')
        await self._check_note(owner, record, text[:2000])
        line = self.lines[record['channel']]
        # The voice tells the agent's notes from its system's apart (phone_prompts, "Notes").
        note = f"From {record['brief'].get('onBehalfOf') or 'the user'}'s agent: {text[:2000]}"
        # Lines that predate silent notes take (call_id, text); pass the flag only when set.
        delivered = await (line.instruct(call_id, note, silent=True) if silent
                           else line.instruct(call_id, note))
        self._event(call_id, 'call.instruction', text=text[:2000], delivered=bool(delivered),
                    silent=bool(silent))
        return {'delivered': bool(delivered)}

    async def _check_note(self, owner, record, text):
        """A note can turn a call into another one, so it is judged as the call's brief was."""
        mode = self._guard_mode()
        if mode == 'off' or record.get('direction') != 'outbound' or record['channel'] != 'phone':
            return
        context = self._contexts.get(record['id'])
        if context is None:
            return  # a call the other call server runs: it judges the note itself
        if mode == 'watch':
            self._spawn(self._watch_purpose(record['id'], owner, context.brief, text),
                        name='purpose-note-' + record['id'])
            return
        purpose = await self._purpose(owner, context.brief, text)
        if purpose is None:
            return
        self._log_purpose(purpose, mode, call_id=record['id'], note=text)
        if purpose.refused:
            raise CallError(403, 'purpose_not_allowed', call_guard.refusal(purpose.kind, note=True),
                            kind=purpose.kind)

    # Requests (call_requests.py) -----------------------------------------

    def agent_following(self, call_id):
        if self._waiting.get(call_id):
            return True
        seen = self._followed.get(call_id)
        if seen is not None and self._clock() - seen <= self.follow_grace:
            return True
        if not self._watching and not self._watched:
            return False
        # An agent waiting on another of the owner's calls with others=True sees this one's
        # requests too.
        try:
            owner = self.store.get(call_id).get('owner')
        except CallNotFound:
            return False
        if self._watching.get(owner):
            return True
        seen = self._watched.get(owner)
        return seen is not None and self._clock() - seen <= self.follow_grace

    def _change_request(self, call_id, request_id, change):
        """Apply change(request) to one of the call's requests and store it; the request after."""
        record = self.store.get(call_id)
        requests = [dict(item) for item in record.get('requests') or ()]
        for request in requests:
            if request['id'] == request_id:
                change(request)
                request['updatedAt'] = self.store.now()
                self.store.update(call_id, requests=requests)
                return request
        return None

    def note_request(self, call_id, message):
        """A request message from the voice: a new request (ask), more for one (add), or a cancel.
        Ignored (None) when the brief gave the agent nothing to do, or the message does not fit."""
        record = self.store.get(call_id)
        if not (record.get('brief') or {}).get('canDo') or not isinstance(message, dict):
            return None
        action, request_id = message.get('type'), message.get('id')
        if not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id):
            return None
        requests = record.get('requests') or []
        existing = next((item for item in requests if item['id'] == request_id), None)
        text = clean(message.get('text'), MAX_REQUEST_TEXT)
        now = self.store.now()
        if action == 'ask':
            limit = MAX_REQUESTS.get(record.get('channel'), MAX_REQUESTS['phone'])
            if existing is not None or len(requests) >= limit or not text:
                return None
            kind = message.get('kind') if message.get('kind') in KINDS else 'question'
            # A message is only noted: the voice said it will pass it on, and nobody must answer.
            request = {'id': request_id, 'kind': kind, 'text': text,
                       'state': 'noted' if kind == 'message' else 'open',
                       'openedAt': now, 'updatedAt': now}
            asked_by = clean(message.get('askedBy'), MAX_ASKED_BY)
            if asked_by:
                request['askedBy'] = asked_by
            if message.get('source') == 'speech':
                # The voice said it passed this on without asking its backend: what they said.
                request['source'] = 'speech'
            context = message.get('context')
            if not isinstance(context, list):
                # The phone line sends none: the call's own last lines.
                said = self._contexts[call_id].transcript if call_id in self._contexts else ()
                context = [f'{entry["speaker"]}: {entry["text"]}' for entry in said[-CONTEXT_LINES:]]
            context = [line for line in (clean(line, MAX_CONTEXT_LINE)
                                         for line in context[-CONTEXT_LINES:]) if line]
            if context:
                request['context'] = context
            request['thread'] = [{'from': 'call', 'type': 'ask', 'text': text, 'at': now}]
            self.store.update(call_id, requests=list(requests) + [request])
            self._event(call_id, 'call.request', type='ask',
                        **{key: request[key] for key in ('id', 'kind', 'text', 'askedBy', 'context',
                                                         'source') if key in request})
            self._signal_owner(record.get('owner'))
            if kind != 'message' and self.agent_following(call_id):
                self._spawn(self._check_pickup(call_id, request_id))
            return request
        if action not in ('add', 'cancel') or existing is None or existing['state'] not in OPEN_STATES:
            return None
        if action == 'add' and (not text or sum(1 for entry in existing.get('thread') or ()
                                                if entry['from'] == 'call') > MAX_STATUSES):
            return None

        def change(request):
            entry = {'from': 'call', 'type': action, 'at': now}
            if text:
                entry['text'] = text
            request['thread'] = list(request.get('thread') or ()) + [entry]
            if action == 'cancel':
                request['state'] = 'canceled'
        request = self._change_request(call_id, request_id, change)
        self._event(call_id, 'call.request', type=action, id=request_id,
                    **({'text': text} if text else {}))
        self._signal_owner(record.get('owner'))
        if action == 'cancel':
            self._spawn(self._end_serving(call_id, request_id))
        return request

    async def _check_pickup(self, call_id, request_id):
        await asyncio.sleep(self.pickup_seconds)
        record = self.store.get(call_id)
        request = next((item for item in record.get('requests') or ()
                        if item['id'] == request_id), None)
        if (request is None or request['state'] != 'open' or record['status'] in TERMINAL
                or record['status'] == 'summarizing'):
            return
        self._event(call_id, 'call.request_late', id=request_id)
        await self._deliver(record, late_note(request, owner=record['brief'].get('onBehalfOf')))

    async def _check_told(self, call_id, request_id, text, sent_at):
        """Retell an answer once when, RETELL_AFTER seconds after the voice got it, nothing it
        said carried it: it was cut off, or never said it. A sentence still being said then
        gets up to RETELL_GRACE seconds to finish."""
        await asyncio.sleep(self.retell_after)
        waited = 0.0
        while True:
            context = self._contexts.get(call_id)
            record = self.store.get(call_id)
            if context is None or record['status'] != 'in_progress':
                return
            said = ' '.join(line for at, line in context.agent_lines if at >= sent_at)
            if told(text, said) or context.said_after_cue(request_id, sent_at):
                return
            if waited >= self.retell_grace:
                break
            step = min(0.5, self.retell_grace - waited)
            await asyncio.sleep(step)
            waited += step
        request = next((item for item in record.get('requests') or ()
                        if item['id'] == request_id), None)
        if request is None:
            return
        delivered = await self._deliver(record, retell_note(
            request, text, owner=record['brief'].get('onBehalfOf')))
        self._event(call_id, 'call.request_retold', id=request_id, delivered=delivered)

    async def _deliver(self, record, note):
        """Give the voice a note; False when the line could not (the call ended, no channel)."""
        line = self.lines.get(record['channel'])
        try:
            deliver = getattr(line, 'deliver', None)
            if deliver is not None:
                return bool(await deliver(record['id'], note))
            return bool(await line.instruct(record['id'], note['text'],
                                            silent=note['kind'] == 'thinking'))
        except Exception:
            return False

    async def reply(self, call_id, request_id, *, owner, type, text, announce=False, ok=True,
                    details=None, automatic=False):
        """The agent answers a request: status (any number; the first says it is picked up) or
        done (once; it closes the request). The voice gets it while the call runs; done is still
        recorded after the call ends."""
        record = self.get(call_id, owner=owner)
        if call_id in self._contexts and not automatic:
            # An automatic update (from a call serving the request) is not the agent's contact.
            self._followed[call_id] = self._clock()
        request = next((item for item in record.get('requests') or ()
                        if item['id'] == request_id), None)
        if request is None:
            raise CallError(404, 'request_not_found', f'request {request_id} not found on this call')
        if type not in ('status', 'done'):
            raise CallError(422, 'invalid_request', 'type must be status or done')
        text = clean(text, MAX_REPLY_TEXT)
        if not text:
            raise CallError(422, 'invalid_request', 'text is required')
        details = clean_block(details, MAX_DETAILS) or None
        message = request.get('kind') == 'message'
        if message and type != 'done':
            raise CallError(422, 'invalid_request',
                            'a message takes only done: the user\'s own reply, if they have one')
        if request['state'] not in OPEN_STATES and not (message and request['state'] == 'noted'):
            raise CallError(409, 'request_closed',
                            f'request {request_id} is already {request["state"]}')
        ended = record['status'] in TERMINAL or record['status'] == 'summarizing'
        if type == 'status' and ended:
            raise CallError(409, 'call_ended', 'The call has ended. Send done to record the answer.')
        if type == 'status' and sum(1 for entry in request.get('thread') or ()
                                    if entry.get('type') == 'status') >= MAX_STATUSES:
            raise CallError(429, 'too_many_updates',
                            f'request {request_id} has had {MAX_STATUSES} status updates; send done')
        owner_name = record['brief'].get('onBehalfOf')
        if type == 'status':
            note = status_note(request, text, owner=owner_name, announce=bool(announce))
        elif message:
            note = reply_note(request, text, owner=owner_name)
        else:
            note = done_note(request, text, owner=owner_name, ok=bool(ok))
        if details:
            note['details'] = details
            note['chat'] = chat_message(request, details, owner=owner_name)
        entry = {'from': 'agent', 'type': type, 'text': text, 'at': self.store.now()}
        if automatic:
            entry['automatic'] = True
        if type == 'status' and announce:
            entry['announce'] = True
        if type == 'done':
            entry['ok'] = bool(ok)
        if details:
            entry['details'] = details
        position = []

        def change(request):
            # Stored before it is delivered, so a second done for it is refused meanwhile.
            request['thread'] = list(request.get('thread') or ()) + [entry]
            position.append(len(request['thread']) - 1)
            request['state'] = 'done' if type == 'done' else 'working'
            if type == 'done':
                request['ok'] = bool(ok)
                request['answer'] = text
        self._change_request(call_id, request_id, change)
        sent_at = time.monotonic()
        delivered = False if ended else await self._deliver(record, note)
        if delivered and note['kind'] == 'instructions':
            # Something to tell them: check that it was said.
            self._spawn(self._check_told(call_id, request_id, text, sent_at))

        def mark(request):
            request['thread'][position[0]] = dict(request['thread'][position[0]], delivered=delivered)
        request = self._change_request(call_id, request_id, mark)
        self._event(call_id, 'call.request_reply', id=request_id, type=type, text=text,
                    delivered=delivered, **({'announce': True} if entry.get('announce') else {}),
                    **({'ok': bool(ok)} if type == 'done' else {}))
        return {'request': request, 'delivered': delivered}

    async def end(self, call_id, *, owner):
        record = self.get(call_id, owner=owner)
        if record['status'] in TERMINAL:
            return record
        line = self.lines[record['channel']]
        ended = await line.end(call_id)
        context = self._contexts.get(call_id)
        if not ended and context is not None and record['status'] in ('queued', 'connecting'):
            await context.finish('canceled')
        return self.store.get(call_id)

    async def transfer(self, call_id, *, owner):
        record = self.get(call_id, owner=owner)
        if record['status'] != 'in_progress':
            raise CallError(409, 'conflict', 'only a connected call can be transferred')
        line = self.lines[record['channel']]
        transfer = getattr(line, 'transfer', None)
        if transfer is None:
            raise CallError(409, 'unsupported', f'{record["channel"]} calls cannot be transferred')
        from twilio_client import TwilioError
        try:
            return await transfer(call_id)
        except LineNotReady as error:
            raise CallError(409, 'not_ready', str(error)) from error
        except TwilioError as error:
            raise CallError(502, 'provider_error', f'Twilio refused the transfer: {error.message}') from error

    # Finishing -----------------------------------------------------------

    async def _build_result(self, context, end_reason, usage, handoff):
        record = self.store.get(context.call_id)
        # A phone call's length is its connected time: its voice is switched off on hold
        # (phone_hold.py) and while the owner talks (phone_owner.py), so voiceSeconds can be less.
        duration = ((usage.get('phoneSeconds') if record['channel'] == 'phone' else None)
                    or usage.get('voiceSeconds') or 0)
        transcript = transcript_entries(context.transcript)
        if record['channel'] == 'meeting':
            # A meeting is judged from its transcript like a call; the handoff only stands in
            # when nothing was said.
            if not transcript:
                if handoff is not None:
                    return result_from_handoff(handoff, duration_seconds=duration)
                if end_reason == 'canceled' and not duration:
                    return result_without_conversation('canceled', duration_seconds=duration)
                return fallback_result(end_reason, transcript, duration, 'no meeting handoff was produced')
        else:
            simple = result_without_conversation(end_reason, transcript=transcript,
                                                 duration_seconds=duration)
            if simple is not None:
                return simple
        if record['channel'] == 'meeting':
            facts = self._meeting_facts(record, end_reason, handoff)
        else:
            facts = phone_facts(usage, (record.get('brief') or {}).get('onBehalfOf'))
        try:
            summarizer = self._summarizer_factory(context.owner)
            result = await summarizer.summarize(record['brief'], transcript,
                                                duration_seconds=duration,
                                                **({'facts': facts} if facts else {}))
            if end_reason == 'voicemail' and left_no_message(transcript):
                return without_a_message(result)
            if end_reason == 'voicemail' and result['outcome'] in ('achieved', 'partial'):
                result['outcome'] = 'voicemail'
            return result
        except (SummaryUnavailable, MissingCredentials) as error:
            return fallback_result(end_reason, transcript, duration, str(error))
        except Exception as error:
            return fallback_result(end_reason, transcript, duration, type(error).__name__)

    def _opened_its_room(self, call_id):
        """Whether Smitline opened this meeting's room itself (to: "new")."""
        try:
            return any(event['type'] == 'call.room_created' for event in self.store.events(call_id))
        except (CallNotFound, ValueError):
            return False

    def _meeting_facts(self, record, end_reason, handoff):
        """What a meeting's summarizer is told that its transcript cannot show (meeting_facts):
        that Smitline started the room (call.room_created), that it joined by phone, who the
        meeting showed (the handoff's participants), and why it left (call.agent_left)."""
        room, left = False, None
        try:
            events = self.store.events(record['id'])
        except (CallNotFound, ValueError):
            events = []  # the facts help the summary; without them it is still written
        for event in events:
            if event['type'] == 'call.room_created':
                room = True
            elif event['type'] == 'call.agent_left':
                left = (event.get('data') or {}).get('reason')
        return meeting_facts(room_created=room,
                             by_phone=(record.get('line') or {}).get('joinedBy') == 'phone',
                             participants=(handoff or {}).get('participants'),
                             ended=left or end_reason)

    async def _finalize(self, context, end_reason, *, usage, handoff, error, refused=None):
        call_id = context.call_id
        record = self.store.get(call_id)
        if record['status'] in TERMINAL:
            return
        if refused:
            self.store.update(call_id, error=error)
            self._set_status(call_id, 'failed', endReason='refused', detail=refused, usage=usage)
        elif error and not context.transcript and handoff is None:
            self._set_status(call_id, 'failed', endReason='error', error=error, usage=usage,
                             cost=call_cost(dict(record, usage=usage), self.environ))
        else:
            # The line's usage is kept now, so a stop while the result is written loses none.
            self._set_status(call_id, 'summarizing', endReason=end_reason, usage=usage,
                             cost=call_cost(dict(record, usage=usage), self.environ))
            try:
                result = await self._build_result(context, end_reason, usage, handoff)
            except asyncio.CancelledError:
                # Shutting down mid-summary: never leave the call in 'summarizing'.
                self._close_unfinished(call_id, 'The daemon stopped while writing the result.')
                self._contexts.pop(call_id, None)
                raise
            if record['channel'] == 'phone' and record.get('direction') == 'outbound':
                result['disclosureVerified'] = context.disclosure
            # Requests nobody finished during the call are follow-ups; the agent can still
            # answer them with done.
            still_open = [{key: request[key] for key in ('id', 'kind', 'text', 'askedBy')
                           if key in request}
                          for request in self.store.get(call_id).get('requests') or ()
                          if request['state'] in OPEN_STATES]
            if still_open:
                result['openRequests'] = still_open
            # Messages people gave for the user, with the user's reply when there was one.
            messages = []
            for request in self.store.get(call_id).get('requests') or ():
                if request.get('kind') != 'message':
                    continue
                item = {key: request[key] for key in ('id', 'text', 'askedBy') if key in request}
                if request.get('answer'):
                    item['reply'] = request['answer']
                messages.append(item)
            if messages:
                result['messages'] = messages
            if 'summaryTokens' in result:
                usage = dict(usage, summaryTokens=result.pop('summaryTokens'))
            if 'summaryModel' in result:
                usage = dict(usage, summaryModel=result.pop('summaryModel'))
            status = 'canceled' if result['outcome'] == 'canceled' else 'completed'
            record = self.store.update(call_id, result=result, usage=usage,
                                       cost=call_cost(dict(record, usage=usage), self.environ),
                                       **({'error': error} if error else {}))
            self._event(call_id, 'call.result', outcome=result['outcome'])
            self._honor_do_not_call(record, result)
            self._set_status(call_id, status, endReason=end_reason)
        self._contexts.pop(call_id, None)
        self._followed.pop(call_id, None)
        record = self.store.get(call_id)
        if self._needs_price(record):
            self._price_checked.add(call_id)
            self._spawn(self._settle_price(call_id))
        await self._record_usage(record)
        try:
            delivery = await self.hooks.notify(record['owner'], record)
        except Exception as notify_error:
            delivery = {'delivered': False, 'error': type(notify_error).__name__}
        if delivery is not None:
            self._event(call_id, 'call.webhook', **delivery)

    async def _record_usage(self, record):
        """Tell the hooks what a finished call used, with the call's owner."""
        try:
            log_finished(record)
        except Exception:
            pass   # a log line never stops the usage that bills the call
        try:
            await maybe_await(self.hooks.record_usage(record['owner'], record, record.get('usage') or {}))
        except Exception:
            self._event(record['id'], 'call.usage_failed')

    async def _settle_unfinished(self):
        """Record the usage of calls closed before they could finish, once each, with what is
        known of them (the line's usage when it got that far)."""
        while self._unsettled:
            call_id = self._unsettled.pop(0)
            try:
                record = self.store.get(call_id)
            except CallNotFound:
                continue
            await self._record_usage(record)

    async def shutdown(self):
        active = list(self._contexts)
        for call_id in active:
            try:
                await self.end(call_id, owner=self.store.get(call_id).get('owner'))
            except Exception:
                pass
        # Each line was asked to end its call (a phone call hangs up). Give them a moment to
        # do so and report what the call used, then cut off what is left.
        running = [task for task in map(self._call_tasks.get, active) if task is not None]
        if running and self.shutdown_grace > 0:
            await asyncio.wait(running, timeout=self.shutdown_grace)
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        for call_id in active:
            if self.store.get(call_id)['status'] not in TERMINAL:
                self._close_unfinished(call_id, 'The daemon stopped before the call finished.')
        self._contexts.clear()
        await self._settle_unfinished()

    def _close_unfinished(self, call_id, message):
        """Mark a call that can no longer finish as failed, keeping what was said; its usage
        is recorded by _settle_unfinished."""
        transcript = [{'speaker': e['data'].get('speaker'), 'text': e['data'].get('text')}
                      for e in self.store.events(call_id) if e['type'] == 'call.transcript']
        result = fallback_result('error', transcript, 0, message.rstrip('.').lower())
        result['outcome'] = 'failed'
        self.store.update(call_id, result=result, error=message)
        self._set_status(call_id, 'failed', endReason='error')
        self._unsettled.append(call_id)
