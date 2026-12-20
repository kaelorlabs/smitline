"""Meetings as calls: start an ordinary daemon meeting from a brief and follow it to its handoff."""
import asyncio

from briefing import EARLIER_CALLS_HEADING
from call_brief import NEW_ROOM
from call_hooks import LOCAL_OWNER, CallRefused, owner_settings, read_env_file
import dial_in
from meeting_lifecycle import AGENT_ENDINGS

# The handoff's endReason when a meeting started in the background never came up
# (runtime_daemon._start_in_background).
START_FAILED = 'supervisor_start_failed'
# What an owner's settings give its meeting container, over the shared .env.
MEETING_SETTINGS = ('SMITLINE_VOICE', 'SMITLINE_PARTICIPANT_NAME', 'SMITLINE_OWNER_NAME')
# Everything a pool meeting's container reads from its environment besides OPENAI_API_KEY
# (bridge.py, runtime_config.py, meeting_intro.py; test_meeting_pool checks this against the
# code). Nothing else of the installation's settings reaches it. The first four are per owner.
POOL_OWNER_SETTINGS = MEETING_SETTINGS + ('SMITLINE_EXTRA_VOICES',)
POOL_MEETING_SETTINGS = POOL_OWNER_SETTINGS + (
    'SMITLINE_MEETING_BACKEND_MODEL', 'SMITLINE_MEETING_WEB_SEARCH', 'SMITLINE_MEETING_INSTRUCTIONS',
    'SMITLINE_MEETING_INTRO', 'SMITLINE_MEETING_CAMERA_STYLE', 'SMITLINE_MEETING_CAMERA_PACK',
    'SMITLINE_MEETING_IDLE_LEAVE_SECONDS', 'SMITLINE_VOICE_MODEL',
)
# Seconds without a new caption piece that end a line of the live transcript.
LIVE_PAUSE = 2.5


class LiveTranscript:
    """Joins a meeting's caption pieces into transcript lines as they arrive: pieces in a row from
    one side are one line, and a pause ends a line so it is not held back. seq is the last piece
    taken, so the archive's later pieces continue it without repeats."""

    def __init__(self, ctx, pause=LIVE_PAUSE):
        self.ctx = ctx
        self.pause = pause
        self.seq = -1
        self.speaker = None
        self.text = ''
        self.last = None

    def add(self, seq, speaker, text, now):
        if seq <= self.seq:
            return
        self.seq = seq
        speaker = 'agent' if speaker == 'agent' else 'meeting'
        if self.speaker is not None and speaker != self.speaker:
            self.flush()
        self.speaker = speaker
        self.text += text
        self.last = now

    def tick(self, now):
        if self.speaker is not None and now - self.last >= self.pause:
            self.flush()

    def flush(self):
        text = ' '.join(self.text.split())
        if text:
            self.ctx.add_transcript(self.speaker, text)
        self.speaker = None
        self.text = ''


class RemoteTap:
    """A meeting container's /listen, relayed: the same chunks() as a phone call's tap."""

    def __init__(self, url, session_factory=None, headers=None):
        self.url = url
        self.headers = dict(headers or {})
        self._session_factory = session_factory

    async def chunks(self):
        import json
        from aiohttp import ClientSession, ClientTimeout
        factory = self._session_factory or (lambda: ClientSession(
            timeout=ClientTimeout(total=None, sock_connect=5)))
        async with factory() as session:
            async with session.get(self.url, headers=self.headers) as response:
                if response.status != 200:
                    return
                async for line in response.content:
                    try:
                        chunk = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(chunk, dict):
                        yield chunk


MEETING_STATUS = {
    'joining': 'connecting',
    'waiting_for_admission': 'waiting',
    'live': 'in_progress',
}


def context_from_brief(brief):
    constraints = [f'Do not share: {item}' for item in brief.must_not_share]
    constraints += [f'May agree to: {item}' for item in brief.may_agree_to]
    if brief.success_criteria:
        constraints.append(f'Success criteria: {brief.success_criteria}')
    session = brief.session_context
    summary = '\n\n'.join(part for part in (
        session.get('summary'),
        '\n'.join(f'- {fact}' for fact in session.get('facts') or ()),
        # Before details, so the notes of earlier calls survive the 8,000-character limit.
        (EARLIER_CALLS_HEADING + ':\n' + '\n'.join(f'- {note}' for note in session['earlierCalls'])
         if session.get('earlierCalls') else ''),
        session.get('details'),
    ) if part)
    return {
        'version': 1,
        'objective': brief.objective,
        'currentTask': f'Take part in this meeting on behalf of {brief.on_behalf_of}.',
        'summary': summary[:8000],  # the meeting handoff allows 8,000 characters
        'decisions': list(session.get('decisions') or ()),
        'constraints': constraints,
        'openQuestions': list(brief.questions) + list(session.get('openQuestions') or ()),
        'importantFiles': [],
        'recentConversation': [],
    }


def meeting_environment(hooks, owner):
    """The OpenAI key, voice, and name a meeting for `owner` runs with. A setting the owner
    has not set is blank, never the shared .env's value, which is the installation's."""
    env = {'OPENAI_API_KEY': hooks.credentials(owner, 'openai')['apiKey']}
    settings = owner_settings(hooks, owner)
    env.update({key: str(settings.get(key) or '') for key in MEETING_SETTINGS})
    return env


def pool_meeting_environment(hooks, owner, meeting_env_file=None):
    """Everything a pool meeting's container gets, and nothing else: the OpenAI key from
    credentials(owner) and the settings in POOL_MEETING_SETTINGS, from the owner's settings
    with .env.meeting over them (for another owner, .env.meeting sets only the installation-wide
    ones). Provider keys, SIP and webhook secrets, and the rest of .env never reach it. A
    setting nobody set is left out; a value with a control character is left out too."""
    settings = owner_settings(hooks, owner)
    values = {key: settings.get(key) for key in POOL_MEETING_SETTINGS}
    for key, value in read_env_file(meeting_env_file).items():
        if key in values and (owner == LOCAL_OWNER or key not in POOL_OWNER_SETTINGS):
            values[key] = value
    env = {key: str(value) for key, value in values.items()
           if value and not any(ord(char) < 32 or ord(char) == 127 for char in str(value))}
    env['OPENAI_API_KEY'] = hooks.credentials(owner, 'openai')['apiKey']
    return env


def single_meeting_environment(hooks, owner, meeting_env_file=None, *, by_hand=False):
    """Everything the one meeting container (SMITLINE_MAX_MEETINGS=1) gets, and nothing else: a
    pool meeting's environment, plus the meeting passcode the console's meeting page saves in
    .env.meeting. Started by hand (start-meeting-agent.sh), the meeting's URL from there too; the
    daemon's meetings take theirs from the runtime state."""
    env = pool_meeting_environment(hooks, owner, meeting_env_file)
    saved = read_env_file(meeting_env_file)
    for key in ('MEETING_URL', 'MEETING_PASSCODE') if by_hand else ('MEETING_PASSCODE',):
        value = str(saved.get(key) or '')
        if value and not any(ord(char) < 32 or ord(char) == 127 for char in value):
            env[key] = value
    return env


def meeting_voice(settings):
    """The owner's default voice for meetings, SMITLINE_MEETING_VOICE, when it names a voice this
    installation has; else ''. Then a meeting keeps its own default: in the browser, a presence
    pack's character voice, else SMITLINE_VOICE (bridge.with_persona); by phone, SMITLINE_VOICE.
    The daemon reads it, never the meeting: it reaches the meeting as the payload's voice."""
    from call_brief import available_voices
    settings = settings or {}
    name = str(settings.get('SMITLINE_MEETING_VOICE') or '').strip()
    return name if name in available_voices(settings) else ''


def voice_defaults(settings):
    """The voice each kind of call speaks with when its brief names none (GET /v1/voices and the
    profile): phone calls SMITLINE_VOICE, meetings their own voice, else the phone calls' one."""
    from call_brief import default_voice
    phone = default_voice(settings or {})
    return {'phone': phone, 'meeting': meeting_voice(settings) or phone}


def meeting_payload(brief, settings=None):
    # The meeting's opening disclosure names onBehalfOf. Its voice is the brief's, else the owner's
    # meeting voice (settings: the owner's); with neither, the meeting's own default.
    payload = {
        'meetingUrl': brief.to,
        'context': context_from_brief(brief),
        'onBehalfOf': brief.on_behalf_of,
    }
    voice = brief.voice or meeting_voice(settings)
    if voice:
        payload['voice'] = voice
    if brief.camera:
        payload['camera'] = {key: value for key, value in brief.camera.items() if value is not None}
    if getattr(brief, 'can_do', None):
        payload['canDo'] = brief.can_do
    if getattr(brief, 'max_minutes', None):
        payload['maxMinutes'] = brief.max_minutes  # a launcher's machine lives a little longer
    return payload


# The stages a meeting that never got in can stop on without the platform saying why. A sign-in
# the platform asked for (authentication_required) is explained by the handoff's joinRefused.
NOT_JOINED_STAGES = frozenset({'needs_attention', 'api_error', 'container_exited'})


def smitline_could_not_join(problem):
    """True when a meeting that never went live stopped because Smitline could not get in: it never
    reached the waiting room, or failed after being let in. A meeting that waited to be let in and
    was not (the host never admitted it, nobody joined its room) is ordinary, like a call nobody
    answered, and ends as before."""
    return (bool(problem) and problem.get('stage') in NOT_JOINED_STAGES
            and problem.get('admissionState') != 'waiting_for_admission')


def not_joined_error(problem):
    """The call's error for a meeting that never got in: the stage, and what went wrong."""
    stage = problem.get('stage')
    detail = problem.get('error')
    if stage == 'container_exited':
        why = 'its meeting machine stopped before it got in'
    elif stage == 'api_error':
        why = 'the voice service refused to start'
    else:
        why = detail or 'joining failed'
    return f'Smitline could not join the meeting: {why}.'.replace('..', '.')


class MeetingLine:
    channel = 'meeting'

    def __init__(self, daemon, *, poll_interval=2.0, handoff_timeout=120.0,
                 sleep=asyncio.sleep, monotonic=None, transcript=None, pieces=None, steps=None, phone=None):
        self.daemon = daemon
        # The phone line, for meetings joined by their dial-in number (dial_in.py).
        self.phone = phone
        # transcript(meeting_id): the finished meeting's transcript entries, read from its archive.
        self._transcript = transcript or (lambda _meeting_id: [])
        # pieces(meeting_id): its transcript pieces, piece i being the live caption with seq i.
        self._pieces = pieces
        # steps(meeting_id): what the backend model did in it (usage.backendSteps), from its archive.
        self._steps = steps or (lambda _meeting_id: [])
        self.poll_interval = poll_interval
        self.handoff_timeout = handoff_timeout
        self._sleep = sleep
        self._monotonic = monotonic
        self._meetings = {}
        self._canceled = set()
        self._starting = set()
        self._over_time = set()

    def _by_phone(self, call_id):
        """A meeting this line joined by phone, now running on the phone line."""
        return self.phone is not None and self.phone.session(call_id) is not None

    def ready(self, hooks, owner, brief):
        credentials = lambda provider: hooks.credentials(owner, provider)  # noqa: E731
        if dial_in.way_in(self, owner_settings(hooks, owner), owner, brief, credentials,
                          hooks)[0] == 'phone':
            return dial_in.ready(getattr(self, 'phone', None), credentials)
        # No meeting container for it (the one container runs the local owner's meetings only,
        # or is busy; the pool is full, or out of ports): refused now, with the code, rather
        # than after the call was accepted. The supervisor checks again when it starts, for
        # calls that race.
        problem = getattr(getattr(self.daemon, 'supervisor', None), 'capacity_problem', None)
        problem = problem(owner) if callable(problem) else None
        if problem:
            status, code, message = problem
            raise CallRefused(code, message, status=status)
        hooks.credentials(owner, 'openai')
        if brief.to == NEW_ROOM:
            hooks.credentials(owner, 'daily')  # Smitline makes the room when the call is placed

    def _now(self):
        if self._monotonic is not None:
            return self._monotonic()
        return asyncio.get_running_loop().time()

    def warnings(self, hooks, owner, brief):
        """For a brief check: what may keep this meeting out without stopping it (dial_in.warnings)."""
        return dial_in.warnings(self, brief, lambda provider: hooks.credentials(owner, provider))

    async def preflight(self, hooks, owner, brief):
        """For a brief check: a meeting that would join by phone tests the phone line's tunnel."""
        credentials = lambda provider: hooks.credentials(owner, provider)  # noqa: E731
        if dial_in.way_in(self, owner_settings(hooks, owner), owner, brief, credentials,
                          hooks)[0] == 'phone':
            return await dial_in.preflight(self.phone)
        return None

    async def start(self, ctx):
        way, why = dial_in.way_in(self, ctx.settings(), ctx.owner, ctx.brief, ctx.credentials,
                                  dial_in.hooks_of(ctx))
        if way == 'phone':
            return await dial_in.join_by_phone(self.phone, ctx, why)
        ctx.set_status('connecting')
        self._starting.add(ctx.call_id)
        try:
            session = await self.daemon.create_meeting(meeting_payload(ctx.brief, ctx.settings()),
                                                       owner=ctx.owner)
        finally:
            self._starting.discard(ctx.call_id)
        self._meetings[ctx.call_id] = session.id
        ctx.link(meetingId=session.id, platform=session.platform)
        if ctx.call_id in self._canceled:
            # Ended while the meeting was still being created: stop it now.
            await self.daemon.cancel_meeting(session.id)
        await self._follow(ctx, session.id)

    async def running(self, meeting_id, owner):
        """Whether a meeting a previous daemon started is still going (the supervisor adopted
        its container at startup)."""
        try:
            session = await self.daemon.get_meeting(meeting_id, owner=owner)
        except Exception:
            return False
        return getattr(session, 'state', 'ended') != 'ended'

    async def resume(self, ctx, meeting_id, *, live_for=None):
        """Follow a meeting that outlived the daemon that started it, as start() would have:
        it went live live_for seconds ago (None: not live yet), so its meeting time counts from
        then and it still ends at maxMinutes."""
        self._meetings[ctx.call_id] = meeting_id
        await self._follow(ctx, meeting_id, live_for=live_for)

    async def _follow(self, ctx, meeting_id, live_for=None):
        last = None
        started = None if live_for is None else self._now() - max(0.0, float(live_for))
        limit = ctx.brief.max_minutes * 60
        live = LiveTranscript(ctx)
        captions_after = getattr(self.daemon, 'captions_after', None) if self._pieces else None
        requests_after = (getattr(self.daemon, 'requests_after', None)
                          if getattr(ctx.brief, 'can_do', None) else None)
        request_seq = -1
        told_following = None  # what the meeting was last told: is the agent following?
        while True:
            session = await self.daemon.get_meeting(meeting_id, owner=ctx.owner)
            if captions_after is not None:
                now = self._now()
                for caption in captions_after(meeting_id, live.seq):
                    live.add(caption['seq'], caption['speaker'], caption['text'], now)
                live.tick(now)
            if requests_after is not None:
                # Requests the voice passed on, to the call service, which wakes the agent.
                for message in requests_after(meeting_id, request_seq):
                    request_seq = message['seq']
                    ctx.request({key: value for key, value in message.items() if key != 'seq'})
                following = ctx.agent_following()
                if session.state == 'live' and following != told_following:
                    if await self._control(meeting_id, {'type': 'following', 'value': following}):
                        told_following = following
            if session.state != last:
                last = session.state
                if session.state == 'live' and started is None:
                    started = self._now()
                status = MEETING_STATUS.get(session.state)
                if status:
                    ctx.set_status(status)
            if session.state == 'ended':
                # Meeting time ends here, not when the handoff arrives up to a few minutes later.
                ended = self._now()
                break
            if started is not None and self._now() - started >= limit and ctx.call_id not in self._over_time:
                self._over_time.add(ctx.call_id)
                ctx.event('call.max_duration')
                await self.daemon.cancel_meeting(meeting_id)
            await self._sleep(self.poll_interval)
        handoff = await self._await_handoff(meeting_id, ctx.owner)
        if started is None and dial_in.fall_back(self, ctx, handoff):
            # The platform turned the browser away: join by its dial-in number instead.
            return await dial_in.join_by_phone(self.phone, ctx, 'platform_refused')
        # The result is judged from what was said, so the call gets the meeting's transcript:
        # what was not followed live yet comes from the archive.
        if live.seq >= 0:
            try:
                pieces = self._pieces(meeting_id)
            except Exception:
                pieces = []
            now = self._now()
            for seq, piece in enumerate(pieces):
                live.add(seq, piece['speaker'], piece['text'], now)
            live.flush()
        else:
            try:
                entries = self._transcript(meeting_id)
            except Exception:
                entries = []
            for entry in entries:
                ctx.add_transcript(entry['speaker'], entry['text'])
        problem = self._problem(meeting_id)
        forget = getattr(self.daemon, 'forget_captions', None)
        if forget is not None:
            forget(meeting_id)
        seconds = int(ended - started) if started is not None else 0
        if problem:
            ctx.event('call.meeting_problem', **{key: value for key, value in problem.items()
                                                 if key in ('stage', 'error', 'platform')})
        left = (handoff or {}).get('endReason')
        if left in AGENT_ENDINGS:
            ctx.event('call.agent_left', reason=left)
        error = None
        if ctx.call_id in self._over_time:
            reason = 'max_duration'
        elif ctx.call_id in self._canceled:
            reason = 'canceled'
        elif left == START_FAILED:
            # Its machine never came up (a launcher plugin starts meetings in the background):
            # nothing was said, so the call fails rather than reporting an empty meeting.
            reason, handoff = 'error', None
            error = 'The meeting could not be started. Try again in a few minutes.'
        elif started is None and smitline_could_not_join(problem):
            # It never got in, on a problem the platform did not explain (a sign-in or a closed
            # meeting has its own words, in the handoff's joinRefused): the call fails and says
            # what went wrong, rather than reporting an empty meeting.
            reason, handoff = 'error', None
            error = not_joined_error(problem)
        else:
            reason = 'meeting_ended'
        self._meetings.pop(ctx.call_id, None)
        self._canceled.discard(ctx.call_id)
        self._over_time.discard(ctx.call_id)
        usage = {'voiceSeconds': seconds}
        try:
            steps = self._steps(meeting_id)
        except Exception:
            steps = []
        if steps:
            usage['backendSteps'] = steps
        await ctx.finish(reason, usage=usage, handoff=handoff, error=error)

    def _problem(self, meeting_id):
        """What the meeting stopped on (meeting_supervisor), or None."""
        getter = getattr(self.daemon, 'meeting_problem', None)
        try:
            return getter(meeting_id) if getter is not None else None
        except Exception:
            return None

    async def _await_handoff(self, meeting_id, owner):
        deadline = self._now() + self.handoff_timeout
        while self._now() < deadline:
            try:
                handoff = await self.daemon.get_handoff(meeting_id, owner=owner)
            except Exception:
                await self._sleep(self.poll_interval)
                continue
            return handoff.to_dict() if hasattr(handoff, 'to_dict') else dict(handoff)
        return None

    def listen(self, call_id):
        if self._by_phone(call_id):
            return self.phone.listen(call_id)
        meeting_id = self._meetings.get(call_id)
        supervisor = getattr(self.daemon, 'supervisor', None)
        locate = getattr(supervisor, 'listen_url', None)
        url = locate(meeting_id) if meeting_id and callable(locate) else None
        headers = getattr(supervisor, 'control_headers', None)
        headers = headers(meeting_id) if url and callable(headers) else None
        return RemoteTap(url, headers=headers) if url and headers else None

    async def _control(self, meeting_id, message):
        """A control message for the running meeting (meeting_control.py); its answer or None."""
        control = getattr(getattr(self.daemon, 'supervisor', None), 'control', None)
        if control is None:
            return None
        try:
            return await control(meeting_id, message)
        except Exception:
            return None

    async def deliver(self, call_id, note):
        """A note for the voice, sent into the meeting; True once the voice has it."""
        if self._by_phone(call_id):
            return await self.phone.deliver(call_id, note)
        meeting_id = self._meetings.get(call_id)
        if meeting_id is None:
            return False
        answer = await self._control(meeting_id, dict(note, type='note'))
        return bool(answer and answer.get('delivered'))

    async def instruct(self, call_id, text, *, silent=False):
        """Guidance acts now; a silent note is context the voice uses when it helps."""
        return await self.deliver(call_id, {'kind': 'thinking' if silent else 'instructions',
                                            'text': text})

    async def provider_price(self, credentials, record):
        """What the phone provider charged for a meeting joined by phone; None for any other."""
        if self.phone is None or (record.get('line') or {}).get('joinedBy') != 'phone':
            return None
        return await self.phone.provider_price(credentials, record)

    async def end(self, call_id):
        if self._by_phone(call_id):
            return await self.phone.end(call_id)
        meeting_id = self._meetings.get(call_id)
        if meeting_id is None:
            if call_id not in self._starting:
                return False
            # start() cancels the meeting as soon as it exists.
            self._canceled.add(call_id)
            return True
        self._canceled.add(call_id)
        await self.daemon.cancel_meeting(meeting_id)
        return True
